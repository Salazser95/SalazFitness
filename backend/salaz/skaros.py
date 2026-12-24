"""
Cuenta las compras de un hogar a SkarOS, que las apunta como gasto en Finanzas.

Dos mitades separadas a proposito:

1. Los signals de aqui solo dejan una fila en CompraPendiente. No salen a la
   red: guardar una compra no espera a SkarOS ni falla si no responde.
2. `manage.py enviar_compras --bucle` (lo lanza deploy/arrancar.sh) vacia esa
   tabla. Lo que no se pudo enviar se queda y se reintenta.

Solo viajan identificador, fecha, total y tienda. Los productos, la
descripcion y las personas del hogar, no.

Apagado mientras falte alguno de los cuatro ajustes SALAZ_SKAROS_* (ver
deploy/.env.example). El contrato esta en el repositorio de SkarOS, en
arquitectura/compras-fitness.md.
"""

import logging
from decimal import Decimal
from typing import NamedTuple, Optional
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.db.models.signals import post_delete, post_save, pre_save
from django.utils import timezone

from salaz.models import CompraPendiente, Purchase, PurchaseItem

logger = logging.getLogger('salaz.skaros')

#: Segundos que se espera a SkarOS antes de dar el envio por fallido.
ESPERA_RED = 15


class Destino(NamedTuple):
    url: str
    apikey: str
    clave: str
    hogar: int


class EnvioFallido(Exception):
    """No se pudo enviar. `de_la_compra`: el problema es de esa compra y no de la conexion."""

    def __init__(self, motivo: str, de_la_compra: bool = False):
        super().__init__(motivo)
        self.de_la_compra = de_la_compra


def destino() -> Optional[Destino]:
    """Adonde se envia y que hogar, o None si no esta configurado (apagado)."""
    url, apikey, clave, hogar = (
        str(getattr(settings, f'SALAZ_SKAROS_{n}', '') or '').strip()
        for n in ('URL', 'APIKEY', 'CLAVE', 'HOGAR')
    )
    if not (url and apikey and clave and hogar.isdecimal()):
        return None
    # La clave viaja en el cuerpo: sin https la leeria cualquiera por el camino.
    try:
        partes = urlsplit(url)
    except ValueError:
        return None
    if partes.scheme != 'https' and partes.hostname not in ('localhost', '127.0.0.1'):
        return None
    return Destino(url.rstrip('/'), apikey, clave, int(hogar))


# --------------------------------------------------------------- apuntar


def _apuntar_si_es_del_hogar(purchase_id, hogar: int) -> None:
    if purchase_id and Purchase.objects.filter(pk=purchase_id, household_id=hogar).exists():
        CompraPendiente.objects.create(purchase_id=purchase_id)


def _sin_romper(apuntar) -> None:
    """
    Un fallo aqui no puede tirar abajo la compra que se esta guardando. El
    atomic() deja un punto al que volver: sin el, un error de base de datos
    capturado dejaria inservible la transaccion del usuario.
    """
    lugar = destino()
    if lugar is None:
        return
    try:
        with transaction.atomic():
            apuntar(lugar.hogar)
    except Exception:
        logger.exception('No se pudo apuntar un cambio de compra para SkarOS')


def _antes_de_guardar(sender, instance, **kwargs):
    """
    Apunta la compra a la que pertenecia ANTES: una linea puede pasar a otra
    compra, y una compra a otro hogar, y entonces la de antes tambien cambia.
    """
    if not instance.pk:
        return

    def apuntar(hogar):
        if sender is Purchase:
            _apuntar_si_es_del_hogar(instance.pk, hogar)
            return
        antes = PurchaseItem.objects.filter(pk=instance.pk).values_list('purchase_id', flat=True).first()
        if antes != instance.purchase_id:
            _apuntar_si_es_del_hogar(antes, hogar)

    _sin_romper(apuntar)


def _tras_guardar(sender, instance, **kwargs):
    purchase_id = instance.pk if sender is Purchase else instance.purchase_id
    _sin_romper(lambda hogar: _apuntar_si_es_del_hogar(purchase_id, hogar))


def _tras_borrar(sender, instance, **kwargs):
    if sender is PurchaseItem:
        _sin_romper(lambda hogar: _apuntar_si_es_del_hogar(instance.purchase_id, hogar))
        return
    # La compra ya no esta en la base de datos: su hogar solo lo sabe la instancia.
    purchase_id, hogar_de_la_compra = instance.pk, instance.household_id

    def apuntar(hogar):
        if hogar_de_la_compra == hogar:
            CompraPendiente.objects.create(purchase_id=purchase_id)

    _sin_romper(apuntar)


def conectar_signals() -> None:
    """Llamado desde SalazConfig.ready()."""
    for modelo in (Purchase, PurchaseItem):
        nombre = modelo.__name__
        pre_save.connect(_antes_de_guardar, sender=modelo, dispatch_uid=f'skaros-antes-{nombre}')
        post_save.connect(_tras_guardar, sender=modelo, dispatch_uid=f'skaros-guardar-{nombre}')
        post_delete.connect(_tras_borrar, sender=modelo, dispatch_uid=f'skaros-borrar-{nombre}')


# ---------------------------------------------------------------- enviar


def estado_actual(purchase_id: int, hogar: int) -> dict:
    """
    Lo que SkarOS tiene que saber de esta compra ahora mismo.

    El total es el de todo el hogar, pero solo de lo marcado como comprado:
    `Purchase.total_cost` suma tambien lo previsto. Mientras no haya nada
    marcado es 0, y SkarOS no apunta gasto. Un ticket entra ya marcado.
    """
    compra = Purchase.objects.filter(pk=purchase_id, household_id=hogar).first()
    if compra is None:
        return {'id': str(purchase_id), 'deleted': True}
    total = compra.items.filter(purchased=True).aggregate(total=Sum('price'))['total'] or Decimal('0')
    return {
        'id': str(purchase_id),
        # SkarOS no admite fechas futuras, y una tanda lleva el dia previsto.
        'date': min(compra.date, timezone.localdate()).isoformat(),
        'total': str(max(total, Decimal('0')).quantize(Decimal('0.01'))),
        'store': compra.supermarket,
    }


def _enviar(lugar: Destino, compra: dict) -> None:
    try:
        respuesta = requests.post(
            f'{lugar.url}/rest/v1/rpc/report_purchases',
            json={'p_key': lugar.clave, 'p_purchases': [compra]},
            headers={'apikey': lugar.apikey},
            timeout=ESPERA_RED,
            # Una redireccion mandaria la clave a otro sitio.
            allow_redirects=False,
        )
    except requests.RequestException as error:
        # Solo el tipo: el mensaje puede llevar la direccion.
        raise EnvioFallido(type(error).__name__) from None
    if respuesta.status_code != 200:
        raise EnvioFallido(f'respuesta {respuesta.status_code}', de_la_compra=respuesta.status_code == 400)
    # Un 200 de otra web, por una direccion equivocada, no es un recibido.
    try:
        recibido = respuesta.json() == {'received': 1}
    except ValueError:
        recibido = False
    if not recibido:
        raise EnvioFallido('la respuesta no es de SkarOS')


def enviar_pendientes() -> bool:
    """
    Envia las compras pendientes, de una en una y en el orden en que cambiaron.
    Devuelve False si hay que reintentar mas tarde.

    Si SkarOS no responde o rechaza la clave se para: a las demas les pasaria lo
    mismo. Si rechaza una compra concreta (una fecha imposible, por ejemplo) se
    descarta: reintentarla daria lo mismo, y al corregirla se vuelve a apuntar.
    """
    lugar = destino()
    if lugar is None:
        return True

    # Primero que filas hay y despues como esta cada compra. Al terminar se
    # borran esas filas y no "todas las de la compra": un cambio que llegue
    # entre medias conserva la suya y se envia en la siguiente vuelta.
    filas_por_compra = {}
    for fila, purchase_id in CompraPendiente.objects.values_list('id', 'purchase_id'):
        filas_por_compra.setdefault(purchase_id, []).append(fila)

    for purchase_id, filas in filas_por_compra.items():
        try:
            _enviar(lugar, estado_actual(purchase_id, lugar.hogar))
        except EnvioFallido as fallo:
            logger.error('SkarOS no ha recibido la compra %s: %s', purchase_id, fallo)
            if not fallo.de_la_compra:
                return False
        CompraPendiente.objects.filter(id__in=filas).delete()
    return True

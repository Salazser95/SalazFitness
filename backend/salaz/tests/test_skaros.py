"""
Envio de compras a SkarOS: que se apunta, que viaja y que pasa si falla.
Ninguna prueba sale a la red: requests.post esta siempre sustituido.
"""

import datetime
from decimal import Decimal
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone

from salaz import skaros
from salaz.management.commands.enviar_compras import PAUSA, PAUSA_MAXIMA, siguiente_pausa
from salaz.models import CompraPendiente, Household, Purchase, PurchaseItem
from salaz.tests.test_api import SalazApiTestCase


def guardar(objeto, **cambios):
    for campo, valor in cambios.items():
        setattr(objeto, campo, valor)
    objeto.save()


def respuesta(codigo=200, cuerpo=None):
    return mock.Mock(status_code=codigo, json=mock.Mock(return_value={'received': 1} if cuerpo is None else cuerpo))


class EnvioSkarosTests(SalazApiTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='alice', password='pw')
        self.casa = Household.objects.create(owner=self.user, name='Casa')
        self.otra = Household.objects.create(owner=self.user, name='Otra')
        ajustes = override_settings(
            SALAZ_SKAROS_URL='https://skaros.example.test/',
            SALAZ_SKAROS_APIKEY='publicable',
            SALAZ_SKAROS_CLAVE='clave-de-prueba',
            SALAZ_SKAROS_HOGAR=str(self.casa.pk),
        )
        ajustes.enable()
        self.addCleanup(ajustes.disable)
        parche = mock.patch('salaz.skaros.requests.post', return_value=respuesta())
        self.post = parche.start()
        self.addCleanup(parche.stop)

    def compra(self, hogar=None, **datos):
        campos = {
            'household': hogar or self.casa,
            'date': datetime.date(2026, 12, 10),
            'description': 'Compra semanal',
            'supermarket': 'Mercat Prova',
            **datos,
        }
        return Purchase.objects.create(**campos)

    def linea(self, compra, precio, purchased=True):
        return PurchaseItem.objects.create(
            purchase=compra, name='pan', amount=1, unit='unit', price=Decimal(precio), purchased=purchased
        )

    def enviadas_ahora(self):
        """Envia lo pendiente y devuelve solo lo que ha salido en esta vuelta."""
        self.post.reset_mock()
        skaros.enviar_pendientes()
        return [ll.kwargs['json']['p_purchases'][0] for ll in self.post.call_args_list]

    # ------------------------------------------------------------ que viaja

    def test_varios_cambios_son_un_envio_con_el_estado_actual(self):
        compra = self.compra()
        self.linea(compra, '80.00')
        self.linea(compra, '6.40')
        self.linea(compra, '3.00', purchased=False)

        self.assertEqual(
            self.enviadas_ahora(),
            [{'id': str(compra.pk), 'date': '2026-12-10', 'total': '86.40', 'store': 'Mercat Prova'}],
        )
        llamada = self.post.call_args
        self.assertEqual(llamada.args[0], 'https://skaros.example.test/rest/v1/rpc/report_purchases')
        self.assertEqual(llamada.kwargs['headers'], {'apikey': 'publicable'})
        self.assertFalse(llamada.kwargs['allow_redirects'])
        self.assertEqual(self.enviadas_ahora(), [])

    def test_una_tanda_comprada_antes_de_su_dia_es_de_hoy(self):
        compra = self.compra(date=timezone.localdate() + datetime.timedelta(days=5))
        self.assertEqual(skaros.estado_actual(compra.pk, self.casa.pk)['date'], timezone.localdate().isoformat())

    def test_corregir_desmarcar_y_borrar_una_linea_vuelve_a_enviar(self):
        linea = self.linea(self.compra(), '5.00')
        self.assertEqual(self.enviadas_ahora()[0]['total'], '5.00')
        guardar(linea, price=Decimal('7.50'))
        self.assertEqual(self.enviadas_ahora()[0]['total'], '7.50')
        guardar(linea, purchased=False)
        self.assertEqual(self.enviadas_ahora()[0]['total'], '0.00')
        linea.delete()
        self.assertEqual(self.enviadas_ahora()[0]['total'], '0.00')

    def test_borrar_la_compra_o_el_hogar_se_cuenta(self):
        una, dos = self.compra(), self.compra()
        self.linea(una, '5.00')
        una_pk, dos_pk = una.pk, dos.pk
        self.enviadas_ahora()
        una.delete()
        self.assertEqual(self.enviadas_ahora(), [{'id': str(una_pk), 'deleted': True}])
        self.casa.delete()
        self.assertEqual(self.enviadas_ahora(), [{'id': str(dos_pk), 'deleted': True}])

    def test_pasar_una_linea_a_otra_compra_cambia_las_dos(self):
        una, dos = self.compra(), self.compra()
        linea = self.linea(una, '5.00')
        self.enviadas_ahora()
        guardar(linea, purchase=dos)
        self.assertEqual(
            {e['id']: e['total'] for e in self.enviadas_ahora()}, {str(una.pk): '0.00', str(dos.pk): '5.00'}
        )

    # --------------------------------------------------------- un solo hogar

    def test_las_compras_de_otro_hogar_no_viajan(self):
        compra = self.compra(hogar=self.otra)
        self.linea(compra, '5.00')
        compra.delete()
        self.assertFalse(CompraPendiente.objects.exists())

    def test_una_compra_que_pasa_a_otro_hogar_se_retira(self):
        compra = self.compra()
        self.enviadas_ahora()
        guardar(compra, household=self.otra)
        self.assertEqual(self.enviadas_ahora(), [{'id': str(compra.pk), 'deleted': True}])

    # --------------------------------------------------------------- apagado

    def test_apagado_si_falta_algo_o_no_es_https(self):
        for ajuste, valor in (
            ('SALAZ_SKAROS_URL', ''),
            ('SALAZ_SKAROS_URL', 'http://skaros.example.test'),
            ('SALAZ_SKAROS_URL', 'https://[mal'),
            ('SALAZ_SKAROS_APIKEY', ''),
            ('SALAZ_SKAROS_CLAVE', ''),
            ('SALAZ_SKAROS_HOGAR', ''),
            ('SALAZ_SKAROS_HOGAR', 'todos'),
        ):
            with self.subTest(ajuste=ajuste, valor=valor), override_settings(**{ajuste: valor}):
                self.linea(self.compra(), '5.00')
                self.assertFalse(CompraPendiente.objects.exists())
                self.assertEqual(self.enviadas_ahora(), [])

    # ---------------------------------------------------------------- fallos

    def test_sin_conexion_se_guarda_igual_y_se_reintenta_con_el_ultimo_estado(self):
        linea = self.linea(self.compra(), '5.00')
        self.post.side_effect = requests.ConnectionError('clave-de-prueba')
        with self.assertLogs('salaz.skaros', 'ERROR') as registro:
            self.assertFalse(skaros.enviar_pendientes())
        self.assertNotIn('clave-de-prueba', ' '.join(registro.output))

        guardar(linea, price=Decimal('9.00'))
        self.post.side_effect = None
        self.assertEqual([e['total'] for e in self.enviadas_ahora()], ['9.00'])

    def test_una_clave_rechazada_para_la_vuelta(self):
        self.compra()
        self.compra()
        self.post.return_value = respuesta(401)
        with self.assertLogs('salaz.skaros', 'ERROR'):
            self.assertFalse(skaros.enviar_pendientes())
        self.assertEqual(self.post.call_count, 1)

    def test_un_200_que_no_es_de_skaros_no_cuenta_como_recibido(self):
        self.compra()
        self.post.return_value = respuesta(200, {'hola': 'mundo'})
        with self.assertLogs('salaz.skaros', 'ERROR'):
            self.assertFalse(skaros.enviar_pendientes())
        self.assertTrue(CompraPendiente.objects.exists())

    def test_una_compra_rechazada_no_frena_a_las_demas_y_vuelve_al_corregirla(self):
        mala = self.compra(date=datetime.date(1999, 1, 1))
        self.compra()
        self.post.side_effect = [respuesta(400), respuesta()]
        with self.assertLogs('salaz.skaros', 'ERROR'):
            self.assertTrue(skaros.enviar_pendientes())
        self.assertFalse(CompraPendiente.objects.exists())
        self.post.side_effect = None
        guardar(mala, date=datetime.date(2026, 12, 10))
        self.assertEqual([e['id'] for e in self.enviadas_ahora()], [str(mala.pk)])

    def test_un_cambio_durante_el_envio_no_se_pierde(self):
        compra = self.compra()

        def cambia_mientras_se_envia(*args, **kwargs):
            self.linea(compra, '4.00')
            return respuesta()

        self.post.side_effect = cambia_mientras_se_envia
        skaros.enviar_pendientes()
        self.post.side_effect = None
        self.assertEqual([e['total'] for e in self.enviadas_ahora()], ['4.00'])

    def test_si_no_se_puede_apuntar_la_compra_se_guarda(self):
        with mock.patch.object(CompraPendiente.objects, 'create', side_effect=RuntimeError):
            with self.assertLogs('salaz.skaros', 'ERROR'):
                compra = self.compra()
        self.assertTrue(Purchase.objects.filter(pk=compra.pk).exists())

    def test_la_pausa_crece_con_los_fallos_y_vuelve(self):
        self.assertEqual(siguiente_pausa(PAUSA, False), PAUSA * 2)
        self.assertEqual(siguiente_pausa(PAUSA_MAXIMA, False), PAUSA_MAXIMA)
        self.assertEqual(siguiente_pausa(PAUSA_MAXIMA, True), PAUSA)

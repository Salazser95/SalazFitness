"""
Transcripcion de la foto de un ticket a texto, via la API de vision de Claude.

Proveedor enchufable, tal y como lo dejaba anticipado la nota de
ReceiptViewSet en api/views.py: esto solo rellena `Receipt.markdown` a partir
de la foto ya subida. El resto de la cadena (tickets.parsear_ticket(),
revisar, confirmar) no sabe ni le importa de donde ha salido ese texto -- por
eso este modulo no toca nada fuera de si mismo, y por eso es facil de quitar
o sustituir por otro proveedor el dia de manana.

Aislado de Django a proposito, igual que tickets.py: la unica dependencia
externa es el SDK oficial `anthropic`. Import perezoso (dentro de la
funcion, no aqui arriba): esta pieza es opcional -- si el paquete no esta
instalado en un entorno dado (por ejemplo un venv local sin la clave
configurada), el resto de la app tiene que poder arrancar igual, no solo
fallar con un ModuleNotFoundError al cargar las vistas.
"""

from __future__ import annotations

import base64
import mimetypes
import os


class TranscripcionNoDisponible(Exception):
    """No hay ANTHROPIC_API_KEY configurada, o la clave no es valida."""


class TranscripcionFallida(Exception):
    """La llamada a Claude ha fallado, o no ha devuelto texto util."""


_TIPOS_SOPORTADOS = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}

# El formato de linea tiene que casar con lo que tickets.py sabe interpretar
# (ver sus patrones _RE_*): se le pide a Claude que TRANSCRIBA cada linea tal
# cual la imprime el ticket -- sin normalizar un formato a otro -- porque
# tickets.py ya sabe leer las dos variantes de producto a peso que existen en
# tickets reales (ver el comentario de _RE_PESO_UNA_LINEA en tickets.py):
# unos supermercados imprimen el peso en una linea de continuacion aparte
# (Mercadona) y otros lo imprimen delante del nombre, en la misma linea
# (los de Andorra probados: 100% Preus Baixos, Family Cash). Pedirle a Claude
# que reformatee uno como el otro es introducir un paso donde puede
# equivocarse solo -- copiar tal cual es mas fiable.
_PROMPT = """Transcribe este ticket de supermercado a texto plano, linea por linea, tal \
y como aparece impreso. No traduzcas ni corrijas nada, ni siquiera erratas: copia \
los nombres de producto exactamente como estan escritos en la foto, en el idioma en \
que esten (catalan, castellano...).

EMPIEZA en la primera linea de producto (justo despues de la cabecera de columnas, \
si la hay, tipo "UTS DESCRIPCIO PREU IMPORT") y TERMINA en la linea del TOTAL. \
No transcribas el membrete de arriba (nombre del comercio salvo que sea claramente \
identificable, direccion, telefono, NIF/NRT, numero de ticket, nombre del cajero, \
numero de tarjeta de cliente enmascarado) ni nada de debajo del TOTAL (desglose de \
IVA, forma de pago, autorizacion de la tarjeta, codigos de barras, QR, wifi, \
politica de devoluciones). Esas partes no aportan nada util y solo meten ruido.

Usa exactamente el formato de linea que tenga CADA producto en la foto (no los \
mezcles ni conviertas uno en otro):

- Unidades + precio unitario + importe: "2 PAN DE MOLDE 1,50 3,00"
- Unidades + importe, sin precio unitario: "3 YOGUR NATURAL 2,10"
- Peso en DOS lineas (nombre+importe, y debajo el peso con su precio por kg/l) \
-- formato Mercadona:
  "TOMATE PERA 1,85"
  "0,760 kg 2,50 EUR/kg"
- Peso en UNA sola linea, con la cantidad en kg delante del nombre (numero CON \
coma decimal, nunca entero) -- formato de otros supermercados, por ejemplo de \
Andorra: "1,15 ALBERGINIA KG 2,09 2,40" (1,15 kg, a 2,09 EUR/kg, importe 2,40).
- Descuento de un producto, impreso justo debajo de su linea: copialo tal cual, \
con el guion, la palabra "Descompte"/"Descuento", el porcentaje y el importe \
negativo, por ejemplo: "- Descompte: 33,33% -1,49". No calcules tu el precio ya \
descontado ni omitas esta linea: tickets.py se encarga de restarlo.
- Incluye tambien, cada una en su propia linea y donde aparezcan: el nombre del \
supermercado, la fecha en formato DD/MM/AAAA, y la linea del TOTAL con su importe.

No inventes ninguna linea que no veas en la foto. No anadas explicaciones, \
encabezados ni Markdown: devuelve solo las lineas transcritas, una por linea."""


def transcribir_ticket(imagen_bytes: bytes, nombre_archivo: str) -> str:
    """
    Manda la foto del ticket a Claude y devuelve el texto transcrito.

    Ese texto es exactamente lo que el usuario habria pegado a mano: queda
    en `Receipt.markdown` para que lo revise (y corrija si hace falta) antes
    de llamar a /analizar/, nunca se analiza aqui directamente.
    """
    api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    if not api_key:
        raise TranscripcionNoDisponible('No hay ANTHROPIC_API_KEY configurada en el servidor.')

    try:
        import anthropic
    except ImportError as exc:
        raise TranscripcionNoDisponible('Falta instalar el paquete "anthropic" en este entorno.') from exc

    media_type = mimetypes.guess_type(nombre_archivo)[0] or 'image/jpeg'
    if media_type not in _TIPOS_SOPORTADOS:
        media_type = 'image/jpeg'
    imagen_b64 = base64.standard_b64encode(imagen_bytes).decode('ascii')

    client = anthropic.Anthropic(api_key=api_key)
    try:
        response = client.messages.create(
            model='claude-opus-5',
            max_tokens=4096,
            messages=[{
                'role': 'user',
                'content': [
                    {
                        'type': 'image',
                        'source': {'type': 'base64', 'media_type': media_type, 'data': imagen_b64},
                    },
                    {'type': 'text', 'text': _PROMPT},
                ],
            }],
        )
    except anthropic.AuthenticationError as exc:
        raise TranscripcionNoDisponible('La clave de Claude configurada no es valida.') from exc
    except anthropic.APIStatusError as exc:
        raise TranscripcionFallida(f'Claude no ha podido procesar la foto ({exc.status_code}).') from exc
    except anthropic.APIConnectionError as exc:
        raise TranscripcionFallida('No se ha podido contactar con Claude.') from exc

    texto = '\n'.join(bloque.text for bloque in response.content if bloque.type == 'text').strip()
    if not texto:
        raise TranscripcionFallida('Claude no ha devuelto ningun texto para esta foto.')
    return texto

"""
Envia a SkarOS las compras que han cambiado (ver salaz/skaros.py).

    manage.py enviar_compras            una vez
    manage.py enviar_compras --bucle    se queda enviando; lo lanza deploy/arrancar.sh

Un solo proceso a la vez: con dos, un envio viejo podria llegar despues del nuevo.
"""

import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from salaz import skaros

logger = logging.getLogger('salaz.skaros')

#: Segundos entre vueltas. Tambien agrupa: marcar diez lineas seguidas es un envio o dos.
PAUSA = 30
#: Tras un fallo la pausa se dobla hasta este tope.
PAUSA_MAXIMA = 900


def siguiente_pausa(pausa: int, todo_bien: bool) -> int:
    return PAUSA if todo_bien else min(pausa * 2, PAUSA_MAXIMA)


class Command(BaseCommand):
    help = 'Envia a SkarOS las compras del hogar configurado que han cambiado.'

    def add_arguments(self, parser):
        parser.add_argument('--bucle', action='store_true', help='Sigue enviando hasta que se pare el proceso.')

    def handle(self, *args, **options):
        if skaros.destino() is None:
            self.stdout.write('SkarOS no esta configurado: no se envia nada.')
            return
        if not options['bucle']:
            skaros.enviar_pendientes()
            return

        pausa = PAUSA
        while True:
            try:
                close_old_connections()
                todo_bien = skaros.enviar_pendientes()
            except Exception:
                # MySQL reiniciando, por ejemplo. Si el bucle muriera, no
                # volveria a enviarse nada hasta reiniciar el contenedor.
                logger.exception('Fallo al enviar compras a SkarOS')
                todo_bien = False
            pausa = siguiente_pausa(pausa, todo_bien)
            time.sleep(pausa)

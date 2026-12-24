from django.db import models


class CompraPendiente(models.Model):
    """
    "Esta compra ha cambiado y SkarOS todavia no lo sabe" (ver salaz/skaros.py).

    Una fila por cambio y ningun dato de la compra: al enviar se lee como esta
    en ese momento, asi que da igual cuantas veces cambio o cuanto se tardo.
    Son filas sueltas, y no una por compra que se va actualizando, para que dos
    personas marcando lineas a la vez no compitan por la misma fila.

    `purchase_id` no es una clave ajena a proposito: tiene que sobrevivir al
    borrado de la compra, que es justo lo que hay que contar.
    """

    purchase_id = models.BigIntegerField(db_index=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'compra {self.purchase_id} (#{self.pk})'

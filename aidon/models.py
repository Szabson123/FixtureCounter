from django.db import models
from django.db import models
from django.db.models import Q


class PalletFullInfo(models.Model):
    db_board_id = models.IntegerField()
    pallet_number = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    full_used = models.BooleanField(default=False)
    product = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['product', 'db_board_id', 'pallet_number'],
                name='unique_product_board_pallet'
            )
        ]
        indexes = [
            models.Index(
                fields=['pallet_number'],
                name='idx_active_pallet_num',
                condition=Q(full_used=False)
            ),
            models.Index(
                fields=['product', 'db_board_id'],
                name='idx_product_db_board_id'
            ),
        ]


class SnToBoard(models.Model):
    pallet = models.ForeignKey(PalletFullInfo, on_delete=models.CASCADE, related_name='sn_boards')
    sn = models.CharField(max_length=255, db_index=True)
    place_num = models.IntegerField()
    aoi_result = models.BooleanField(null=True, blank=True)
    ict_result = models.BooleanField(null=True, blank=True)
    fvt_result = models.BooleanField(null=True, blank=True)
    full_result = models.BooleanField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['pallet', 'place_num'], name='idx_sn_pallet_place'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['pallet', 'place_num'],
                name='unique_pallet_place'
            )
        ]

class BoxSize(models.Model):
    """Globalna liczba sztuk w kartonie Aidon (jeden wiersz, edytowany w adminie).

    MesBetter czyta ją z tabeli aidon_boxsize i wysyła na ekran pakowania,
    gdzie dzieli batchSize z QAV na kartony.
    """
    pieces_per_box = models.PositiveIntegerField(default=215, verbose_name="Sztuk w kartonie")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Zmieniono")

    class Meta:
        verbose_name = "Rozmiar kartonu"
        verbose_name_plural = "Rozmiar kartonu"

    def __str__(self):
        return f"{self.pieces_per_box} szt. / karton"


# Palletka numer
# SN NUMER 1, 2, 3...
# DATA 
# DB BOARD ID -> WAŻNE UNIKALNE SAMO I UNIKALNE Z PALLET NUMBER
# POZYCJA -> 0 TO PALETKA
# RESULT W OSTATNIM PROCESIE (NA TERAZ USTALAM ŻE MOGA BYC TYLKO 2 FVT i ICT, AOI
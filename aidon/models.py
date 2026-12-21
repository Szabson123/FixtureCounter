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
    gdzie dzieli batchSize z QAV na kartony. Tu jest też Phase ID dla check prev phase.
    """
    pieces_per_box = models.PositiveIntegerField(default=215, verbose_name="Sztuk w kartonie")
    # Faza sprawdzana przez checkprevphase w QAV dla każdej płytki na pakowaniu.
    prev_phase_id = models.PositiveIntegerField(default=62001283, verbose_name="Phase ID (check prev phase)")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Zmieniono")

    class Meta:
        verbose_name = "Rozmiar kartonu"
        verbose_name_plural = "Rozmiar kartonu"

    def __str__(self):
        return f"{self.pieces_per_box} szt. / karton"


class ManualPalletRegistration(models.Model):
    """Audyt ręcznej rejestracji palety (ekran /aidon/manual-pallet).

    Ręczna paleta to zwykły wiersz PalletFullInfo z product='MANUAL' i ujemnym
    db_board_id - dzięki temu nie rusza znacznika synchronizacji AOI w MesBetter
    (MAX(db_board_id) per host MySQL), a gdy paleta przejdzie normalnie przez AOI,
    synchronizacja sama zamknie wpis ręczny.
    """
    pallet = models.ForeignKey(
        PalletFullInfo, on_delete=models.SET_NULL, null=True, related_name='manual_registrations'
    )
    pallet_number = models.CharField(max_length=255)
    db_board_id = models.IntegerField()
    # {"1": "SN...", "2": ...} - place_num -> SN, puste sloty pominięte
    slots = models.JSONField()
    # zamknięte palety: [{"id", "db_board_id", "product", "sns": {...}}]
    closed_pallets = models.JSONField(default=list)
    # ostrzeżenia pokazane operatorowi i zaakceptowane (np. SN z AOI FAIL)
    warnings = models.JSONField(default=list)
    operator = models.CharField(max_length=255, blank=True)
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Ręczna rejestracja palety"
        verbose_name_plural = "Ręczne rejestracje palet"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.pallet_number} ({self.db_board_id}) {self.created_at:%Y-%m-%d %H:%M}"



class BoxingBatch(models.Model):
    """Historia batchy QAV widzianych na pakowaniu Aidon.

    Zapisuje MesBetter (utils/boxing_tracker.py) przy każdym odczycie z receive-data.
    Otwarty batch ma closed_at = NULL; zamyka go zmiana numeru batcha / produktu
    albo stan QAV inny niż "In Progress".
    """
    CLOSE_COMPLETED = 'completed'
    CLOSE_BATCH_CHANGED = 'batch_changed'
    CLOSE_STATE_CHANGED = 'state_changed'
    CLOSE_REASONS = [
        (CLOSE_COMPLETED, 'Zakończony (komplet sztuk)'),
        (CLOSE_BATCH_CHANGED, 'Zmiana batcha przed końcem'),
        (CLOSE_STATE_CHANGED, 'Zmiana stanu QAV przed końcem'),
    ]

    internal_code = models.CharField(max_length=64, verbose_name="Kod produktu")
    qav_batch = models.IntegerField(verbose_name="Batch QAV")
    boxing_code = models.CharField(max_length=128, blank=True, verbose_name="Boxing code")
    batch_size = models.PositiveIntegerField(verbose_name="Wielkość batcha")
    # Aktualny rozmiar kartonu batcha - zmiana w adminie przelicza kartony od następnego odczytu (jak ekran).
    box_size = models.PositiveIntegerField(verbose_name="Sztuk w kartonie")
    # Sztuki przy pierwszym odczycie (albo przy zmianie rozmiaru kartonu) - kartony zapełnione
    # wcześniej nie dostają kart "rozpoczęty"/"zakończony".
    baseline_pieces = models.PositiveIntegerField(default=0, verbose_name="Sztuki przy pierwszym odczycie")
    tot_pieces = models.PositiveIntegerField(default=0, verbose_name="Sztuki")
    qav_state = models.CharField(max_length=64, blank=True, verbose_name="Stan QAV")
    last_msn = models.CharField(max_length=64, blank=True, verbose_name="Ostatni SN")
    first_seen_at = models.DateTimeField(verbose_name="Pierwszy odczyt")
    last_seen_at = models.DateTimeField(verbose_name="Ostatni odczyt")
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name="Zamknięty")
    close_reason = models.CharField(max_length=32, choices=CLOSE_REASONS, blank=True, verbose_name="Powód zamknięcia")

    class Meta:
        verbose_name = "Batch pakowania"
        verbose_name_plural = "Batche pakowania"
        ordering = ['-first_seen_at']
        constraints = [
            models.UniqueConstraint(fields=['internal_code', 'qav_batch'], name='unique_boxing_batch'),
        ]

    def __str__(self):
        return f"Batch {self.qav_batch} ({self.internal_code}) {self.tot_pieces}/{self.batch_size}"


class CartonPrintJob(models.Model):
    """Karta kartonu do wydrukowania przez stanowisko pakowania (Edge z ?drukarka=1).

    Tworzy MesBetter, drukuje przeglądarka i odsyła printed_at.
    Unikalność (batch, rozmiar kartonu, karton, rodzaj) pilnuje, żeby żadna karta nie wyszła dwa razy;
    rozmiar w kluczu, bo po zmianie rozmiaru w trakcie batcha kartony liczą się od nowa.
    """
    KIND_STARTED = 'started'
    KIND_FINISHED = 'finished'
    KIND_FINAL = 'final'
    KINDS = [(KIND_STARTED, 'Rozpoczęty'), (KIND_FINISHED, 'Zakończony'), (KIND_FINAL, 'Koniec batcha (przedruk)')]

    batch = models.ForeignKey(BoxingBatch, on_delete=models.CASCADE, related_name='print_jobs', verbose_name="Batch")
    carton_index = models.PositiveIntegerField(verbose_name="Karton")
    kind = models.CharField(max_length=16, choices=KINDS, verbose_name="Rodzaj")
    box_size = models.PositiveIntegerField(default=0, verbose_name="Sztuk w kartonie")
    # Dane karty w chwili zdarzenia (format CartonCardData z frontu).
    card = models.JSONField(verbose_name="Dane karty")
    created_at = models.DateTimeField(verbose_name="Utworzono")
    printed_at = models.DateTimeField(null=True, blank=True, verbose_name="Wydrukowano")

    class Meta:
        verbose_name = "Wydruk karty kartonu"
        verbose_name_plural = "Wydruki kart kartonów"
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['batch', 'box_size', 'carton_index', 'kind'],
                                    name='unique_carton_print_job_box'),
        ]

    def __str__(self):
        return f"Batch {self.batch.qav_batch} karton {self.carton_index} - {self.get_kind_display()}"

# Palletka numer
# SN NUMER 1, 2, 3...
# DATA 
# DB BOARD ID -> WAŻNE UNIKALNE SAMO I UNIKALNE Z PALLET NUMBER
# POZYCJA -> 0 TO PALETKA
# RESULT W OSTATNIM PROCESIE (NA TERAZ USTALAM ŻE MOGA BYC TYLKO 2 FVT i ICT, AOI
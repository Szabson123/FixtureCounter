from django.contrib import admin
from .models import *

@admin.register(SnToBoard)
class SnToBoardAdmin(admin.ModelAdmin):
    list_display = (
        'sn',
        'pallet',
        'place_num',
        'aoi_result',
        'ict_result',
        'fvt_result',
        'full_result',
    )
    list_filter = ('full_result', 'pallet')
    search_fields = ('sn',)

@admin.register(PalletFullInfo)
class PalletFullInfoAdmin(admin.ModelAdmin):
    list_display = ('pallet_number', 'db_board_id', 'full_used', 'created_at')

@admin.register(ManualPalletRegistration)
class ManualPalletRegistrationAdmin(admin.ModelAdmin):
    """Audyt ręcznych rejestracji - tylko podgląd."""
    list_display = ('pallet_number', 'db_board_id', 'operator', 'client_ip', 'created_at')
    search_fields = ('pallet_number', 'operator')
    readonly_fields = [f.name for f in ManualPalletRegistration._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BoxSize)
class BoxSizeAdmin(admin.ModelAdmin):
    """Jeden wiersz z wartością - można go tylko edytować, nie dodawać drugiego ani usuwać."""
    list_display = ('pieces_per_box', 'prev_phase_id', 'updated_at')

    def has_add_permission(self, request):
        return not BoxSize.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


class CartonPrintJobInline(admin.TabularInline):
    model = CartonPrintJob
    extra = 0
    can_delete = False
    fields = ('carton_index', 'kind', 'box_size', 'created_at', 'printed_at')
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(BoxingBatch)
class BoxingBatchAdmin(admin.ModelAdmin):
    """Historia batchy - zapisuje MesBetter, w adminie tylko podgląd."""
    list_display = ('qav_batch', 'internal_code', 'boxing_code', 'tot_pieces', 'batch_size', 'box_size',
                    'qav_state', 'first_seen_at', 'closed_at', 'close_reason')
    list_filter = ('close_reason', 'internal_code')
    search_fields = ('qav_batch', 'internal_code', 'boxing_code')
    inlines = [CartonPrintJobInline]

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(CartonPrintJob)
class CartonPrintJobAdmin(admin.ModelAdmin):
    """Kolejka wydruków. Wyczyszczenie "Wydrukowano" (printed_at) drukuje kartę ponownie."""
    list_display = ('batch', 'carton_index', 'kind', 'box_size', 'created_at', 'printed_at')
    list_filter = ('kind',)
    readonly_fields = ('batch', 'carton_index', 'kind', 'box_size', 'card', 'created_at')

    def has_add_permission(self, request):
        return False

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
    list_display = ('pieces_per_box', 'updated_at')

    def has_add_permission(self, request):
        return not BoxSize.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

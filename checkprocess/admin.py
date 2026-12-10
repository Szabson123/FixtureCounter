from django.contrib import admin
from .models import *


admin.site.register(Product)

@admin.register(ProductObject)
class ProductObjectAdmin(admin.ModelAdmin):
    list_display = ('serial_number', 'full_sn', 'product', 'current_process', 'current_place', 'created_at')
    search_fields = ('serial_number', 'full_sn')
    
admin.site.register(ProductProcess)
admin.site.register(ProductObjectProcess)
admin.site.register(ProductObjectProcessLog)
admin.site.register(Place)
admin.site.register(AppToKill)
admin.site.register(SubProduct)
admin.site.register(Edge)
admin.site.register(ProductProcessDefault)
admin.site.register(ProductProcessCondition)
admin.site.register(ProductProcessStart)
admin.site.register(ProductProcessEnding)
admin.site.register(OneToOneMap)
admin.site.register(LastProductOnPlace)
admin.site.register(ConditionLog)
admin.site.register(PlaceGroupToAppKill)
admin.site.register(EdgeOptionsSets)
admin.site.register(LogFromSpi)
admin.site.register(MessageToApp)
admin.site.register(ProductProcessFields)

@admin.register(LogFromMistake)
class LogFromMistakeAdmin(admin.ModelAdmin):
    readonly_fields = ("date_time",)

@admin.register(DataBasesSpiMapNew)
class DataBasesSpiMapNewAdmin(admin.ModelAdmin):
    list_display = ('data_base_name', 'ip', 'line_name', 'active')
    filter_horizontal = ('places_to_kill',)

@admin.register(PasteIncident)
class PasteIncidentAdmin(admin.ModelAdmin):
    list_display = ('group', 'spi_pcb_name', 'retooled_pcb_name', 'incident_type', 'level', 'status', 'detected_at', 'resolved_by')
    list_filter = ('status', 'level', 'incident_type', 'group')


@admin.register(PasteApproval)
class PasteApprovalAdmin(admin.ModelAdmin):
    list_display = ('spi_code', 'retooled_code', 'group', 'permanent', 'valid_until', 'approved_by', 'revoked_at')
    list_filter = ('permanent', 'group')


@admin.register(AppOfflineAlert)
class AppOfflineAlertAdmin(admin.ModelAdmin):
    list_display = ('group', 'status', 'last_seen_at', 'detected_at', 'back_online_at', 'spi_cycles_while_offline')
    list_filter = ('status', 'group')


@admin.register(KillEvent)
class KillEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'group_name', 'place_name', 'action', 'source', 'who')
    list_filter = ('action', 'source', 'group_name')
    search_fields = ('reason', 'who')


@admin.register(ProductObjectAdminLog)
class ProductObjectAdminLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'product_sn', 'action', 'who', 'summary')
    list_filter = ('action',)
    search_fields = ('product_sn', 'who', 'summary')
    readonly_fields = [f.name for f in ProductObjectAdminLog._meta.fields]


@admin.register(DataBasesSpiAsmMapNew)
class DataBasesSpiAsmMapNewAdmin(admin.ModelAdmin):
    list_display = ('data_base_name', 'ip', 'line_name', 'active')
    filter_horizontal = ('places_to_kill',)
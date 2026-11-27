from django.contrib import admin
from .models import *


admin.site.register(MailingGroup)
admin.site.register(UserToMail)


@admin.register(MailingSubscription)
class MailingSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('mail_group', 'event')
    list_filter = ('event',)
    filter_horizontal = ('groups',)
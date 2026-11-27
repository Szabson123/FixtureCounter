from django.db import models


class MailingGroup(models.Model):
    name = models.CharField(max_length=255, unique=True)

    def __str__(self):
        return self.name


class UserToMail(models.Model):
    mail_group = models.ForeignKey(MailingGroup, on_delete=models.CASCADE)
    email = models.EmailField()

    def __str__(self):
        return f'{self.mail_group.name} - {self.email}'


class MailEvent(models.TextChoices):
    PASTE_WARNING = 'paste_warning', 'Pasta - ostrzeżenie (brak przezbrojenia)'
    PASTE_DANGER = 'paste_danger', 'Pasta - zagrożenie (program wyłączony)'
    PASTE_APPROVAL = 'paste_approval', 'Pasta - nadano zgodę'
    APP_OFFLINE = 'app_offline', 'Aplikacja desktopowa offline przy produkcji'


class MailingSubscription(models.Model):
    """Kto (grupa mailingowa) dostaje jakie zdarzenie i z jakich maszyn. Brak maszyn = wszystkie."""
    mail_group = models.ForeignKey(MailingGroup, on_delete=models.CASCADE, related_name='subscriptions')
    event = models.CharField(max_length=32, choices=MailEvent.choices)
    groups = models.ManyToManyField('checkprocess.PlaceGroupToAppKill', blank=True, related_name='mail_subscriptions')

    class Meta:
        unique_together = ('mail_group', 'event')

    def __str__(self):
        names = ', '.join(self.groups.values_list('name', flat=True)) or 'wszystkie'
        return f'{self.mail_group.name} - {self.event} ({names})'

import logging
import threading
from django.conf import settings
from django.core.mail import get_connection, EmailMultiAlternatives
from .models import UserToMail, MailingSubscription

logger = logging.getLogger(__name__)

def _send_emails_process(group_name, subject, body):
    emails = UserToMail.objects.filter(
        mail_group__name=group_name
    ).values_list('email', flat=True)

    connection = get_connection()
    connection.open()
    
    messages = []
    
    for email in emails:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email='spea_card@biton.pl',
            to=[email],
            connection=connection
        )
        messages.append(msg)
        
        if len(messages) >= 20:
            connection.send_messages(messages)
            messages = []
            
    if messages:
        connection.send_messages(messages)
        
    connection.close()

def send_mass_email_threaded(group_name, subject, body):
    email_thread = threading.Thread(
        target=_send_emails_process,
        args=(group_name, subject, body)
    )
    email_thread.start()


def get_event_recipients(event, place_group_id=None):
    """Adresy z grup mailingowych zasubskrybowanych na zdarzenie (dla danej maszyny albo wszystkich)."""
    from django.db.models import Q
    subs = MailingSubscription.objects.filter(event=event)
    if place_group_id is not None:
        subs = subs.filter(Q(groups__isnull=True) | Q(groups__id=place_group_id))
    group_ids = subs.values_list('mail_group_id', flat=True)
    return sorted(set(UserToMail.objects.filter(mail_group_id__in=group_ids).values_list('email', flat=True)))


def _send_event_mail_process(event, place_group_id, subject, body):
    emails = get_event_recipients(event, place_group_id)
    if not emails:
        return
    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email=getattr(settings, 'SOLDERMON_FROM_EMAIL', settings.DEFAULT_FROM_EMAIL),
            to=[],
            bcc=emails,
        )
        msg.send()
    except Exception:
        logger.exception("Nie udało się wysłać maila %s", event)


def send_event_mail_threaded(event, place_group_id, subject, body):
    threading.Thread(
        target=_send_event_mail_process,
        args=(event, place_group_id, subject, body),
        daemon=True,
    ).start()
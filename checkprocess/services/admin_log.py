"""Log zmian obiektów robionych ręcznie w panelu administratora (admin-objects).

Zapis logu nigdy nie przerywa edycji: błąd jest tylko logowany (savepoint + try).
"""
import logging
from datetime import date, datetime

from django.db import transaction
from django.utils import timezone

from checkprocess.models import ProductObjectAdminLog

logger = logging.getLogger(__name__)

# pole modelu -> etykieta w logu (tylko pola edytowalne w panelu)
TRACKED_FIELDS = {
    'product': 'Produkt',
    'current_process': 'Proces',
    'current_place': 'Miejsce',
    'sito_basic_unnamed_place': 'Miejsce w szafie',
    'free_plain_text': 'Program testujący',
    'serial_number': 'Numer seryjny',
    'full_sn': 'Pełny SN',
    'expire_date': 'Data ważności',
    'production_date': 'Data produkcji',
    'exp_date_in_process': 'Data ważności w procesie',
    'quranteen_time': 'Kwarantanna do',
    'max_in_process': 'Maks. czas w procesie',
    'last_move': 'Ostatni ruch',
    'is_mother': 'Matka',
    'ex_mother': 'Była matka',
    'sito_cycle_limit': 'Limit cykli sita',
    'sito_cycles_count': 'Cykle sita',
    'end': 'Zakończony',
    'is_full': 'Pełny',
}

_FK_LABEL = {
    'product': lambda o: o.name,
    'current_process': lambda o: o.label,
    'current_place': lambda o: o.name,
}


def _display(field, value):
    if value is None or value == '':
        return '—'
    if field in _FK_LABEL:
        try:
            return str(_FK_LABEL[field](value))
        except Exception:
            return str(value)
    if isinstance(value, bool):
        return 'Tak' if value else 'Nie'
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.strftime('%Y-%m-%d %H:%M')
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def snapshot(obj):
    """Stan pól śledzonych: {pole: (klucz do porównania, tekst do logu)}."""
    snap = {}
    for field in TRACKED_FIELDS:
        if field in _FK_LABEL:
            key = getattr(obj, f'{field}_id')
            value = getattr(obj, field) if key is not None else None
        else:
            value = getattr(obj, field)
            key = value
        snap[field] = (key, _display(field, value))
    return snap


def diff(before, after):
    changes = []
    for field, label in TRACKED_FIELDS.items():
        old_key, old_txt = before[field]
        new_key, new_txt = after[field]
        if old_key != new_key:
            changes.append({'field': field, 'label': label, 'old': old_txt, 'new': new_txt})
    return changes


def _who(request):
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        return user.username
    return ''


def _save(**kwargs):
    try:
        with transaction.atomic():
            return ProductObjectAdminLog.objects.create(**kwargs)
    except Exception:
        logger.exception("Nie udało się zapisać logu zmiany administratora (%s)", kwargs.get('product_sn'))
        return None


def log_admin_update(obj, before, request):
    """Zapisuje log tylko gdy coś się naprawdę zmieniło. Zwraca log albo None."""
    try:
        changes = diff(before, snapshot(obj))
    except Exception:
        logger.exception("Nie udało się porównać zmian obiektu %s", getattr(obj, 'pk', None))
        return None
    if not changes:
        return None
    summary = '; '.join(f"{c['label']}: {c['old']} → {c['new']}" for c in changes)
    who = _who(request)
    logger.info("ADMIN %s zmienił obiekt %s: %s", who, obj.full_sn, summary)
    return _save(
        product_object=obj, product_sn=obj.full_sn,
        process_id=obj.current_process_id, place_id=obj.current_place_id,
        action=ProductObjectAdminLog.ACTION_UPDATE, who=who, changes=changes, summary=summary,
    )


def log_admin_delete(obj, request):
    """Wołane PRZED usunięciem; log zostaje (FK -> NULL, numer w product_sn)."""
    try:
        place = obj.current_place.name if obj.current_place_id else '—'
        summary = f"Usunięto obiekt {obj.full_sn} (miejsce: {place})"
    except Exception:
        summary = f"Usunięto obiekt {getattr(obj, 'full_sn', '')}"
    who = _who(request)
    logger.info("ADMIN %s: %s", who, summary)
    return _save(
        product_object=obj, product_sn=obj.full_sn,
        process_id=obj.current_process_id, place_id=obj.current_place_id,
        action=ProductObjectAdminLog.ACTION_DELETE, who=who, changes=[], summary=summary,
    )

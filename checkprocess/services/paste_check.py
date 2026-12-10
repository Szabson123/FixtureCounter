"""
Kontrola przezbrojenia pasty - część Django.

Wykrywanie i eskalację robi FixedCyclesSMTCounter (co 15 s, surowy SQL).
Tutaj: normalizacja kodu, odczyt kodu przezbrojonego na maszynie, zamykanie
incydentów przy przezbrojeniu / zgodzie i dane dla /kill-app/.

UWAGA: normalize_pcb_code musi być identyczne jak w
FixedCyclesSMTCounter/utils/paste_check.py.
"""
import logging
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from checkprocess.services.kill_log import record_event

from checkprocess.models import (
    LastProductOnPlace, PasteApproval, PasteCheckMode, PasteIncident,
    PasteIncidentLevel, PasteIncidentStatus,
)

# 15010714-00_str1 -> 15010714 | 15028383_str2 -> 15028383 | 15023707 -> 15023707
killlog = logging.getLogger("killlog")

_PCB_CODE_RE = re.compile(r'^(\d+)(?:-\d+)?(?:_str\d+)?$', re.IGNORECASE)


def normalize_pcb_code(raw):
    """Kod bazowy z pcb_name / printer_name albo None, gdy format nierozpoznany."""
    if not raw:
        return None
    # białe znaki usuwamy w całości - SPI potrafi zapisać np. '15025050_ str1'
    match = _PCB_CODE_RE.match(re.sub(r"\s+", "", str(raw)))
    return match.group(1) if match else None


def get_retooled_on_group(group):
    """Ostatni wpis LastProductOnPlace z kodem na maszynie (grupie) albo None."""
    return (
        LastProductOnPlace.objects
        .filter(place__group=group, name_of_productig_product__isnull=False)
        .exclude(name_of_productig_product='')
        .order_by('-date')
        .first()
    )


def close_incident_on_retooling(group, printer_name, who):
    """
    Wywoływane po przezbrojeniu / starcie produkcji. Zamyka otwarty incydent maszyny,
    jeśli przezbrojono na kod, który aktualnie idzie na SPI. Zwraca zamknięty incydent albo None.
    """
    if group is None:
        return None
    code = normalize_pcb_code(printer_name)
    if code is None:
        return None

    with transaction.atomic():
        incident = (
            PasteIncident.objects.select_for_update()
            .filter(group=group, status=PasteIncidentStatus.OPEN)
            .first()
        )
        if not incident or incident.spi_code != code:
            return None
        incident.status = PasteIncidentStatus.RESOLVED
        incident.resolved_at = timezone.now()
        incident.resolved_by = who
        incident.retooled_pcb_name = printer_name
        incident.retooled_code = code
        incident.save(update_fields=['status', 'resolved_at', 'resolved_by', 'retooled_pcb_name', 'retooled_code'])
        killlog.warning("PASTA: incydent #%s grupy %s ZAMKNIĘTY przezbrojeniem na %s | kto: %s (grupa przestaje być zabijana z powodu pasty)",
                        incident.id, group.name, printer_name, who)
        record_event(action='unblock', source='paste', group=group, who=who, incident=incident,
                     reason=f"incydent pasty #{incident.id} zamknięty przezbrojeniem na {printer_name}")
        return incident


def approve_incident(incident, *, user_name, permanent, minutes, all_groups, comment):
    """Tworzy zgodę na podstawie incydentu i zamyka incydent. Zwraca PasteApproval."""
    with transaction.atomic():
        incident = PasteIncident.objects.select_for_update().get(pk=incident.pk)
        approval = PasteApproval.objects.create(
            group=None if all_groups else incident.group,
            spi_code=incident.code_key,
            retooled_code=incident.retooled_code,
            permanent=permanent,
            valid_until=None if permanent else timezone.now() + timedelta(minutes=minutes),
            approved_by=user_name,
            comment=comment or '',
        )
        if incident.status == PasteIncidentStatus.OPEN:
            incident.status = PasteIncidentStatus.APPROVED
            incident.resolved_at = timezone.now()
            incident.resolved_by = user_name
            incident.approval = approval
            incident.save(update_fields=['status', 'resolved_at', 'resolved_by', 'approval'])
        killlog.warning("PASTA: incydent #%s grupy %s ZAMKNIĘTY ZGODĄ #%s (%s) | kto: %s | komentarz: %s",
                        incident.id, incident.group.name, approval.id,
                        "stała" if permanent else f"{minutes} min", user_name, approval.comment)
        validity = "stała" if permanent else f"{minutes} min"
        record_event(action='unblock', source='paste', group=incident.group, who=user_name, incident=incident,
                     reason=f"incydent pasty #{incident.id} zamknięty zgodą #{approval.id} ({validity}): {approval.comment}")
        return approval


def incident_payload_for_app(group):
    """
    Pole `incident` dla /kill-app/ (tylko tryb enforce). Zwraca (payload|None, kill: bool).
    Stare .exe ignoruje to pole, kill działa jak dotąd.
    """
    if group.paste_check_mode != PasteCheckMode.ENFORCE:
        return None, False

    incident = PasteIncident.objects.filter(group=group, status=PasteIncidentStatus.OPEN).first()
    if not incident:
        return None, False

    seconds_left = max(0, int((incident.deadline - timezone.now()).total_seconds()))
    danger = incident.level == PasteIncidentLevel.DANGER

    if danger:
        message = (f"Program zablokowany: brak przezbrojenia pasty na kod {incident.spi_pcb_name}. "
                   f"Wykonaj przezbrojenie w SolderMon.")
    else:
        minutes = max(1, (seconds_left + 30) // 60)
        message = (f"Nie wczytałeś pasty lutowniczej (przezbrojenie) dla kodu {incident.spi_pcb_name}. "
                   f"Masz {minutes} min, potem program zostanie wyłączony.")

    payload = {
        "id": incident.id,
        "level": incident.level,
        "type": incident.incident_type,
        "spi_pcb_name": incident.spi_pcb_name,
        "retooled_pcb_name": incident.retooled_pcb_name,
        "message": message,
        "seconds_left": 0 if danger else seconds_left,
    }
    return payload, danger

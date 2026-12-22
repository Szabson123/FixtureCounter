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
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from checkprocess.services.kill_log import record_event

from checkprocess.models import (
    LastProductOnPlace, PasteApproval, PasteCheckMode, PasteIncident,
    PasteIncidentLevel, PasteIncidentStatus, PasteIncidentType, Place, ProductObject,
)

# 15010714-00_str1 -> 15010714 | 15031113_00 -> 15031113 | 15028383_str2 -> 15028383 | 15023707 -> 15023707
killlog = logging.getLogger("killlog")

_PCB_CODE_RE = re.compile(r'^(\d+)(?:[-_]\d+)?(?:_str\d+)?$', re.IGNORECASE)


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
            .exclude(incident_type=PasteIncidentType.EMPTY_PLACE)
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


def has_empty_required_place(group):
    """Czy któreś miejsce z places_to_kill (mapa SPI maszyny) jest puste. Ta sama reguła co w SMT Counterze."""
    objects = ProductObject.objects.filter(current_place=OuterRef('pk'), end=False)
    required = (
        Q(spi_maps__line_name=group, spi_maps__active=True)
        | Q(spi_asm_maps__line_name=group, spi_asm_maps__active=True)
    )
    return Place.objects.filter(required).filter(~Exists(objects)).exists()


def close_empty_place_incident(group, who):
    """
    Po włożeniu obiektu na miejsce: zamyka incydent pustego miejsca, gdy nic już nie brakuje.
    Błąd nie może zablokować skanu - SMT Counter i tak zamknie incydent w ciągu ok. 15 s.
    """
    if group is None:
        return None
    try:
        with transaction.atomic():
            incident = (
                PasteIncident.objects.select_for_update()
                .filter(group=group, status=PasteIncidentStatus.OPEN, incident_type=PasteIncidentType.EMPTY_PLACE)
                .first()
            )
            if not incident or has_empty_required_place(group):
                return None
            incident.status = PasteIncidentStatus.RESOLVED
            incident.resolved_at = timezone.now()
            incident.resolved_by = who
            incident.save(update_fields=['status', 'resolved_at', 'resolved_by'])
            killlog.warning("PUSTE MIEJSCE: incydent #%s grupy %s ZAMKNIĘTY - miejsca uzupełnione (%s) | kto: %s",
                            incident.id, group.name, incident.retooled_pcb_name, who)
            record_event(action='unblock', source='paste', group=group, who=who, incident=incident,
                         reason=f"incydent #{incident.id} zamknięty - miejsca uzupełnione ({incident.retooled_pcb_name})")
            return incident
    except Exception:
        killlog.exception("Błąd zamykania incydentu pustego miejsca (grupa %s) - pomijam", group)
        return None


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
    Pole `incident` dla /kill-app/. Zwraca (payload|None, kill: bool).
    Niezgodny kod: tylko tryb enforce. Puste miejsce (places_to_kill): zawsze, niezależnie od paste_check_mode.
    Stare .exe ignoruje to pole, kill działa jak dotąd.
    """
    # mogą być otwarte dwa (niezgodny kod + puste miejsce): najpierw zagrożenie, potem najbliższy termin
    qs = PasteIncident.objects.filter(group=group, status=PasteIncidentStatus.OPEN)
    if group.paste_check_mode != PasteCheckMode.ENFORCE:
        qs = qs.filter(incident_type=PasteIncidentType.EMPTY_PLACE)
    incidents = list(qs.order_by('deadline'))
    if not incidents:
        return None, False
    incident = next((i for i in incidents if i.level == PasteIncidentLevel.DANGER), incidents[0])

    seconds_left = max(0, int((incident.deadline - timezone.now()).total_seconds()))
    danger = incident.level == PasteIncidentLevel.DANGER

    minutes = max(1, (seconds_left + 30) // 60)

    if incident.incident_type == PasteIncidentType.EMPTY_PLACE:
        if danger:
            message = f"Program zablokowany: linia produkuje, a miejsce jest puste. {incident.retooled_pcb_name}. Zeskanuj na linię w SolderMon."
        else:
            message = (f"Linia produkuje, a miejsce jest puste. {incident.retooled_pcb_name}. "
                       f"Masz {minutes} min, potem program zostanie wyłączony.")
    elif danger:
        message = (f"Program zablokowany: brak przezbrojenia pasty na kod {incident.spi_pcb_name}. "
                   f"Wykonaj przezbrojenie w SolderMon.")
    else:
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

"""
Jedno miejsce do zmiany flag kill + czytelny log decyzji (logs/kill.log) + historia w bazie (KillEvent).

Format: "ZABIJAM grupę SMT 5 bo: ..." / "ODBLOKOWUJĘ grupę SMT 5 bo: ...".
Do bazy trafiają zdarzenia i zmiany stanu; powtórki "NADAL ZABIJAM" tylko do pliku.
"""
import hashlib
import logging

from django.core.cache import cache
from django.db import transaction

from checkprocess.models import KillEvent, KillEventAction, KillEventSource

log = logging.getLogger("killlog")

# /kill-app/ odpytują komputery co kilka sekund - ten sam stan powtarzamy w logu najwyżej co tyle sekund
REPEAT_SECONDS = 60


def record_event(*, action, source, reason, group=None, place=None, who=None, incident=None, incident_id=None):
    """Zapis do historii. Błąd zapisu nie może zablokować samej logiki kill."""
    try:
        if group is None and place is not None:
            group = place.group
        # savepoint: nieudany INSERT nie psuje transakcji, w której jest ruch / przezbrojenie
        with transaction.atomic():
            return KillEvent.objects.create(
                group=group,
                group_name=group.name if group else "",
                place=place,
                place_name=place.name if place else "",
                action=action,
                source=source,
                reason=reason or "",
                who=who,
                incident_id=incident.id if incident is not None else incident_id,
            )
    except Exception:
        log.exception("Nie udało się zapisać KillEvent (%s/%s)", action, source)
        return None


def _place_desc(place):
    group = place.group.name if getattr(place, "group", None) else "bez grupy"
    return f"grupę {group} (miejsce '{place.name}')"


def set_kill_flag(app_to_kill, value, reason, who=None, source=KillEventSource.MOVEMENT):
    """Ustawia AppToKill.killing_flag, loguje i zapisuje w historii kto/dlaczego. Zachowuje dotychczasowe save()."""
    previous = app_to_kill.killing_flag
    app_to_kill.killing_flag = value
    app_to_kill.save()

    action = "ZABIJAM" if value else "ODBLOKOWUJĘ"
    change = "" if previous != value else " (flaga już była taka)"
    who_txt = f" | kto: {who}" if who else ""
    log.warning("%s %s bo: %s%s%s", action, _place_desc(app_to_kill.line_name), reason, who_txt, change)
    record_event(
        action=KillEventAction.KILL if value else KillEventAction.UNBLOCK,
        source=source,
        reason=f"{reason}{change}",
        place=app_to_kill.line_name,
        who=who,
    )


def log_kill_decision(group, kill, reasons, unblock_reason="powody ustały", incident_id=None):
    """
    Decyzja /kill-app/. Stan porównywany z ostatnim zdarzeniem w bazie (wspólne dla wszystkich workerów):
    zmiana stanu lub powodów -> plik + baza; ten sam stan zabijania -> tylko plik, co REPEAT_SECONDS.
    Nigdy nie rzuca wyjątku - log nie może wywrócić odpowiedzi /kill-app/.
    """
    try:
        with transaction.atomic():
            _log_kill_decision(group, kill, reasons, unblock_reason, incident_id)
    except Exception:
        log.exception("Błąd logowania decyzji kill dla grupy %s (odpowiedź /kill-app/ idzie normalnie)", group.name)


def _log_kill_decision(group, kill, reasons, unblock_reason, incident_id):
    reason = "; ".join(reasons)
    last = (
        KillEvent.objects.filter(group=group, source=KillEventSource.KILL_APP)
        .order_by("-created_at")
        .values("action", "reason")
        .first()
    )
    last_kill = bool(last and last["action"] == KillEventAction.KILL)

    if kill:
        if last_kill and last["reason"] == reason:
            gid = hashlib.md5(str(group.name).encode("utf-8")).hexdigest()
            if cache.add(f"killlog:repeat:{gid}", 1, REPEAT_SECONDS):
                log.warning("NADAL ZABIJAM grupę %s bo: %s", group.name, reason)
            return
        log.warning("ZABIJAM grupę %s (odpowiedź /kill-app/ kill=true) bo: %s", group.name, reason)
        record_event(action=KillEventAction.KILL, source=KillEventSource.KILL_APP, reason=reason,
                     group=group, who="system", incident_id=incident_id)
    elif last_kill:
        log.warning("ODBLOKOWUJĘ grupę %s (odpowiedź /kill-app/ kill=false) - %s", group.name, unblock_reason)
        record_event(action=KillEventAction.UNBLOCK, source=KillEventSource.KILL_APP, reason=unblock_reason,
                     group=group, who="system")

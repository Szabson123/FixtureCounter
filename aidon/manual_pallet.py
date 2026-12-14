"""Ręczna rejestracja palety Aidon (zamiast wpisu z AOI).

Jak MES (BitronMesBetter) czyta te tabele - na tym opiera się cała logika:
  * ICT in / FCT application / FCT metrology biorą NAJNOWSZĄ aktywną paletę
    (full_used=FALSE) o danym numerze i jej SN z place_num.
  * Synchronizacja AOI liczy znacznik jako MAX(db_board_id) per product (host MySQL)
    -> ręczna paleta MUSI mieć inny product i nie może podbić tego maksimum.
    Dlatego product='MANUAL' i db_board_id ujemne (-1, -2, ...).
  * Gdy AOI później zarejestruje paletę o tym samym numerze, zamyka wszystkie
    aktywne palety z mniejszym db_board_id - czyli także wpis ręczny.

Ręczna paleta dostaje aoi_result=TRUE i full_result=TRUE (AOI PASS), ict/fvt puste.
"""
import re
from dataclasses import dataclass

from django.db import connection, transaction
from django.db.models import Min

from .models import ManualPalletRegistration, PalletFullInfo, SnToBoard

MANUAL_PRODUCT = "MANUAL"
SLOT_COUNT = 4
# Kolejność skanowania = place_num: lewy górny, prawy górny, prawy dolny, lewy dolny.
SLOT_LABELS = {1: "lewy górny", 2: "prawy górny", 3: "prawy dolny", 4: "lewy dolny"}

# Stała blokady doradczej Postgresa - serializuje ręczne rejestracje (przydział ujemnych id).
_ADVISORY_LOCK_KEY = 0x41494430  # "AID0"

_PALLET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]*$")
_SN_RE = re.compile(r"^\S+$")


@dataclass
class ManualPalletError(Exception):
    message: str
    status: int = 400
    code: str = "invalid"


# --- walidacja wejścia -------------------------------------------------------

def normalize_pallet_number(raw) -> str:
    value = (raw or "").strip() if isinstance(raw, str) else ""
    if not value:
        raise ManualPalletError("Podaj numer palety.")
    if len(value) > 255 or not _PALLET_RE.match(value):
        raise ManualPalletError(f"Niepoprawny numer palety: '{value}'.")
    # Ta sama pisownia, jakiej używa AOI (ICT in porównuje numer dokładnie, z wielkością liter).
    existing = (
        PalletFullInfo.objects.filter(pallet_number__iexact=value)
        .order_by("-id")
        .values_list("pallet_number", flat=True)
        .first()
    )
    return existing if existing else value.upper()


def normalize_slots(raw, pallet_number: str) -> dict[int, str]:
    if not isinstance(raw, dict):
        raise ManualPalletError("Pole 'slots' musi być obiektem {place_num: SN}.")

    slots: dict[int, str] = {}
    for key, sn in raw.items():
        try:
            place = int(key)
        except (TypeError, ValueError):
            raise ManualPalletError(f"Niepoprawny numer slotu: '{key}'.")
        if place not in SLOT_LABELS:
            raise ManualPalletError(f"Slot {place} poza zakresem 1-{SLOT_COUNT}.")
        if sn is None:
            continue
        if not isinstance(sn, str):
            raise ManualPalletError(f"SN w slocie {place} musi być tekstem.")
        sn = sn.strip()
        if not sn:
            continue
        if len(sn) > 255 or not _SN_RE.match(sn):
            raise ManualPalletError(f"Niepoprawny SN w slocie {place} ({SLOT_LABELS[place]}): '{sn}'.")
        if sn.upper() == pallet_number.upper():
            raise ManualPalletError(
                f"W slocie {place} ({SLOT_LABELS[place]}) zeskanowano numer palety zamiast SN."
            )
        slots[place] = sn

    if not slots:
        raise ManualPalletError("Zeskanuj przynajmniej jeden SN.")

    seen: dict[str, int] = {}
    for place, sn in sorted(slots.items()):
        if sn in seen:
            raise ManualPalletError(f"SN {sn} zeskanowany dwa razy (slot {seen[sn]} i {place}).")
        seen[sn] = place
    return slots


# --- analiza (podgląd przed zapisem) -----------------------------------------

def _pallet_summary(p: PalletFullInfo) -> dict:
    boards = sorted(p.sn_boards.all(), key=lambda b: b.place_num)
    return {
        "id": p.id,
        "db_board_id": p.db_board_id,
        "product": p.product,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "boards": [
            {
                "place_num": b.place_num,
                "sn": b.sn,
                "aoi_result": b.aoi_result,
                "ict_result": b.ict_result,
                "fvt_result": b.fvt_result,
                "full_result": b.full_result,
            }
            for b in boards
        ],
    }


def _warning(code: str, message: str, sn: str | None = None) -> dict:
    key = f"{code}:{sn}" if sn else code
    return {"key": key, "code": code, "sn": sn, "message": message}


def _blocker(code: str, place: int, sn: str, message: str) -> dict:
    return {"code": code, "place_num": place, "sn": sn, "message": message}


def analyse(pallet_number: str, slots: dict[int, str]) -> dict:
    active = list(
        PalletFullInfo.objects.filter(pallet_number__iexact=pallet_number, full_used=False)
        .prefetch_related("sn_boards")
        .order_by("-id")
    )
    active_ids = {p.id for p in active}
    warnings: list[dict] = []

    if not PalletFullInfo.objects.filter(pallet_number__iexact=pallet_number).exclude(
        product=MANUAL_PRODUCT
    ).exists():
        warnings.append(_warning(
            "pallet_never_in_aoi",
            f"Paleta {pallet_number} nigdy nie przyszła z AOI - sprawdź, czy to na pewno numer palety.",
        ))

    for p in active:
        if any(b.ict_result is not None or b.fvt_result is not None for b in p.sn_boards.all()):
            warnings.append(_warning(
                "active_pallet_has_results",
                f"Zamykana paleta (id {p.id}) ma już wyniki ICT/FVT. Upewnij się, że nie stoi "
                f"teraz na żadnym stanowisku testowym.",
            ))
            break

    blockers: list[dict] = []
    for place, sn in sorted(slots.items()):
        # Tylko wpisy z AOI - wpis ręczny nie może "uzdrowić" SN-a.
        last_aoi = (
            SnToBoard.objects.filter(sn=sn)
            .exclude(pallet__product=MANUAL_PRODUCT)
            .order_by("-id")
            .first()
        )
        if last_aoi is None:
            blockers.append(_blocker(
                "sn_never_in_aoi", place, sn, "Brak w AOI - ten SN nigdy nie przeszedł przez AOI."
            ))
        elif last_aoi.aoi_result is not True:
            blockers.append(_blocker(
                "sn_aoi_fail", place, sn, "AOI FAIL - ostatni wynik AOI tego SN to FAIL."
            ))

        other = (
            SnToBoard.objects.filter(sn=sn, pallet__full_used=False)
            .exclude(pallet_id__in=active_ids)
            .select_related("pallet")
            .order_by("-id")
            .first()
        )
        if other is not None:
            warnings.append(_warning(
                "sn_on_other_active_pallet",
                f"SN {sn} jest już na innej aktywnej palecie {other.pallet.pallet_number} "
                f"(slot {other.place_num}). Tamta paleta NIE zostanie zamknięta.",
                sn,
            ))

    return {
        "pallet_number": pallet_number,
        "slots": {str(k): v for k, v in sorted(slots.items())},
        "slot_labels": {str(k): v for k, v in SLOT_LABELS.items()},
        "active_pallets": [_pallet_summary(p) for p in active],
        "warnings": warnings,
        # Blokady nie da się potwierdzić - dopóki są, zapis jest odrzucany (brak "force AOI").
        "blockers": blockers,
        "can_register": not blockers,
    }


# --- zapis --------------------------------------------------------------------

def _next_manual_db_board_id() -> int:
    current_min = PalletFullInfo.objects.filter(product=MANUAL_PRODUCT).aggregate(
        m=Min("db_board_id")
    )["m"]
    return min(current_min or 0, 0) - 1


def register(
    pallet_number: str,
    slots: dict[int, str],
    expected_close_ids,
    acknowledged_warnings,
    operator: str = "",
    client_ip: str | None = None,
) -> dict:
    expected = {int(i) for i in (expected_close_ids or [])}
    acknowledged = {str(k) for k in (acknowledged_warnings or [])}

    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", [_ADVISORY_LOCK_KEY])

        # Blokujemy aktywne palety o tym numerze - równoległa synchronizacja AOI poczeka.
        locked = list(
            PalletFullInfo.objects.select_for_update()
            .filter(pallet_number__iexact=pallet_number, full_used=False)
            .values_list("id", flat=True)
        )
        if set(locked) != expected:
            raise ManualPalletError(
                "Stan palety zmienił się od sprawdzenia (np. przyszedł nowy wpis z AOI). "
                "Sprawdź paletę jeszcze raz.",
                status=409,
                code="stale",
            )

        analysis = analyse(pallet_number, slots)
        if analysis["blockers"]:
            details = "; ".join(
                f"slot {b['place_num']} ({b['sn']}): {b['message']}" for b in analysis["blockers"]
            )
            raise ManualPalletError(f"Nie można zapisać palety. {details}", status=400, code="blocked")
        missing = [w for w in analysis["warnings"] if w["key"] not in acknowledged]
        if missing:
            raise ManualPalletError(
                "Pojawiły się nowe ostrzeżenia - sprawdź paletę jeszcze raz.",
                status=409,
                code="stale",
            )

        closed_snapshot = analysis["active_pallets"]
        if locked:
            updated = PalletFullInfo.objects.filter(id__in=locked, full_used=False).update(full_used=True)
            if updated != len(locked):
                raise ManualPalletError("Nie udało się zamknąć starych palet.", status=409, code="stale")

        db_board_id = _next_manual_db_board_id()
        pallet = PalletFullInfo.objects.create(
            db_board_id=db_board_id,
            pallet_number=pallet_number,
            product=MANUAL_PRODUCT,
            full_used=False,
        )
        SnToBoard.objects.bulk_create([
            SnToBoard(
                pallet=pallet,
                sn=sn,
                place_num=place,
                aoi_result=True,
                ict_result=None,
                fvt_result=None,
                full_result=True,
            )
            for place, sn in sorted(slots.items())
        ])
        log = ManualPalletRegistration.objects.create(
            pallet=pallet,
            pallet_number=pallet_number,
            db_board_id=db_board_id,
            slots={str(k): v for k, v in sorted(slots.items())},
            closed_pallets=closed_snapshot,
            warnings=analysis["warnings"],
            operator=(operator or "").strip()[:255],
            client_ip=client_ip,
        )

    return {
        "pallet_id": pallet.id,
        "pallet_number": pallet_number,
        "db_board_id": db_board_id,
        "product": MANUAL_PRODUCT,
        "slots": {str(k): v for k, v in sorted(slots.items())},
        "closed_pallet_ids": sorted(locked),
        "registration_id": log.id,
    }

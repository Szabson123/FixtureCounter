import pytest
from django.db import connection
from rest_framework.test import APIClient

from aidon.manual_pallet import MANUAL_PRODUCT
from aidon.models import ManualPalletRegistration, PalletFullInfo, SnToBoard

CHECK = "/api/aidon/manual-pallet/check/"
REGISTER = "/api/aidon/manual-pallet/register/"
AOI_HOST = "10.0.0.1"


@pytest.fixture
def client():
    return APIClient()


def aoi_pallet(number, db_board_id, sns, aoi=True, used=False, product=AOI_HOST):
    p = PalletFullInfo.objects.create(
        db_board_id=db_board_id, pallet_number=number, product=product, full_used=used
    )
    for place, sn in sns.items():
        SnToBoard.objects.create(
            pallet=p, sn=sn, place_num=place, aoi_result=aoi, full_result=aoi
        )
    return p


def aoi_history(*sns, aoi=True):
    """SN-y, które przeszły kiedyś przez AOI (zamknięta paleta z innego numeru)."""
    return aoi_pallet(f"HIST-{sns[0]}", 1, {i + 1: sn for i, sn in enumerate(sns)}, aoi=aoi, used=True)


def check_and_register(client, number, slots, operator="op"):
    chk = client.post(CHECK, {"pallet_number": number, "slots": slots}, format="json")
    assert chk.status_code == 200, chk.data
    body = {
        "pallet_number": number,
        "slots": slots,
        "expected_close_ids": [p["id"] for p in chk.data["active_pallets"]],
        "acknowledged_warnings": [w["key"] for w in chk.data["warnings"]],
        "operator": operator,
    }
    return chk, client.post(REGISTER, body, format="json")


# --- zapytania skopiowane z BitronMesBetter (main.py / get_pallet_info_spea.py) ---

def mes_ict_in(number):
    with connection.cursor() as cur:
        cur.execute(
            """
            WITH latest_pallet AS (
                SELECT id FROM aidon_palletfullinfo
                WHERE pallet_number = %s AND full_used = FALSE
                ORDER BY id DESC LIMIT 1)
            SELECT s.sn, s.place_num FROM latest_pallet p
            LEFT JOIN aidon_sntoboard s ON s.pallet_id = p.id ORDER BY s.place_num
            """,
            [number],
        )
        return cur.fetchall()


def mes_metrology(number):
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT id FROM aidon_palletfullinfo
            WHERE UPPER(pallet_number) = %s AND full_used = FALSE
            ORDER BY created_at DESC LIMIT 1
            """,
            [number.strip().upper()],
        )
        row = cur.fetchone()
        cur.execute(
            "SELECT sn, place_num, full_result FROM aidon_sntoboard WHERE pallet_id = %s ORDER BY place_num",
            [row[0]],
        )
        return cur.fetchall()


def mes_aoi_watermark(product):
    with connection.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(MAX(db_board_id), 0) FROM aidon_palletfullinfo WHERE product = %s", [product]
        )
        return cur.fetchone()[0]


def mes_aoi_close_previous(number, db_board_id):
    with connection.cursor() as cur:
        cur.execute(
            """
            UPDATE aidon_palletfullinfo SET full_used = TRUE
            WHERE UPPER(pallet_number) = UPPER(%s) AND full_used = FALSE AND db_board_id < %s
            """,
            [number, db_board_id],
        )


# --- testy --------------------------------------------------------------------

@pytest.mark.django_db
def test_register_closes_old_and_is_visible_to_mes(client):
    old = aoi_pallet("15028383-15028383-01", 500, {1: "OLD1", 2: "OLD2", 3: "OLD3", 4: "OLD4"})
    slots = {"1": "SN-LG", "2": "SN-PG", "3": "SN-PD", "4": "SN-LD"}
    aoi_history("SN-LG", "SN-PG", "SN-PD", "SN-LD")

    chk, res = check_and_register(client, "15028383-15028383-01", slots)

    assert [p["id"] for p in chk.data["active_pallets"]] == [old.id]
    assert res.status_code == 201, res.data
    old.refresh_from_db()
    assert old.full_used is True

    new = PalletFullInfo.objects.get(id=res.data["pallet_id"])
    assert new.product == MANUAL_PRODUCT and new.db_board_id == -1 and new.full_used is False
    assert list(new.sn_boards.order_by("place_num").values_list("place_num", "sn", "aoi_result", "full_result",
                                                                   "ict_result", "fvt_result")) == [
        (1, "SN-LG", True, True, None, None),
        (2, "SN-PG", True, True, None, None),
        (3, "SN-PD", True, True, None, None),
        (4, "SN-LD", True, True, None, None),
    ]
    assert mes_ict_in("15028383-15028383-01") == [("SN-LG", 1), ("SN-PG", 2), ("SN-PD", 3), ("SN-LD", 4)]
    assert mes_metrology("15028383-15028383-01") == [
        ("SN-LG", 1, True), ("SN-PG", 2, True), ("SN-PD", 3, True), ("SN-LD", 4, True)
    ]

    log = ManualPalletRegistration.objects.get(id=res.data["registration_id"])
    assert log.operator == "op" and log.closed_pallets[0]["id"] == old.id


@pytest.mark.django_db
def test_aoi_watermark_untouched_and_aoi_closes_manual_later(client):
    aoi_pallet("P-1", 900, {1: "A"})
    aoi_history("B")
    _, res = check_and_register(client, "P-1", {"1": "B"})
    assert res.status_code == 201
    assert mes_aoi_watermark(AOI_HOST) == 900

    # paleta przechodzi później normalnie przez AOI -> wpis ręczny zostaje zamknięty
    mes_aoi_close_previous("P-1", 901)
    assert PalletFullInfo.objects.get(id=res.data["pallet_id"]).full_used is True


@pytest.mark.django_db
def test_negative_ids_keep_decreasing(client):
    aoi_history("X1", "X2", "X3")
    _, r1 = check_and_register(client, "P-A", {"1": "X1"})
    _, r2 = check_and_register(client, "P-B", {"1": "X2"})
    _, r3 = check_and_register(client, "P-A", {"1": "X3"})
    assert [r1.data["db_board_id"], r2.data["db_board_id"], r3.data["db_board_id"]] == [-1, -2, -3]
    assert r3.data["closed_pallet_ids"] == [r1.data["pallet_id"]]


@pytest.mark.django_db
def test_stale_check_is_rejected(client):
    aoi_history("S1")
    chk = client.post(CHECK, {"pallet_number": "P-1", "slots": {"1": "S1"}}, format="json")
    aoi_pallet("P-1", 10, {1: "S1"})  # AOI zdążyło coś zapisać między sprawdzeniem a zapisem
    res = client.post(REGISTER, {
        "pallet_number": "P-1", "slots": {"1": "S1"},
        "expected_close_ids": [p["id"] for p in chk.data["active_pallets"]],
        "acknowledged_warnings": [w["key"] for w in chk.data["warnings"]],
    }, format="json")
    assert res.status_code == 409
    assert PalletFullInfo.objects.filter(product=MANUAL_PRODUCT).count() == 0


@pytest.mark.django_db
def test_unacknowledged_warning_is_rejected(client):
    aoi_history("S1")
    chk = client.post(CHECK, {"pallet_number": "NEVER-SEEN", "slots": {"1": "S1"}}, format="json")
    assert "pallet_never_in_aoi" in [w["key"] for w in chk.data["warnings"]]
    res = client.post(REGISTER, {
        "pallet_number": "NEVER-SEEN", "slots": {"1": "S1"},
        "expected_close_ids": [], "acknowledged_warnings": [],
    }, format="json")
    assert res.status_code == 409
    _, ok = check_and_register(client, "NEVER-SEEN", {"1": "S1"})
    assert ok.status_code == 201


@pytest.mark.django_db
@pytest.mark.parametrize("history, code", [
    (None, "sn_never_in_aoi"),
    (False, "sn_aoi_fail"),
])
def test_sn_without_aoi_pass_blocks_registration(client, history, code):
    aoi_history("GOOD")
    if history is not None:
        aoi_history("BAD", aoi=history)
    slots = {"1": "GOOD", "2": "BAD"}
    chk = client.post(CHECK, {"pallet_number": "P-1", "slots": slots}, format="json")
    assert chk.data["can_register"] is False
    assert [(b["place_num"], b["sn"], b["code"]) for b in chk.data["blockers"]] == [(2, "BAD", code)]

    # nawet z "potwierdzonymi" ostrzeżeniami nie da się zapisać - brak force AOI
    res = client.post(REGISTER, {
        "pallet_number": "P-1", "slots": slots, "expected_close_ids": [],
        "acknowledged_warnings": [w["key"] for w in chk.data["warnings"]] + [code, f"{code}:BAD"],
    }, format="json")
    assert res.status_code == 400 and res.data["code"] == "blocked"
    assert PalletFullInfo.objects.filter(product=MANUAL_PRODUCT).count() == 0


@pytest.mark.django_db
def test_aoi_rerun_pass_after_fail_is_allowed(client):
    aoi_history("RE", aoi=False)
    aoi_pallet("HIST-RE-2", 2, {1: "RE"}, aoi=True, used=True)  # po naprawie ponownie AOI PASS
    _, res = check_and_register(client, "P-1", {"1": "RE"})
    assert res.status_code == 201


@pytest.mark.django_db
def test_manual_entry_does_not_count_as_aoi(client):
    aoi_history("M1")
    _, first = check_and_register(client, "P-1", {"1": "M1"})
    assert first.status_code == 201
    # SN istnieje tylko na palecie MANUAL -> nadal liczy się ostatni wynik z AOI
    SnToBoard.objects.filter(pallet__product=AOI_HOST, sn="M1").update(aoi_result=False)
    chk = client.post(CHECK, {"pallet_number": "P-2", "slots": {"1": "M1"}}, format="json")
    assert chk.data["can_register"] is False


@pytest.mark.django_db
def test_pallet_number_keeps_aoi_spelling(client):
    aoi_pallet("abc-01", 5, {1: "S"}, used=True)
    aoi_history("S2")
    _, res = check_and_register(client, "ABC-01", {"1": "S2"})
    assert res.data["pallet_number"] == "abc-01"


@pytest.mark.django_db
@pytest.mark.parametrize("slots, msg", [
    ({}, "przynajmniej jeden"),
    ({"1": "S", "2": "S"}, "dwa razy"),
    ({"5": "S"}, "poza zakresem"),
    ({"1": "P-1"}, "numer palety"),
    ({"1": "A B"}, "Niepoprawny SN"),
])
def test_invalid_slots(client, slots, msg):
    res = client.post(REGISTER, {"pallet_number": "P-1", "slots": slots, "expected_close_ids": []}, format="json")
    assert res.status_code == 400 and msg in res.data["error"]
    assert PalletFullInfo.objects.count() == 0


@pytest.mark.django_db
def test_warns_about_sn_on_other_active_pallet(client):
    aoi_pallet("OTHER", 7, {2: "S1"})
    chk = client.post(CHECK, {"pallet_number": "P-1", "slots": {"1": "S1"}}, format="json")
    codes = {w["code"] for w in chk.data["warnings"]}
    assert {"sn_on_other_active_pallet", "pallet_never_in_aoi"} <= codes


@pytest.mark.django_db
@pytest.mark.parametrize("meta, expected_ip", [
    ({"HTTP_X_FORWARDED_FOR": "10.140.1.2:54321"}, "10.140.1.2"),          # IIS/ARR dokleja port
    ({"HTTP_X_FORWARDED_FOR": "10.140.1.2, 10.0.0.1"}, "10.140.1.2"),
    ({"HTTP_X_FORWARDED_FOR": "[2001:db8::1]:443"}, "2001:db8::1"),
    ({"HTTP_X_FORWARDED_FOR": "unknown", "REMOTE_ADDR": "10.9.9.9"}, "10.9.9.9"),
    ({"HTTP_X_FORWARDED_FOR": "garbage", "REMOTE_ADDR": "also-garbage"}, None),
])
def test_register_behind_proxy(client, meta, expected_ip):
    aoi_history("IP1")
    chk = client.post(CHECK, {"pallet_number": "P-IP", "slots": {"1": "IP1"}}, format="json")
    res = client.post(REGISTER, {
        "pallet_number": "P-IP", "slots": {"1": "IP1"},
        "expected_close_ids": [p["id"] for p in chk.data["active_pallets"]],
        "acknowledged_warnings": [w["key"] for w in chk.data["warnings"]],
    }, format="json", **meta)
    assert res.status_code == 201, res.data
    assert ManualPalletRegistration.objects.get(id=res.data["registration_id"]).client_ip == expected_ip

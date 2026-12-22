from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission, User
from django.utils import timezone

from checkprocess.models import (
    AppToKill, DataBasesSpiAsmMapNew, DataBasesSpiMapNew, KillEvent, LastProductOnPlace, PasteApproval, PasteIncident, Place, PlaceGroupToAppKill,
    ProductObject,
)
from checkprocess.services.movement_service import MovementHandler
from checkprocess.services.paste_check import close_empty_place_incident, close_incident_on_retooling, normalize_pcb_code
from global_app.models import MailEvent, MailingGroup, MailingSubscription, UserToMail
from global_app.utils import get_event_recipients


@pytest.mark.parametrize("raw, expected", [
    ("15010714-00_str1", "15010714"),
    ("15028383_str2", "15028383"),
    ("15023707", "15023707"),
    ("15031113_00", "15031113"),  # CDF 2, SMT 9
    ("15031113_00_str1", "15031113"),
    ("15031113_01_02", None),
    ("15024777_STR1", "15024777"),
    (" 15027171 ", "15027171"),
    ("15025050_ str1", "15025050"),  # tak zapisuje SPI na E3
    ("15025050 _str1 ", "15025050"),
    ("PCBDefaultName", None),
    ("", None),
    (None, None),
])
def test_normalize_pcb_code(raw, expected):
    assert normalize_pcb_code(raw) == expected


@pytest.fixture
def machine(product_process_factory, place_process_factory):
    group = PlaceGroupToAppKill.objects.create(name="SMT 99", last_check=timezone.now(), paste_check_mode="enforce")
    process = product_process_factory(normal=True, killing_app=True)
    place = place_process_factory(process=process, name="SMT 99")
    place.group = group
    place.save()
    AppToKill.objects.create(line_name=place, killing_flag=False)
    return group, process, place


def make_incident(group, **kw):
    data = dict(
        group=group, spi_database="SPI_X", spi_pcb_name="15000002_str1", spi_code="15000002",
        retooled_pcb_name="15000001_str1", retooled_code="15000001", incident_type="no_retooling",
        mode_at_detection=group.paste_check_mode, deadline=timezone.now() + timedelta(minutes=5),
    )
    data.update(kw)
    return PasteIncident.objects.create(**data)


# ---------------------------------------------------------------- /kill-app/

@pytest.mark.django_db
def test_kill_app_without_incident_keeps_old_shape(api_client, machine):
    group, _, _ = machine
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.status_code == 200
    assert r.data["kill"] is False
    assert r.data["incident"] is None


@pytest.mark.django_db
def test_kill_app_warning_shows_incident_without_kill(api_client, machine):
    group, _, _ = machine
    make_incident(group)
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is False
    assert r.data["incident"]["level"] == "warning"
    assert 0 < r.data["incident"]["seconds_left"] <= 300


@pytest.mark.django_db
def test_kill_app_danger_kills_in_enforce(api_client, machine):
    group, _, _ = machine
    make_incident(group, level="danger", deadline=timezone.now() - timedelta(minutes=1))
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is True
    assert r.data["incident"]["level"] == "danger"


@pytest.mark.django_db
def test_kill_app_observe_mode_never_kills_nor_shows(api_client, machine):
    group, _, _ = machine
    group.paste_check_mode = "observe"
    group.save()
    make_incident(group, level="danger")
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is False
    assert r.data["incident"] is None


# ---------------------------------------------------------------- przezbrojenie

@pytest.mark.django_db
def test_close_incident_only_when_code_matches(machine):
    group, _, _ = machine
    inc = make_incident(group)
    assert close_incident_on_retooling(group, "15000009_str1", "op") is None
    inc.refresh_from_db()
    assert inc.status == "open"

    assert close_incident_on_retooling(group, "15000002-00_str2", "op") is not None
    inc.refresh_from_db()
    assert inc.status == "resolved"
    assert inc.resolved_by == "op"


@pytest.mark.django_db
def test_retooling_saves_code_and_closes_incident(api_client, machine, sub_product_factory):
    group, process, place = machine
    sub = sub_product_factory(product=process.product, name="Alpha")
    ProductObject.objects.create(product=process.product, sub_product=sub, full_sn="PASTE-1",
                                 current_process=process, current_place=place)
    LastProductOnPlace.objects.create(product_process=process, place=place, p_type=sub, name_of_productig_product="15000001_str1")
    # wpis sita bez pasty nie może psuć przezbrojenia
    LastProductOnPlace.objects.create(product_process=process, place=place)
    inc = make_incident(group)

    with patch("checkprocess.views.get_printer_info_from_card", return_value=(["Alpha"], "15000002_str1")):
        r = api_client.post(f"/api/process/retooling/{process.id}/", {
            "place_name": place.name, "who": "53241", "movement_type": "retooling", "production_card": "123",
        }, format="json")

    assert r.status_code == 200, r.data
    last = LastProductOnPlace.objects.filter(place=place).order_by("-date").first()
    assert last.name_of_productig_product == "15000002_str1"
    inc.refresh_from_db()
    assert inc.status == "resolved"
    assert AppToKill.objects.get(line_name=place).killing_flag is False


# ---------------------------------------------------------------- zgody

@pytest.fixture
def user(db):
    return User.objects.create_user("bryg", password="x")


@pytest.mark.django_db
def test_approve_requires_login(api_client, machine):
    group, _, _ = machine
    inc = make_incident(group)
    r = api_client.post(f"/api/process/paste/incidents/{inc.id}/approve/", {"comment": "ok"}, format="json")
    assert r.status_code == 403


@pytest.mark.django_db
def test_temporary_approval_closes_incident(api_client, machine, user):
    group, _, _ = machine
    inc = make_incident(group)
    api_client.force_authenticate(user)
    with patch("checkprocess.paste_views.send_event_mail_threaded") as mail:
        r = api_client.post(f"/api/process/paste/incidents/{inc.id}/approve/",
                            {"minutes": 30, "comment": "zamiennik pasty"}, format="json")
    assert r.status_code == 201, r.data
    inc.refresh_from_db()
    assert inc.status == "approved"
    approval = PasteApproval.objects.get()
    assert approval.group == group and approval.spi_code == "15000002" and approval.is_active
    assert not approval.permanent
    mail.assert_called_once()


@pytest.mark.django_db
def test_permanent_approval_needs_permission(api_client, machine, user):
    group, _, _ = machine
    inc = make_incident(group)
    api_client.force_authenticate(user)
    r = api_client.post(f"/api/process/paste/incidents/{inc.id}/approve/",
                        {"permanent": True, "comment": "x"}, format="json")
    assert r.status_code == 403

    user.user_permissions.add(Permission.objects.get(codename="can_approve_paste_permanent"))
    user = User.objects.get(pk=user.pk)  # reset cache uprawnień
    api_client.force_authenticate(user)
    with patch("checkprocess.paste_views.send_event_mail_threaded"):
        r = api_client.post(f"/api/process/paste/incidents/{inc.id}/approve/",
                            {"permanent": True, "comment": "x"}, format="json")
    assert r.status_code == 201
    assert PasteApproval.objects.get().permanent is True


@pytest.mark.django_db
def test_approvals_active_filter_and_revoke(api_client, machine, user):
    group, _, _ = machine
    active = PasteApproval.objects.create(group=group, spi_code="1", valid_until=timezone.now() + timedelta(hours=1), approved_by="a")
    PasteApproval.objects.create(group=group, spi_code="2", valid_until=timezone.now() - timedelta(hours=1), approved_by="a")
    r = api_client.get("/api/process/paste/approvals/", {"active": "true"})
    assert [a["id"] for a in r.data["results"]] == [active.id]

    api_client.force_authenticate(user)
    r = api_client.post(f"/api/process/paste/approvals/{active.id}/revoke/")
    assert r.status_code == 200
    active.refresh_from_db()
    assert active.revoked_by == "bryg" and not active.is_active


# ---------------------------------------------------------------- maile i tryb

@pytest.mark.django_db
def test_event_recipients_respect_machine_scope(machine):
    group, _, _ = machine
    other = PlaceGroupToAppKill.objects.create(name="E1", last_check=timezone.now())
    g_all = MailingGroup.objects.create(name="Kierownicy")
    g_e1 = MailingGroup.objects.create(name="Brygadzisci E1")
    UserToMail.objects.create(mail_group=g_all, email="kier@x.pl")
    UserToMail.objects.create(mail_group=g_e1, email="bryg@x.pl")
    MailingSubscription.objects.create(mail_group=g_all, event=MailEvent.PASTE_DANGER)
    MailingSubscription.objects.create(mail_group=g_e1, event=MailEvent.PASTE_DANGER).groups.add(other)

    assert get_event_recipients(MailEvent.PASTE_DANGER, group.id) == ["kier@x.pl"]
    assert get_event_recipients(MailEvent.PASTE_DANGER, other.id) == ["bryg@x.pl", "kier@x.pl"]
    assert get_event_recipients(MailEvent.PASTE_WARNING, other.id) == []


@pytest.mark.django_db
def test_paste_check_mode_endpoint(api_client, machine):
    group, _, _ = machine
    r = api_client.patch("/api/process/config/paste-check-mode/", {"group": group.name, "mode": "observe"}, format="json")
    assert r.status_code == 200
    group.refresh_from_db()
    assert group.paste_check_mode == "observe"
    r = api_client.patch("/api/process/config/paste-check-mode/", {"group": group.name, "mode": "zle"}, format="json")
    assert r.status_code == 400
    r = api_client.patch("/api/process/config/paste-check-mode/", {"group": "nie ma", "mode": "off"}, format="json")
    assert r.status_code == 404


# ---------------------------------------------------------------- logi zabijania

@pytest.fixture
def killlog_records(caplog):
    import logging
    logger = logging.getLogger("killlog")
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="killlog")
    yield caplog
    logger.removeHandler(caplog.handler)


@pytest.fixture(autouse=True)
def _clear_cache():
    from django.core.cache import cache
    cache.clear()


@pytest.mark.django_db
def test_kill_app_logs_kill_with_reasons_once_then_unblock(api_client, machine, killlog_records):
    group, _, place = machine
    flag = AppToKill.objects.get(line_name=place)
    flag.killing_flag = True
    flag.save()
    make_incident(group, level="danger", deadline=timezone.now())

    for _ in range(3):
        api_client.get("/api/process/kill-app/", {"group": group.name})
    kills = [r.getMessage() for r in killlog_records.records if r.getMessage().startswith("ZABIJAM grupę SMT 99")]
    assert len(kills) == 1  # powtórzenia co 60 s, nie co odpytanie
    assert "flaga kill (AppToKill) na miejscu: SMT 99" in kills[0]
    assert "ZAGROŻENIE pasty" in kills[0]

    flag.killing_flag = False
    flag.save()
    PasteIncident.objects.update(status="resolved")
    api_client.get("/api/process/kill-app/", {"group": group.name})
    assert any(r.getMessage().startswith("ODBLOKOWUJĘ grupę SMT 99") for r in killlog_records.records)


@pytest.mark.django_db
def test_retooling_logs_kill_and_rejection(api_client, machine, sub_product_factory, killlog_records):
    _, process, place = machine
    sub = sub_product_factory(product=process.product, name="Alpha")
    ProductObject.objects.create(product=process.product, sub_product=sub, full_sn="PASTE-2",
                                 current_process=process, current_place=place)
    api_client.raise_request_exception = False
    with patch("checkprocess.views.get_printer_info_from_card", return_value=(["Alpha"], "15000002_str1")):
        r = api_client.post(f"/api/process/retooling/{process.id}/", {
            "place_name": place.name, "who": "53241", "movement_type": "retooling", "production_card": "123",
        }, format="json")
    # brak historii pasty - ValidationErrorWithCode nie jest wyjątkiem DRF, więc (jak dotąd) kończy się 500
    assert r.status_code == 500
    msgs = [rec.getMessage() for rec in killlog_records.records]
    assert any(m.startswith("ZABIJAM grupę SMT 99 (miejsce 'SMT 99') bo: rozpoczęto przezbrojenie") and "kto: 53241" in m for m in msgs)
    assert any(m.startswith("PRZEZBROJENIE ODRZUCONE na miejscu 'SMT 99'") and "Brak historii pasty" in m for m in msgs)


# ---------------------------------------------------------------- historia blokad w bazie

@pytest.mark.django_db
def test_kill_events_saved_without_repeats_and_current_state(api_client, machine):
    from checkprocess.models import KillEvent
    group, _, place = machine
    flag = AppToKill.objects.get(line_name=place)
    flag.killing_flag = True
    flag.save()

    for _ in range(5):  # komputer odpytuje co kilka sekund
        api_client.get("/api/process/kill-app/", {"group": group.name})
    kill_app = KillEvent.objects.filter(source="kill_app")
    assert kill_app.count() == 1 and kill_app.first().action == "kill"
    assert "flaga kill (AppToKill) na miejscu: SMT 99" in kill_app.first().reason

    r = api_client.get("/api/process/kill-events/current/")
    assert [e["group_name"] for e in r.data] == ["SMT 99"]

    make_incident(group, level="danger", deadline=timezone.now())  # zmiana powodów -> nowy wpis
    api_client.get("/api/process/kill-app/", {"group": group.name})
    assert KillEvent.objects.filter(source="kill_app", action="kill").count() == 2

    flag.killing_flag = False
    flag.save()
    PasteIncident.objects.update(status="resolved")
    api_client.get("/api/process/kill-app/", {"group": group.name})
    assert KillEvent.objects.filter(source="kill_app").first().action == "unblock"
    assert api_client.get("/api/process/kill-events/current/").data == []


@pytest.mark.django_db
def test_kill_events_from_retooling_and_filters(api_client, machine, sub_product_factory):
    from checkprocess.models import KillEvent
    _, process, place = machine
    sub = sub_product_factory(product=process.product, name="Alpha")
    ProductObject.objects.create(product=process.product, sub_product=sub, full_sn="PASTE-3",
                                 current_process=process, current_place=place)
    api_client.raise_request_exception = False
    with patch("checkprocess.views.get_printer_info_from_card", return_value=(["Alpha"], "15000002_str1")):
        api_client.post(f"/api/process/retooling/{process.id}/", {
            "place_name": place.name, "who": "53241", "movement_type": "retooling", "production_card": "123",
        }, format="json")

    actions = list(KillEvent.objects.order_by("id").values_list("action", "source", "who", "group_name"))
    assert actions == [
        ("kill", "retooling", "53241", "SMT 99"),
        ("retooling_rejected", "retooling", "53241", "SMT 99"),
    ]

    r = api_client.get("/api/process/kill-events/", {"action": "retooling_rejected"})
    assert r.data["count"] == 1 and "Brak historii pasty" in r.data["results"][0]["reason"]
    r = api_client.get("/api/process/kill-events/", {"search": "53241", "page_size": 1})
    assert r.data["count"] == 2 and len(r.data["results"]) == 1 and r.data["next"]


# ---------------------------------------------------------------- bezpieczeństwo wdrożenia

@pytest.mark.django_db
def test_kill_app_still_kills_when_history_and_paste_fail(api_client, machine):
    """Awaria historii / kontroli pasty nie może zmienić odpowiedzi /kill-app/ dla starych .exe."""
    group, _, place = machine
    flag = AppToKill.objects.get(line_name=place)
    flag.killing_flag = True
    flag.save()
    with patch("checkprocess.services.kill_log.KillEvent.objects.filter", side_effect=RuntimeError("brak tabeli")), \
         patch("checkprocess.views.incident_payload_for_app", side_effect=RuntimeError("pasta padła")):
        r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.status_code == 200
    assert r.data["kill"] is True and r.data["incident"] is None


@pytest.mark.django_db
def test_movement_flag_saved_even_if_history_insert_fails(machine):
    from django.db import transaction
    from checkprocess.services.kill_log import set_kill_flag
    _, _, place = machine
    flag = AppToKill.objects.get(line_name=place)
    with patch("checkprocess.services.kill_log.KillEvent.objects.create", side_effect=RuntimeError("insert padł")):
        with transaction.atomic():  # jak w widokach z transakcją
            set_kill_flag(flag, True, reason="test")
            AppToKill.objects.count()  # transakcja nadal używalna
    assert AppToKill.objects.get(line_name=place).killing_flag is True


# ---------------------------------------------------------------- monitor aplikacji desktopowej

@pytest.mark.django_db
@pytest.mark.parametrize("checking, with_places", [(True, True), (False, True), (True, False)])
def test_kill_app_always_updates_last_check(api_client, machine, checking, with_places):
    """Meldunek musi się zapisać zawsze, inaczej monitor offline dawałby fałszywe alarmy."""
    group, process, _ = machine
    old = timezone.now() - timedelta(hours=1)
    PlaceGroupToAppKill.objects.filter(pk=group.pk).update(last_check=old, checking=checking)
    if not with_places:
        process.killing_app = False
        process.save()
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.status_code == 200
    group.refresh_from_db()
    assert group.last_check > old


@pytest.mark.django_db
def test_app_online_monitor_config_and_alerts_api(api_client, machine):
    from checkprocess.models import AppOfflineAlert, KillEvent
    group, _, _ = machine
    r = api_client.patch("/api/process/config/app-online-monitor/", {"group": group.name, "enabled": True}, format="json")
    assert r.status_code == 200 and r.data["monitor_app_online"] is True
    assert KillEvent.objects.filter(action="config", source="app_monitor").count() == 1
    assert api_client.patch("/api/process/config/app-online-monitor/", {"group": "nie ma", "enabled": True},
                            format="json").status_code == 404

    AppOfflineAlert.objects.create(group=group, last_seen_at=timezone.now() - timedelta(minutes=20), spi_cycles_while_offline=4)
    AppOfflineAlert.objects.create(group=group, status="online", back_online_at=timezone.now())
    r = api_client.get("/api/process/app-offline/", {"status": "open"})
    assert r.data["count"] == 1
    assert r.data["results"][0]["group_name"] == "SMT 99" and r.data["results"][0]["spi_cycles_while_offline"] == 4


# ---------------------------------------------------------------- puste miejsce (places_to_kill)

@pytest.fixture
def empty_place(machine, place_process_factory, product_process_factory):
    """Maszyna z dwoma wymaganymi miejscami (pasta, sito), oba puste, otwarty incydent."""
    group, process, paste_place = machine
    stencil_place = place_process_factory(process=product_process_factory(normal=True, killing_app=True), name="SMT 99 sito")
    stencil_place.group = group
    stencil_place.save()
    spi = DataBasesSpiMapNew.objects.create(data_base_name="SPI_X", ip="x", line_name=group)
    spi.places_to_kill.set([paste_place, stencil_place])
    incident = make_incident(group, incident_type="empty_place", retooled_pcb_name="BRAK: Pasta, Sito", retooled_code=None)
    return group, paste_place, stencil_place, incident


def put_on(place, sn, **kw):
    return ProductObject.objects.create(
        product=place.process.product, full_sn=sn, current_place=place, current_process=place.process, **kw)


@pytest.mark.django_db
def test_empty_place_closes_only_when_every_place_is_filled(empty_place):
    group, paste_place, stencil_place, incident = empty_place
    put_on(paste_place, "P1")
    assert close_empty_place_incident(group, "op") is None
    put_on(stencil_place, "S-END", end=True)  # zakończony obiekt się nie liczy
    assert close_empty_place_incident(group, "op") is None
    put_on(stencil_place, "S1")
    assert close_empty_place_incident(group, "op").id == incident.id
    incident.refresh_from_db()
    assert (incident.status, incident.resolved_by) == ("resolved", "op")


@pytest.mark.django_db
def test_receive_closes_empty_place_incident(empty_place):
    group, paste_place, stencil_place, incident = empty_place
    put_on(stencil_place, "S1")
    paste = put_on(paste_place, "P1")
    ProductObject.objects.filter(pk=paste.pk).update(current_place=None)
    paste.refresh_from_db()
    MovementHandler.get_handler("receive", paste, paste_place, paste_place.process, "op").execute()
    incident.refresh_from_db()
    assert incident.status == "resolved"


@pytest.mark.django_db
def test_retooling_does_not_close_empty_place(empty_place):
    group, _, _, incident = empty_place
    assert close_incident_on_retooling(group, "15000002_str1", "op") is None
    incident.refresh_from_db()
    assert incident.status == "open"


@pytest.mark.django_db
def test_close_empty_place_error_does_not_break_scan(empty_place):
    with patch("checkprocess.services.paste_check.has_empty_required_place", side_effect=RuntimeError("db")):
        assert close_empty_place_incident(empty_place[0], "op") is None
    assert PasteIncident.objects.filter(status="open").count() == 1  # transakcja nadal używalna


@pytest.mark.django_db
def test_kill_app_prefers_danger_of_two_open_incidents(api_client, empty_place):
    group, _, _, incident = empty_place
    make_incident(group, deadline=timezone.now() + timedelta(minutes=1))  # niezgodny kod obok pustego miejsca
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is False and r.data["incident"]["type"] == "no_retooling"
    PasteIncident.objects.filter(pk=incident.pk).update(level="danger")
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is True and r.data["incident"]["type"] == "empty_place"
    assert "BRAK: Pasta, Sito" in r.data["incident"]["message"]


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["off", "observe", "enforce"])
def test_empty_place_kills_in_every_mode(api_client, empty_place, mode):
    group, _, _, incident = empty_place
    PlaceGroupToAppKill.objects.filter(pk=group.pk).update(paste_check_mode=mode)
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is False and r.data["incident"]["level"] == "warning"
    PasteIncident.objects.filter(pk=incident.pk).update(level="danger")
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is True
    assert "pustym miejscu" in KillEvent.objects.get(action="kill").reason
    PlaceGroupToAppKill.objects.filter(pk=group.pk).update(checking=False)  # monitoring wyłączony = nigdy nie zabijamy
    assert api_client.get("/api/process/kill-app/", {"group": group.name}).data["kill"] is False


@pytest.mark.django_db
def test_wrong_code_in_observe_still_never_kills(api_client, empty_place):
    group, _, _, incident = empty_place
    incident.delete()
    make_incident(group, level="danger")
    PlaceGroupToAppKill.objects.filter(pk=group.pk).update(paste_check_mode="observe")
    r = api_client.get("/api/process/kill-app/", {"group": group.name})
    assert r.data["kill"] is False and r.data["incident"] is None


@pytest.mark.django_db
def test_empty_place_uses_asm_map_too(empty_place):
    group, paste_place, stencil_place, incident = empty_place
    DataBasesSpiMapNew.objects.all().delete()
    asm = DataBasesSpiAsmMapNew.objects.create(data_base_name="ASM", ip="x", line_name=group)
    asm.places_to_kill.set([paste_place])
    assert close_empty_place_incident(group, "op") is None
    put_on(paste_place, "P1")
    assert close_empty_place_incident(group, "op").id == incident.id


@pytest.mark.django_db
def test_empty_place_approval_key_is_separate_from_code(empty_place):
    assert empty_place[3].code_key == "puste:15000002:BRAK: Pasta, Sito"

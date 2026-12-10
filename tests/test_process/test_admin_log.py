from datetime import date
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission, User

from checkprocess.models import ProductObjectAdminLog, ProductObjectProcessLog


@pytest.fixture
def admin_client(api_client):
    user = User.objects.create_user(username="kierownik", password="x")
    user.user_permissions.add(
        Permission.objects.get(codename="can_update_object_admin_page"),
        Permission.objects.get(codename="can_see_admin_page"),
    )
    api_client.force_authenticate(user=user)
    return api_client


@pytest.fixture
def obj(product_object_factory, product_process_factory, place_process_factory):
    process = product_process_factory(normal=True)
    place_a = place_process_factory(process=process, name="Magazyn A")
    o = product_object_factory(
        product=process.product, full_sn="PASTA-001", current_process=process, current_place=place_a,
        expire_date=date(2026, 12, 1), sito_cycles_count=1200, sub_product=None,
    )
    return o


@pytest.mark.django_db
def test_patch_logs_only_changed_fields(admin_client, obj, place_process_factory):
    place_b = place_process_factory(process=obj.current_process, name="SMT 5 pasta")
    r = admin_client.patch(f"/api/process/admin-objects/{obj.id}/", {
        "expire_date": "2027-01-15",
        "current_place_id": place_b.id,
        "sito_cycles_count": 1200,  # bez zmiany - nie trafia do logu
    }, format="json")
    assert r.status_code == 200, r.data

    log = ProductObjectAdminLog.objects.get()
    assert log.action == "update"
    assert log.who == "kierownik"
    assert log.product_object_id == obj.id
    assert log.place_id == place_b.id
    assert [c["field"] for c in log.changes] == ["current_place", "expire_date"]
    assert "Miejsce: Magazyn A → SMT 5 pasta" in log.summary
    assert "Data ważności: 2026-12-01 → 2027-01-15" in log.summary


@pytest.mark.django_db
def test_patch_without_changes_creates_no_log(admin_client, obj):
    r = admin_client.patch(f"/api/process/admin-objects/{obj.id}/", {"sito_cycles_count": 1200}, format="json")
    assert r.status_code == 200
    assert not ProductObjectAdminLog.objects.exists()


@pytest.mark.django_db
def test_patch_succeeds_even_if_log_fails(admin_client, obj):
    with patch("checkprocess.services.admin_log.ProductObjectAdminLog.objects.create", side_effect=RuntimeError("db")):
        r = admin_client.patch(f"/api/process/admin-objects/{obj.id}/", {"sito_cycles_count": 0}, format="json")
    assert r.status_code == 200
    obj.refresh_from_db()
    assert obj.sito_cycles_count == 0


@pytest.mark.django_db
def test_delete_keeps_log(admin_client, obj):
    place_id = obj.current_place_id
    r = admin_client.delete(f"/api/process/admin-objects/{obj.id}/")
    assert r.status_code == 204
    log = ProductObjectAdminLog.objects.get()
    assert log.action == "delete"
    assert log.product_object is None  # obiekt usunięty, log zostaje
    assert log.product_sn == "PASTA-001"
    assert log.place_id == place_id


@pytest.mark.django_db
def test_admin_logs_show_admin_entries_with_process_logs(admin_client, obj):
    ProductObjectProcessLog.objects.create(
        product_object=obj, process=obj.current_process, place=obj.current_place, who_entry="op", movement_type="move",
    )
    admin_client.patch(f"/api/process/admin-objects/{obj.id}/", {"sito_cycles_count": 0}, format="json")

    for url in (
        f"/api/process/product/{obj.id}/admin-logs/",
        f"/api/process/place/{obj.current_place_id}/admin-logs/",
        f"/api/process/process/{obj.current_process_id}/admin-logs/",
    ):
        r = admin_client.get(url)
        assert r.status_code == 200, url
        rows = r.data["results"]
        assert r.data["count"] == 2
        admin_row = next(x for x in rows if x["log_type"] == "ADMIN")
        assert admin_row["movement"] == "edycja (administrator)"
        assert admin_row["info"] == "Cykle sita: 1200 → 0"
        assert admin_row["info_code"] == "admin_update"
        assert admin_row["who_value"] == "kierownik"
        assert admin_row["product_object_name"] == "PASTA-001"
        assert rows[0]["log_type"] == "ADMIN"  # najnowszy pierwszy


@pytest.mark.django_db
def test_admin_logs_show_deleted_object_on_place(admin_client, obj):
    place_id = obj.current_place_id
    admin_client.delete(f"/api/process/admin-objects/{obj.id}/")
    r = admin_client.get(f"/api/process/place/{place_id}/admin-logs/")
    row = r.data["results"][0]
    assert row["log_type"] == "ADMIN"
    assert row["movement"] == "usunięcie (administrator)"
    assert row["product_object_name"] == "PASTA-001"
    assert row["object_id"] is None

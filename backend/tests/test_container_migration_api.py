"""箱号迁移接口测试：旧档导入、回执、舱单核对、交付与回滚的 HTTP 契约。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import container_migration as migration
from app.store import MIGRATION_TABLES, store

YARD = "洋山港区"
LEG = "V-2024-118-SHA"


@pytest.fixture()
def client():
    snapshot = {
        name: [dict(row) for row in store.rows(name)]
        for name in ("container", "manifest", "container_entity", "seal_receipt",
                     "delivery", "legacy_import")
    }
    migration_state = dict(store.migration)
    yield TestClient(app)
    for name, rows in snapshot.items():
        table = store.rows(name)
        table.clear()
        table.extend(rows)
    store.migration.clear()
    store.migration.update(migration_state)


def _valid_deliveries() -> list[dict]:
    return [row for row in store.rows("delivery") if row.get("status") == migration.DELIVERY_VALID]


def test_health_reports_20_business_modules(client):
    payload = client.get("/api/health").json()
    assert payload["ok"] is True
    assert payload["modules"] == 20


def test_overview_excludes_migration_tables(client):
    overview = client.get("/api/overview").json()
    assert len(overview["modules"]) == 20
    assert all(module["name"] not in MIGRATION_TABLES for module in overview["modules"])


def test_legacy_identity_by_original_number(client):
    payload = client.get("/api/container-migration/legacy-identity", params={"箱号": "H17"}).json()
    assert payload["箱号"] == "H17"
    assert payload["封条编号"] == "S21"
    assert payload["原航次编号"]
    assert payload["卸货港"] == "上海港"


def test_receipt_flow_and_manifest_delivery(client):
    receipt = client.post("/api/container-migration/receipts", json={
        "values": {"箱号": "H17", "封条编号": "S21"},
    }).json()
    assert receipt["ok"] is True
    assert receipt["entry"]["status"] == migration.RECEIPT_SUPPLEMENT

    receipt_id = receipt["entry"]["id"]
    supplemented = client.post(
        f"/api/container-migration/receipts/{receipt_id}/supplement",
        json={"values": {"港区": YARD, "航段": LEG}},
    ).json()
    assert supplemented["ok"] is True

    verified = client.post("/api/container-migration/manifests/4/verify").json()
    assert verified["ok"] is True
    assert verified["entry"]["箱实体"]

    old_delivery = client.post("/api/container-migration/manifests/4/deliver", json={"values": {}}).json()
    new_delivery = client.post("/api/container-migration/manifests/5/deliver", json={"values": {}}).json()
    assert old_delivery["ok"] is True and new_delivery["ok"] is True
    assert len(_valid_deliveries()) == 1

    listings = client.get("/api/container-migration/deliveries").json()
    assert listings["total"] == 1


def test_legacy_import_twice_is_idempotent(client):
    archive = {
        "来源文件": "legacy_2019.json",
        "箱档": [{
            "箱号": "H17", "封条编号": "S21", "港区": YARD, "航段": LEG,
            "原航次编号": "V-2024-118", "卸货港": "上海港", "交付日期": "2024-11-20",
        }],
    }
    first = client.post("/api/container-migration/legacy-import", json={"values": archive}).json()
    second = client.post("/api/container-migration/legacy-import", json={"values": archive}).json()
    assert first["ok"] is True and second["ok"] is True
    assert first["entry"]["id"] == second["entry"]["id"]
    assert len(_valid_deliveries()) == 1


def test_mode_switch_and_rollback_scope(client):
    client.post("/api/container-migration/receipts", json={
        "values": {"箱号": "H17", "封条编号": "S21", "港区": YARD, "航段": LEG},
    })
    switched = client.post("/api/container-migration/mode", json={"values": {"mode": "legacy"}}).json()
    assert switched["ok"] is True

    new_verify = client.post("/api/container-migration/manifests/5/verify").json()
    old_verify = client.post("/api/container-migration/manifests/4/verify").json()
    assert new_verify["ok"] is False
    assert old_verify["ok"] is True

    unknown = client.post("/api/container-migration/mode", json={"values": {"mode": "bogus"}}).json()
    assert unknown["ok"] is False


def test_container_module_search_still_works(client):
    payload = client.get("/api/container", params={"箱号": "H17"}).json()
    assert payload["total"] >= 2
    assert all("H17" in item["箱号"] for item in payload["items"])

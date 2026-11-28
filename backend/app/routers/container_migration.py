"""箱号迁移专用接口：旧档导入、签封回执、箱实体、交付与迁移模式。

这些路径固定注册在通用资源路由之前，避免被 ``/api/{module}/{entry_id}`` 抢占。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.schemas import ActionResult, EntryPayload
from app.services import container_migration as migration
from app.services.manifest import ManifestService
from app.store import store

router = APIRouter(prefix="/api/container-migration", tags=["箱号迁移"])


def _envelope(ok: bool, message: str, entry: Any = None) -> ActionResult:
    return ActionResult(ok=ok, message=message, entry=entry)


@router.get("/status")
def status() -> dict[str, Any]:
    return migration.migration_status()


@router.post("/mode", response_model=ActionResult)
def switch_mode(payload: EntryPayload) -> ActionResult:
    mode = str(payload.values.get("mode") or payload.values.get("迁移模式") or "")
    entry, message = migration.switch_mode(mode)
    return _envelope(entry is not None, message, entry)


@router.post("/legacy-import", response_model=ActionResult)
def legacy_import(payload: EntryPayload) -> ActionResult:
    entry, message = migration.load_legacy_archive(payload.values)
    return _envelope(entry is not None, message, entry)


@router.get("/entities")
def list_entities(container_no: str | None = Query(default=None, alias="箱号")) -> dict[str, Any]:
    rows = list(store.rows("container_entity"))
    if container_no:
        target = migration.normalize_code(container_no)
        rows = [row for row in rows if migration.normalize_code(row.get("箱号")) == target]
    return {"items": rows, "total": len(rows)}


@router.get("/receipts")
def list_receipts(
    container_no: str | None = Query(default=None, alias="箱号"),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    rows = list(store.rows("seal_receipt"))
    if container_no:
        target = migration.normalize_code(container_no)
        rows = [row for row in rows if migration.normalize_code(row.get("箱号")) == target]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return {"items": rows, "total": len(rows)}


@router.post("/receipts", response_model=ActionResult)
def register_receipt(payload: EntryPayload) -> ActionResult:
    entry, message = migration.register_seal_receipt(payload.values)
    return _envelope(entry is not None, message, entry)


@router.post("/receipts/{receipt_id}/supplement", response_model=ActionResult)
def supplement_receipt(receipt_id: int, payload: EntryPayload) -> ActionResult:
    entry, message = migration.supplement_receipt(receipt_id, payload.values)
    return _envelope(entry is not None, message, entry)


@router.post("/receipts/{receipt_id}/return", response_model=ActionResult)
def return_receipt(receipt_id: int) -> ActionResult:
    entry, message = migration.return_receipt_for_supplement(receipt_id)
    return _envelope(entry is not None, message, entry)


@router.get("/deliveries")
def list_deliveries(
    manifest_id: int | None = Query(default=None, alias="舱单编号"),
    container_no: str | None = Query(default=None, alias="箱号"),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    rows = migration.list_deliveries(
        manifest_id=manifest_id, container_no=container_no, status=status)
    return {"items": rows, "total": len(rows)}


@router.get("/legacy-identity")
def legacy_identity(
    container_no: str = Query(alias="箱号"),
    seal_no: str = Query(default="", alias="封条编号"),
) -> dict[str, Any]:
    """旧舱单按原编号还原原箱与封条。"""
    restored = migration.restore_legacy_identity(container_no, seal_no or None)
    if restored is None:
        raise HTTPException(status_code=404, detail=f"旧箱档中没有箱号 {container_no} 的记录")
    return restored


@router.post("/manifests/{manifest_id}/verify", response_model=ActionResult)
def verify_manifest(manifest_id: int) -> ActionResult:
    entry, message = ManifestService().verify_seals(manifest_id)
    return _envelope(entry is not None, message, entry)


@router.post("/manifests/{manifest_id}/deliver", response_model=ActionResult)
def deliver_manifest(manifest_id: int, payload: EntryPayload) -> ActionResult:
    entries, message = ManifestService().deliver(manifest_id, payload.values)
    return _envelope(entries is not None, message, entries)

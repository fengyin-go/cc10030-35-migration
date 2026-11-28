"""箱号登记迁移领域逻辑：旧文本箱号/封条与新箱实体双轨并存。

背景
----
旧版“箱号登记”里的箱号和封条编号都是自由文本，允许重复填写，也允许同一箱号
在不同航次、不同港区反复出现。新版要把箱号关联到港区内明确的箱实体，并为每次
签封留下回执。迁移期间必须同时兼容：

* 历史文本（``container`` 表里的旧行、旧舱单的货物清单）；
* 新箱实体（``container_entity`` 表）与签封记录（``seal_receipt`` 表）；
* 回滚后旧单仍可按原编号核对、办理交付。

所有会落交付的写操作共用 ``store.lock``，并用“箱号+封条+港区+航段”作为幂等键，
因此同一箱号 H17 的旧封条补报和新版舱单签发同时到达时，只会产生一份有效交付。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Iterable

from app.store import store

# ---------------------------------------------------------------- 常量

MODE_DUAL = "dual"          # 新旧双轨（默认）
MODE_NEW = "new"            # 新实体优先
MODE_LEGACY = "legacy"      # 回滚：只保留旧单可办范围
VALID_MODES = (MODE_DUAL, MODE_NEW, MODE_LEGACY)

VERSION_LEGACY = "旧版"
VERSION_NEW = "新版"

ENTITY_PENDING = "待关联"
ENTITY_LINKED = "已关联"
ENTITY_SEALED = "已签封"
ENTITY_DELIVERED = "已交付"
ENTITY_SUPPLEMENT = "待补证"

RECEIPT_PENDING = "待核验"
RECEIPT_VERIFIED = "已核验"
RECEIPT_SUPPLEMENT = "待补证"
RECEIPT_RETURNED = "已退回"

DELIVERY_VALID = "有效"
DELIVERY_VOID = "已作废"

CONTAINER_FIELDS = [
    "箱号", "箱型尺寸", "封条编号", "装载航次", "装卸港口", "货主名称", "温度要求",
    "原航次编号", "卸货港", "港区", "航段", "迁移状态", "备注说明",
]
ENTITY_FIELDS = [
    "箱号", "箱型尺寸", "封条编号", "港区", "航段", "原航次编号", "卸货港",
    "来源", "迁移状态", "备注说明",
]
RECEIPT_FIELDS = [
    "回执编号", "箱号", "封条编号", "港区", "航段", "来源", "箱实体编号",
    "原申请编号", "交付日期", "备注说明",
]
DELIVERY_FIELDS = [
    "箱号", "封条编号", "港区", "航段", "来源", "舱单编号", "箱实体编号",
    "幂等键", "交付时间", "备注说明",
]
IMPORT_FIELDS = ["来源文件", "文件指纹", "航次编号", "卸货港", "箱档数量", "导入时间", "备注说明"]

_TOKEN_RE = re.compile(r"[A-Za-z]{1,6}\d{1,14}[A-Za-z]?")
_SEAL_RE = re.compile(r"S\d{1,14}", re.IGNORECASE)


# ---------------------------------------------------------------- 小工具

def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_code(value: Any) -> str:
    """箱号/封条统一比较口径：去空白和连字符，转大写。"""
    return re.sub(r"[\s\-_]", "", str(value or "")).upper()


def normalize_area(value: Any) -> str:
    return str(value or "").strip()


def _first(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if payload.get(key) not in (None, ""):
            return payload[key]
    return ""


def _next_id(module: str) -> int:
    rows = store.rows(module)
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _row(module: str, entry_id: int | str | None) -> dict[str, Any] | None:
    if entry_id in (None, ""):
        return None
    try:
        target = int(entry_id)
    except (TypeError, ValueError):
        return None
    for row in store.rows(module):
        if int(row.get("id", 0)) == target:
            return row
    return None


def _base_row(status: str, *, pending: bool = True, abnormal: bool = False) -> dict[str, Any]:
    return {"status": status, "pending": pending, "abnormal": abnormal}


# ---------------------------------------------------------------- 模式

def current_mode() -> str:
    return str(store.migration.get("mode", MODE_DUAL))


def mode_allows_new() -> bool:
    return current_mode() != MODE_LEGACY


def switch_mode(mode: str) -> tuple[dict[str, Any] | None, str]:
    """切换迁移模式。回滚（legacy）后旧单仍可核对封条、办理交付。"""
    mode = str(mode or "").strip().lower()
    if mode not in VALID_MODES:
        return None, f"未知迁移模式：{mode}，可选 {list(VALID_MODES)}"
    with store.lock:
        store.migration["mode"] = mode
        store.migration["switched_at"] = now_text()
    labels = {MODE_DUAL: "新旧双轨", MODE_NEW: "新实体优先", MODE_LEGACY: "回滚至旧版"}
    return dict(store.migration), f"迁移模式已切换为{labels[mode]}"


def migration_status() -> dict[str, Any]:
    return {
        **store.migration,
        "counts": {
            "container": len(store.rows("container")),
            "container_entity": len(store.rows("container_entity")),
            "seal_receipt": len(store.rows("seal_receipt")),
            "delivery": len(store.rows("delivery")),
            "legacy_import": len(store.rows("legacy_import")),
        },
    }


# ---------------------------------------------------------------- 箱号/封条解析

def extract_container_seals(source: Any) -> list[tuple[str, str]]:
    """从旧舱单货物清单里解析 (箱号, 封条编号)。

    支持 ``"H17/S21, H18/S22"``、``"箱号 H17 封条 S21"``、``[{"箱号":..., "封条编号":...}]``
    等写法。封条统一按 ``S+数字`` 识别，箱号取其余字母数字组合。
    """
    if not source:
        return []

    if isinstance(source, (list, tuple)):
        pairs: list[tuple[str, str]] = []
        for item in source:
            if isinstance(item, dict):
                box = _first(item, "箱号", "container", "箱号文本")
                seal = _first(item, "封条编号", "封条", "seal", "封条号")
                if box or seal:
                    pairs.append((str(box), str(seal)))
            else:
                pairs.extend(extract_container_seals(str(item)))
        return _dedupe_pairs(pairs)

    text = str(source)
    tokens = [token.upper() for token in _TOKEN_RE.findall(text)]
    if not tokens:
        return []
    boxes: list[str] = []
    seals: list[str] = []
    for token in tokens:
        if _SEAL_RE.fullmatch(token):
            seals.append(token)
        else:
            boxes.append(token)

    pairs = []
    if seals:
        for index, box in enumerate(boxes):
            seal = seals[index] if index < len(seals) else seals[-1]
            pairs.append((box, seal))
    else:
        pairs = [(box, "") for box in boxes]
    return _dedupe_pairs(pairs)


def _dedupe_pairs(pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    result: list[tuple[str, str]] = []
    for box, seal in pairs:
        key = (normalize_code(box), normalize_code(seal))
        if key in seen or not key[0]:
            continue
        seen.add(key)
        result.append((str(box).strip(), str(seal).strip()))
    return result


# ---------------------------------------------------------------- 旧档查询

def legacy_container_rows(container_no: str, seal_no: str | None = None) -> list[dict[str, Any]]:
    box = normalize_code(container_no)
    seal = normalize_code(seal_no) if seal_no else ""
    rows = []
    for row in store.rows("container"):
        if normalize_code(row.get("箱号")) != box:
            continue
        if seal and normalize_code(row.get("封条编号")) != seal:
            continue
        rows.append(row)
    return rows


def restore_legacy_identity(container_no: str, seal_no: str | None = None) -> dict[str, Any] | None:
    """按原编号还原原箱与封条，并带上旧行里的原航次编号和卸货港。

    同一箱号/封条在旧文本里允许重复；无更多线索时取最早的原始留档，
    保证“按原编号还原”结果稳定可复现。
    """
    rows = legacy_container_rows(container_no, seal_no)
    if not rows:
        return None
    row = min(rows, key=lambda item: int(item.get("id", 0)))
    return {
        "箱号": row.get("箱号", ""),
        "封条编号": row.get("封条编号", ""),
        "箱型尺寸": row.get("箱型尺寸", ""),
        "原航次编号": row.get("原航次编号") or row.get("装载航次", ""),
        "卸货港": row.get("卸货港") or row.get("装卸港口", ""),
        "港区": row.get("港区", ""),
        "航段": row.get("航段", ""),
        "迁移状态": row.get("迁移状态", "未切换"),
        "旧行编号": row.get("id"),
    }


# ---------------------------------------------------------------- 箱实体

def find_entity(
    container_no: str,
    *,
    yard: str | None = None,
    seal_no: str | None = None,
) -> dict[str, Any] | None:
    """箱实体在港区内唯一：同一箱号可以换港区，但不能在同一港区重复建档。

    航段属于业务交付的口径，不参与箱实体唯一性，因此同一箱号在同一港区的两次
    航段交付仍指向同一个明确箱实体。
    """
    box = normalize_code(container_no)
    candidates = [
        row for row in store.rows("container_entity")
        if normalize_code(row.get("箱号")) == box
    ]
    if yard:
        candidates = [row for row in candidates if normalize_area(row.get("港区")) == normalize_area(yard)]
    if seal_no:
        sealed = [
            row for row in candidates
            if normalize_code(row.get("封条编号")) == normalize_code(seal_no)
        ]
        if sealed:
            candidates = sealed
    return candidates[-1] if candidates else None


def ensure_entity(
    container_no: str,
    seal_no: str,
    *,
    yard: str,
    leg: str,
    source: str,
    original_voyage: str = "",
    discharge_port: str = "",
    container_type: str = "",
    import_batch: int | None = None,
) -> dict[str, Any]:
    with store.lock:
        existing = find_entity(container_no, yard=yard)
        if existing is not None:
            if seal_no and not existing.get("封条编号"):
                existing["封条编号"] = seal_no
            if leg:
                existing["最近航段"] = leg
            if original_voyage and not existing.get("原航次编号"):
                existing["原航次编号"] = original_voyage
            if discharge_port and not existing.get("卸货港"):
                existing["卸货港"] = discharge_port
            return existing

        record = _base_row(ENTITY_LINKED, pending=False)
        record.update({
            "id": _next_id("container_entity"),
            "箱号": container_no,
            "封条编号": seal_no,
            "箱型尺寸": container_type,
            "港区": yard,
            "航段": leg,
            "最近航段": leg,
            "原航次编号": original_voyage,
            "卸货港": discharge_port,
            "来源": source,
            "迁移状态": ENTITY_LINKED,
            "导入批次": import_batch,
            "创建时间": now_text(),
            "备注说明": "",
        })
        store.rows("container_entity").append(record)
        return record


def _entity_by_id(entity_id: Any) -> dict[str, Any] | None:
    return _row("container_entity", entity_id)


# ---------------------------------------------------------------- 签封回执

def find_receipt(
    container_no: str,
    seal_no: str,
    *,
    yard: str | None = None,
    leg: str | None = None,
) -> dict[str, Any] | None:
    box = normalize_code(container_no)
    seal = normalize_code(seal_no)
    candidates = [
        row for row in store.rows("seal_receipt")
        if normalize_code(row.get("箱号")) == box and normalize_code(row.get("封条编号")) == seal
    ]
    if yard:
        candidates = [row for row in candidates if normalize_area(row.get("港区")) == normalize_area(yard)]
    if leg:
        candidates = [row for row in candidates if normalize_area(row.get("航段")) == normalize_area(leg)]
    if not candidates:
        return None
    # 已核验的回执优先，其次取最新登记的一条。
    candidates.sort(key=lambda row: (row.get("status") == RECEIPT_VERIFIED, int(row.get("id", 0))))
    return candidates[-1]


def _receipt_app_no(container_no: str, seal_no: str) -> str:
    digest = normalize_code(container_no) + normalize_code(seal_no)
    return f"APP-{digest or 'UNKNOWN'}"


def _upsert_receipt(
    *,
    container_no: str,
    seal_no: str,
    yard: str,
    leg: str,
    source: str,
    receipt_no: str = "",
    entity_id: int | None = None,
    status: str = RECEIPT_PENDING,
    delivered_at: str = "",
    import_batch: int | None = None,
) -> dict[str, Any]:
    existing = None
    if receipt_no:
        existing = next(
            (row for row in store.rows("seal_receipt") if row.get("回执编号") == receipt_no),
            None,
        )
    if existing is None:
        existing = find_receipt(container_no, seal_no, yard=yard or None, leg=leg or None)
    if existing is not None:
        # 已核验的回执不会被后来缺少港区依据的补报降级，避免回滚期把已有归属抹掉。
        if existing.get("status") == RECEIPT_VERIFIED and status != RECEIPT_VERIFIED:
            return existing
        existing.update({
            "箱号": container_no or existing.get("箱号"),
            "封条编号": seal_no or existing.get("封条编号"),
            "港区": yard or existing.get("港区"),
            "航段": leg or existing.get("航段"),
            "来源": source or existing.get("来源"),
            "箱实体编号": entity_id if entity_id is not None else existing.get("箱实体编号"),
            "status": status,
            "pending": status != RECEIPT_VERIFIED,
            "abnormal": status in (RECEIPT_SUPPLEMENT, RECEIPT_RETURNED),
        })
        if delivered_at:
            existing["交付日期"] = delivered_at
        return existing

    record = _base_row(status, pending=status != RECEIPT_VERIFIED,
                      abnormal=status in (RECEIPT_SUPPLEMENT, RECEIPT_RETURNED))
    record.update({
        "id": _next_id("seal_receipt"),
        "回执编号": receipt_no or f"SEAL-{_next_id('seal_receipt'):05d}",
        "箱号": container_no,
        "封条编号": seal_no,
        "港区": yard,
        "航段": leg,
        "来源": source,
        "箱实体编号": entity_id,
        "原申请编号": _receipt_app_no(container_no, seal_no),
        "交付日期": delivered_at,
        "导入批次": import_batch,
        "登记时间": now_text(),
        "备注说明": "",
    })
    store.rows("seal_receipt").append(record)
    return record


def register_seal_receipt(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """登记一条签封记录（旧封条补报 / 新签封回执）。

    * 带港区+航段：核对箱实体归属后置为已核验，需要时可直接落交付；
    * 缺港区依据：置为待补证，并返回原申请编号，提示回原申请补证。
    """
    container_no = str(_first(payload, "箱号", "container_no", "container"))
    seal_no = str(_first(payload, "封条编号", "封条", "seal_no", "seal"))
    if not container_no or not seal_no:
        return None, "登记签封记录缺少箱号或封条编号"

    yard = normalize_area(_first(payload, "港区", "yard"))
    leg = normalize_area(_first(payload, "航段", "leg"))
    source = str(_first(payload, "来源", "source") or "旧封条补报")
    receipt_no = str(_first(payload, "回执编号", "receipt_no"))
    delivered_at = str(_first(payload, "交付日期", "delivered_at"))
    declares_delivery = bool(payload.get("申报交付")) or bool(delivered_at)

    with store.lock:
        if not yard or not leg:
            receipt = _upsert_receipt(
                container_no=container_no, seal_no=seal_no, yard=yard, leg=leg,
                source=source, receipt_no=receipt_no, status=RECEIPT_SUPPLEMENT,
                delivered_at=delivered_at,
            )
            return receipt, (
                f"箱号 {container_no} 的封条 {seal_no} 缺少港区/航段依据，"
                f"不能核对箱实体归属，请回原申请 {receipt.get('原申请编号')} 补证"
            )

        entity = find_entity(container_no, yard=yard)
        if entity is None:
            conflicting = [
                row for row in store.rows("container_entity")
                if normalize_code(row.get("箱号")) == normalize_code(container_no)
            ]
            if conflicting:
                other = conflicting[-1]
                receipt = _upsert_receipt(
                    container_no=container_no, seal_no=seal_no, yard=yard, leg=leg,
                    source=source, receipt_no=receipt_no, status=RECEIPT_SUPPLEMENT,
                    delivered_at=delivered_at,
                )
                return receipt, (
                    f"箱号 {container_no} 已归属港区 {other.get('港区')}，"
                    f"与本次回执的 {yard} 不一致，请回原申请 "
                    f"{receipt.get('原申请编号')} 补证"
                )

            legacy = restore_legacy_identity(container_no, seal_no) or {}
            entity = ensure_entity(
                container_no, seal_no, yard=yard, leg=leg, source=source,
                original_voyage=str(legacy.get("原航次编号", "")),
                discharge_port=str(legacy.get("卸货港", "")),
            )

        receipt = _upsert_receipt(
            container_no=container_no, seal_no=seal_no, yard=yard, leg=leg,
            source=source, receipt_no=receipt_no, entity_id=int(entity["id"]),
            status=RECEIPT_VERIFIED, delivered_at=delivered_at,
        )
        if entity.get("status") != ENTITY_DELIVERED:
            entity["status"] = ENTITY_SEALED
            entity["pending"] = False
            entity["迁移状态"] = ENTITY_SEALED

        message = f"箱号 {container_no} 封条 {seal_no} 已核对至港区 {yard}/{leg} 的箱实体 {entity['id']}"
        if declares_delivery:
            delivery, created = _claim_delivery(
                container_no, seal_no, yard, leg, int(entity["id"]),
                source=source, receipt_id=receipt["id"], delivered_at=delivered_at,
            )
            if delivery is None:
                message += "；交付未生成：缺少港区依据"
            elif created:
                message += "；已生成有效交付"
            else:
                message += "；同一箱号封条已有有效交付，未重复生成"
        return receipt, message


def return_receipt_for_supplement(receipt_id: int | str) -> tuple[dict[str, Any] | None, str]:
    """没有港区依据的旧凭证回原申请补证。"""
    with store.lock:
        receipt = _row("seal_receipt", receipt_id)
        if receipt is None:
            return None, f"签封记录 {receipt_id} 不存在"
        receipt["status"] = RECEIPT_SUPPLEMENT
        receipt["pending"] = True
        receipt["abnormal"] = True
        receipt["退回时间"] = now_text()
        return receipt, (
            f"箱号 {receipt.get('箱号')} 的凭证已退回原申请 "
            f"{receipt.get('原申请编号')} 补证，补齐港区/航段后可重新核对"
        )


def supplement_receipt(receipt_id: int | str, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """原申请补证：补齐港区/航段后重新登记回执。"""
    receipt = _row("seal_receipt", receipt_id)
    if receipt is None:
        return None, f"签封记录 {receipt_id} 不存在"
    merged = {
        "箱号": payload.get("箱号") or receipt.get("箱号"),
        "封条编号": payload.get("封条编号") or receipt.get("封条编号"),
        "港区": payload.get("港区") or receipt.get("港区"),
        "航段": payload.get("航段") or receipt.get("航段"),
        "回执编号": receipt.get("回执编号"),
        "来源": payload.get("来源") or receipt.get("来源") or "补证回执",
        "交付日期": payload.get("交付日期") or receipt.get("交付日期"),
        "申报交付": payload.get("申报交付") or False,
    }
    return register_seal_receipt(merged)


# ---------------------------------------------------------------- 舱单核对

def manifest_version(manifest: dict[str, Any]) -> str:
    raw = str(manifest.get("舱单版本") or "").strip()
    return VERSION_NEW if raw in (VERSION_NEW, "新", "new") else VERSION_LEGACY


def signed_manifest_for(
    voyage_id: str | int,
    version: str,
    *,
    exclude_id: int | str | None = None,
) -> dict[str, Any] | None:
    """同一航次、同一版本下已签发的舱单（旧版与新版各留一条，互不遮挡）。"""
    for row in store.rows("manifest"):
        if str(row.get("航次编号")) != str(voyage_id):
            continue
        if exclude_id not in (None, "") and str(row.get("id")) == str(exclude_id):
            continue
        if row.get("status") != "已签发":
            continue
        if manifest_version(row) == version:
            return row
    return None


def _manifest_pairs(manifest: dict[str, Any]) -> list[tuple[str, str]]:
    explicit = manifest.get("箱号清单")
    pairs = extract_container_seals(explicit) if explicit else []
    if not pairs:
        pairs = extract_container_seals(manifest.get("货物清单"))

    # 旧舱单常只写箱号：按原编号回旧箱档补出封条，保留历史文本可办理的范围。
    filled: list[tuple[str, str]] = []
    for box, seal in pairs:
        if not seal:
            legacy = restore_legacy_identity(box)
            seal = str(legacy.get("封条编号", "")) if legacy else ""
        if box:
            filled.append((box, seal))
    return filled


def verify_manifest_seal(manifest_id: int | str) -> tuple[bool, Any]:
    """用封签迁移回执核对舱单里的箱实体归属。

    返回 ``(True, {"manifest_version", "entities"})`` 或 ``(False, 原因)``。
    新版舱单必须引用港区和航段，且回执归属必须与舱单一致。
    """
    manifest = _row("manifest", manifest_id)
    if manifest is None:
        return False, f"舱单 {manifest_id} 不存在或已归档"

    version = manifest_version(manifest)
    if version == VERSION_NEW and not mode_allows_new():
        return False, "系统已回滚至旧版，新版舱单停止核对与签发"

    pairs = _manifest_pairs(manifest)
    if not pairs:
        if version == VERSION_NEW:
            return False, "新版舱单缺少可核对的箱号和封条编号，无法引用港区箱实体"
        # 只登记货物的旧舱单不涉及箱实体，保留原有可办范围，继续按货物清单签发。
        return True, {
            "manifest_version": version,
            "manifest_id": manifest.get("id"),
            "港区": normalize_area(manifest.get("港区")),
            "航段": normalize_area(manifest.get("航段")),
            "entities": [],
            "note": "舱单未包含箱号/封条，按原货物清单办理",
        }

    yard = normalize_area(manifest.get("港区"))
    leg = normalize_area(manifest.get("航段"))
    if version == VERSION_NEW and (not yard or not leg):
        return False, "新版签发必须引用本次业务的港区和航段"

    resolved: list[dict[str, Any]] = []
    for box, seal in pairs:
        receipt = find_receipt(box, seal, yard=yard or None, leg=leg or None)
        if receipt is None:
            # 旧舱单常只留箱号文本，可能在回执里带港区/航段；退而按箱号+封条取已核验回执。
            receipt = find_receipt(box, seal)
        if receipt is None:
            return False, (
                f"箱号 {box} 封条 {seal} 缺少封签迁移回执，无法核对箱实体归属"
            )
        if receipt.get("status") in (RECEIPT_SUPPLEMENT, RECEIPT_RETURNED):
            return False, (
                f"箱号 {box} 封条 {seal} 的凭证没有港区依据，请回原申请 "
                f"{receipt.get('原申请编号')} 补证"
            )
        if receipt.get("status") != RECEIPT_VERIFIED:
            return False, f"箱号 {box} 封条 {seal} 的封签回执尚未核验"

        receipt_yard = normalize_area(receipt.get("港区"))
        receipt_leg = normalize_area(receipt.get("航段"))
        if not receipt_yard or not receipt_leg:
            return False, (
                f"箱号 {box} 封条 {seal} 的回执缺少港区依据，请回原申请 "
                f"{receipt.get('原申请编号')} 补证"
            )

        entity = _entity_by_id(receipt.get("箱实体编号")) or find_entity(
            box, yard=receipt_yard, seal_no=seal)
        if entity is None:
            return False, f"箱号 {box} 封条 {seal} 未关联到明确箱实体，请回原申请补证"

        if version == VERSION_NEW:
            if receipt_yard != yard or receipt_leg != leg:
                return False, (
                    f"箱号 {box} 的封签回执归属 {receipt_yard}/{receipt_leg} "
                    f"与舱单港区/航段 {yard}/{leg} 不一致"
                )
        elif normalize_area(entity.get("港区")) != receipt_yard:
            return False, f"箱号 {box} 的箱实体归属与封签回执不一致"

        resolved.append({
            "箱号": box,
            "封条编号": seal,
            "箱实体编号": entity.get("id"),
            "港区": receipt_yard,
            "航段": receipt_leg,
            "回执编号": receipt.get("回执编号"),
            "实体状态": entity.get("status"),
        })

    return True, {
        "manifest_version": version,
        "manifest_id": manifest.get("id"),
        "港区": yard,
        "航段": leg,
        "entities": resolved,
    }


# ---------------------------------------------------------------- 交付

def delivery_key(container_no: str, seal_no: str, yard: str, leg: str) -> str:
    return "|".join([
        normalize_code(container_no),
        normalize_code(seal_no),
        normalize_area(yard),
        normalize_area(leg),
    ])


def _valid_delivery(key: str) -> dict[str, Any] | None:
    for row in store.rows("delivery"):
        if row.get("幂等键") == key and row.get("status") == DELIVERY_VALID:
            return row
    return None


def _claim_delivery(
    container_no: str,
    seal_no: str,
    yard: str,
    leg: str,
    entity_id: int,
    *,
    source: str,
    manifest_id: int | None = None,
    receipt_id: int | None = None,
    delivered_at: str = "",
) -> tuple[dict[str, Any] | None, bool]:
    """幂等落一份有效交付；重复请求返回已有记录并把 created 标为 False。

    调用方需持有 ``store.lock``（可重入）。
    """
    if not normalize_area(yard) or not normalize_area(leg):
        return None, False

    key = delivery_key(container_no, seal_no, yard, leg)
    existing = _valid_delivery(key)
    if existing is not None:
        existing["重复请求次数"] = int(existing.get("重复请求次数", 0)) + 1
        existing["最后重复时间"] = now_text()
        return existing, False

    record = _base_row(DELIVERY_VALID, pending=False)
    record.update({
        "id": _next_id("delivery"),
        "箱号": container_no,
        "封条编号": seal_no,
        "港区": yard,
        "航段": leg,
        "来源": source,
        "舱单编号": manifest_id,
        "签封记录编号": receipt_id,
        "箱实体编号": entity_id,
        "幂等键": key,
        "交付时间": delivered_at or now_text(),
        "备注说明": "",
    })
    store.rows("delivery").append(record)

    entity = _entity_by_id(entity_id)
    if entity is not None:
        entity["status"] = ENTITY_DELIVERED
        entity["pending"] = False
        entity["迁移状态"] = ENTITY_DELIVERED
    return record, True


def _legacy_fallback_receipt(
    container_no: str,
    seal_no: str,
) -> dict[str, Any] | None:
    """回滚期旧单兜底：按原编号从旧文本还原箱与封条，补齐港区依据后生成回执。

    只有旧箱档本身留有港区/航段时才允许，确保“没有港区依据”依然只走补证。
    """
    restored = restore_legacy_identity(container_no, seal_no)
    if not restored:
        return None
    yard = normalize_area(restored.get("港区"))
    leg = normalize_area(restored.get("航段"))
    if not yard or not leg:
        return None
    with store.lock:
        ensure_entity(
            container_no, seal_no, yard=yard, leg=leg, source="旧单回滚",
            original_voyage=str(restored.get("原航次编号", "")),
            discharge_port=str(restored.get("卸货港", "")),
            container_type=str(restored.get("箱型尺寸", "")),
        )
        receipt, _ = register_seal_receipt({
            "箱号": container_no,
            "封条编号": seal_no,
            "港区": yard,
            "航段": leg,
            "来源": "旧单回滚",
        })
        if receipt is not None and receipt.get("status") != RECEIPT_VERIFIED:
            return None
        return receipt


def process_delivery(
    manifest_id: int | str,
    *,
    container_no: str | None = None,
    source: str | None = None,
    delivered_at: str = "",
) -> tuple[list[dict[str, Any]] | None, str]:
    """按舱单办理交付。旧舱单与新舱单走同一入口，交付按幂等键去重。"""
    with store.lock:
        manifest = _row("manifest", manifest_id)
        if manifest is None:
            return None, f"舱单 {manifest_id} 不存在或已归档"

        version = manifest_version(manifest)
        if version == VERSION_NEW and not mode_allows_new():
            return None, "系统已回滚至旧版，新版舱单不能办理交付，请使用旧舱单"

        # 回滚期旧单保留可办范围：缺少回执时按原编号从旧文本还原。
        if version == VERSION_LEGACY and not mode_allows_new():
            for box, seal in _manifest_pairs(manifest):
                if find_receipt(box, seal) is None:
                    _legacy_fallback_receipt(box, seal)

        ok, verified = verify_manifest_seal(manifest_id)
        if not ok:
            return None, str(verified)

        target = normalize_code(container_no) if container_no else ""
        entries = [
            item for item in verified["entities"]
            if not target or normalize_code(item["箱号"]) == target
        ]
        if not entries:
            return None, f"舱单 {manifest_id} 中没有箱号 {container_no} 可办理交付的记录"

        origin = source or ("新舱单" if version == VERSION_NEW else "旧舱单")
        deliveries: list[dict[str, Any]] = []
        created_count = 0
        for item in entries:
            receipt = find_receipt(item["箱号"], item["封条编号"])
            delivery, created = _claim_delivery(
                item["箱号"], item["封条编号"], item["港区"], item["航段"],
                int(item["箱实体编号"]),
                source=origin,
                manifest_id=int(manifest["id"]),
                receipt_id=int(receipt["id"]) if receipt else None,
                delivered_at=delivered_at,
            )
            if delivery is not None:
                deliveries.append(delivery)
                created_count += int(created)

        if not deliveries:
            return None, "交付未生成：缺少港区依据"
        if created_count:
            return deliveries, f"{origin}已办理 {created_count} 份有效交付"
        return deliveries, "同一箱号封条已有有效交付，未重复生成"


def list_deliveries(
    *,
    manifest_id: int | str | None = None,
    container_no: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    rows = list(store.rows("delivery"))
    if manifest_id not in (None, ""):
        rows = [row for row in rows if str(row.get("舱单编号")) == str(manifest_id)]
    if container_no:
        box = normalize_code(container_no)
        rows = [row for row in rows if normalize_code(row.get("箱号")) == box]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return rows


# ---------------------------------------------------------------- 旧档导入

def _archive_fingerprint(payload: dict[str, Any]) -> str:
    explicit = _first(payload, "文件指纹", "fingerprint", "file_key")
    if explicit:
        return str(explicit)
    source = str(_first(payload, "来源文件", "file", "文件名"))
    boxes = _first(payload, "箱档", "boxes", "containers") or []
    raw = json.dumps({"file": source, "boxes": boxes}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_legacy_archive(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """加载旧箱档。同一份旧档重复导入不会重复生成箱实体或第二份有效交付。"""
    boxes_raw = _first(payload, "箱档", "boxes", "containers") or []
    if isinstance(boxes_raw, dict):
        boxes_raw = [boxes_raw]
    if not isinstance(boxes_raw, list):
        return None, "旧箱档格式不正确，箱档应为列表"
    if not boxes_raw:
        return None, "旧箱档为空，没有可迁移的箱号"

    fingerprint = _archive_fingerprint(payload)
    source_file = str(_first(payload, "来源文件", "file", "文件名") or fingerprint[:12])
    default_voyage = str(_first(payload, "航次编号", "voyage", "voyage_id"))
    default_port = str(_first(payload, "卸货港", "discharge_port"))
    default_yard = normalize_area(_first(payload, "港区", "yard"))
    default_leg = normalize_area(_first(payload, "航段", "leg"))
    source = str(_first(payload, "来源", "source") or "旧档迁移")

    with store.lock:
        for existing in store.rows("legacy_import"):
            if existing.get("文件指纹") == fingerprint:
                existing["重复导入次数"] = int(existing.get("重复导入次数", 0)) + 1
                existing["最后导入时间"] = now_text()
                return existing, (
                    f"旧箱档 {existing.get('来源文件')} 已导入过，"
                    "未重复生成箱实体或第二份有效交付"
                )

        import_record = _base_row("已导入", pending=False)
        import_record.update({
            "id": _next_id("legacy_import"),
            "来源文件": source_file,
            "文件指纹": fingerprint,
            "航次编号": default_voyage,
            "卸货港": default_port,
            "箱档数量": len(boxes_raw),
            "导入时间": now_text(),
            "重复导入次数": 0,
            "备注说明": "",
        })
        store.rows("legacy_import").append(import_record)

        entity_count = 0
        for item in boxes_raw:
            if not isinstance(item, dict):
                continue
            container_no = str(_first(item, "箱号", "container_no", "container"))
            seal_no = str(_first(item, "封条编号", "封条", "seal_no", "seal"))
            if not container_no:
                continue
            yard = normalize_area(_first(item, "港区", "yard") or default_yard)
            leg = normalize_area(_first(item, "航段", "leg") or default_leg)
            voyage = str(_first(item, "原航次编号", "航次编号", "voyage") or default_voyage)
            port = str(_first(item, "卸货港", "discharge_port") or default_port)
            container_type = str(_first(item, "箱型尺寸", "type") or "")
            delivered_at = str(_first(item, "交付日期", "delivered_at"))

            # 兼容历史文本：旧箱号/封条按原样写入，允许重复。
            legacy_row = _base_row(
                "已交付" if delivered_at else "已签封",
                pending=False,
            )
            legacy_row.update({
                "id": _next_id("container"),
                "箱号": container_no,
                "箱型尺寸": container_type,
                "封条编号": seal_no,
                "装载航次": voyage,
                "装卸港口": port,
                "货主名称": str(_first(item, "货主名称", "owner") or ""),
                "温度要求": str(_first(item, "温度要求") or ""),
                "原航次编号": voyage,
                "卸货港": port,
                "港区": yard,
                "航段": leg,
                "迁移状态": "未切换",
                "备注说明": f"旧档迁移：{source_file}",
            })
            store.rows("container").append(legacy_row)

            if not yard or not leg:
                # 没有港区依据：只保留历史文本，回原申请补证后才能落到箱实体。
                _upsert_receipt(
                    container_no=container_no, seal_no=seal_no, yard=yard, leg=leg,
                    source=source, status=RECEIPT_SUPPLEMENT,
                    delivered_at=delivered_at, import_batch=int(import_record["id"]),
                )
                continue

            entity = ensure_entity(
                container_no, seal_no, yard=yard, leg=leg, source=source,
                original_voyage=voyage, discharge_port=port,
                container_type=container_type, import_batch=int(import_record["id"]),
            )
            entity_count += 1
            legacy_row["迁移状态"] = ENTITY_LINKED
            legacy_row["箱实体编号"] = entity["id"]

            receipt = _upsert_receipt(
                container_no=container_no, seal_no=seal_no, yard=yard, leg=leg,
                source=source, entity_id=int(entity["id"]), status=RECEIPT_VERIFIED,
                delivered_at=delivered_at, import_batch=int(import_record["id"]),
            )

            if delivered_at:
                _claim_delivery(
                    container_no, seal_no, yard, leg, int(entity["id"]),
                    source="旧档导入", receipt_id=int(receipt["id"]),
                    delivered_at=delivered_at,
                )

        store.migration["legacy_loaded"] = True
        store.migration["loaded_at"] = now_text()
        import_record["箱实体数量"] = entity_count
        return import_record, (
            f"旧箱档 {source_file} 已加载：{len(boxes_raw)} 条旧箱记录，"
            f"关联 {entity_count} 个箱实体"
        )

"""箱号登记领域服务：历史文本箱号/封条与港区箱实体双轨并存。

旧版箱号和封条都是可重复填写的自由文本；迁移后箱号要关联到港区内明确的箱实体，
并保留签封回执以便回滚时按旧单继续核对与交付。
"""
from __future__ import annotations

from typing import Any

from app.services import container_migration as migration
from app.services.base import BaseModuleService


class ContainerService(BaseModuleService):
    MODULE = "container"
    ENTITY = "集装箱"
    OPERATION_TERM = "确认签封"
    LIST_FIELDS = [
        "箱号", "箱型尺寸", "封条编号", "装载航次", "装卸港口", "货主名称",
        "原航次编号", "卸货港", "港区", "航段", "迁移状态", "备注说明",
    ]
    REQUIRED_FIELDS = ["箱号", "箱型尺寸", "封条编号"]
    STATUS_ORDER = ["草稿", "待签封", "已签封", "已交付"]
    ACTION_RULES = {"确认签封": "已签封", "标记异常": "待签封", "确认交付": "已交付"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 历史文本仍按原样登记，箱号/封条允许重复，不能被唯一性校验拦住。
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing

        entry["迁移状态"] = entry.get("迁移状态") or "未切换"
        yard = migration.normalize_area(entry.get("港区"))
        leg = migration.normalize_area(entry.get("航段"))
        container_no = str(entry.get("箱号") or "").strip()
        seal_no = str(entry.get("封条编号") or "").strip()
        if not yard or not leg or not container_no or not seal_no:
            # 没有港区依据的旧行保留文本状态，后续回原申请补证。
            return entry, []

        with migration.store.lock:
            original_voyage = str(entry.get("原航次编号") or entry.get("装载航次") or "")
            discharge_port = str(entry.get("卸货港") or entry.get("装卸港口") or "")
            entity = migration.ensure_entity(
                container_no, seal_no, yard=yard, leg=leg, source="箱号登记",
                original_voyage=original_voyage, discharge_port=discharge_port,
                container_type=str(entry.get("箱型尺寸") or ""),
            )
            receipt, _ = migration.register_seal_receipt({
                "箱号": container_no,
                "封条编号": seal_no,
                "港区": yard,
                "航段": leg,
                "来源": "箱号登记",
            })
            if receipt is not None and receipt.get("status") == migration.RECEIPT_VERIFIED:
                entry["迁移状态"] = migration.ENTITY_LINKED
                entry["箱实体编号"] = entity.get("id")
            else:
                # 港区归属冲突等情况下保留文本，等待补证，不强行标记已关联。
                entry["迁移状态"] = "待补证"
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "确认交付":
            entry = self.get_entry(entry_id)
            if entry is None:
                return None, f"集装箱 {entry_id} 不存在或已归档"
            container_no = str(entry.get("箱号") or "")
            seal_no = str(entry.get("封条编号") or "")

            # 回滚期旧行保留可办范围：没有回执时按原编号从旧文本还原。
            if not migration.mode_allows_new():
                if migration.find_receipt(container_no, seal_no) is None:
                    migration._legacy_fallback_receipt(container_no, seal_no)

            receipt = migration.find_receipt(container_no, seal_no)
            if receipt is None or receipt.get("status") != migration.RECEIPT_VERIFIED:
                app_no = (receipt or {}).get("原申请编号") or migration._receipt_app_no(
                    str(entry.get("箱号") or ""), str(entry.get("封条编号") or ""))
                return None, (
                    f"箱号 {entry.get('箱号')} 的凭证没有港区依据，"
                    f"请回原申请 {app_no} 补证后再办理交付"
                )

            yard = migration.normalize_area(receipt.get("港区"))
            leg = migration.normalize_area(receipt.get("航段"))
            entity = migration._entity_by_id(receipt.get("箱实体编号"))
            if entity is None:
                return None, f"箱号 {entry.get('箱号')} 未关联到明确箱实体，请回原申请补证"

            with migration.store.lock:
                delivery, created = migration._claim_delivery(
                    str(entry.get("箱号")), str(entry.get("封条编号")), yard, leg,
                    int(entity["id"]), source="箱号登记", receipt_id=int(receipt["id"]),
                )
            if delivery is None:
                return None, "交付未生成：缺少港区依据"
            result = super().run_action(entry_id, action)
            suffix = "已生成有效交付" if created else "同一箱号封条已有有效交付，未重复生成"
            return result[0], f"{result[1]}；{suffix}"

        return super().run_action(entry_id, action)

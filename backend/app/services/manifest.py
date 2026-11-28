"""舱单编制领域服务：跨模块业务链路（货物→舱单→幂等）校验。

迁移期要点：
* 旧舱单可在货物清单里保留当年留存的箱号/封条文本，仍能按原编号核对；
* 新版舱单签发必须引用本次业务的港区和航段，并用封签迁移回执核对箱实体归属；
* 旧舱单与新舱单可分别办理交付，交付按箱号+封条+港区+航段幂等去重。
"""
from __future__ import annotations

from typing import Any

from app.services import container_migration as migration
from app.services.base import BaseModuleService
from app.services.cross_module import (
    all_cargo_loaded_for_voyage,
    voyage_exists,
)


class ManifestService(BaseModuleService):
    MODULE = "manifest"
    ENTITY = "舱单"
    OPERATION_TERM = "签发舱单"
    LIST_FIELDS = [
        "航次编号", "货物清单", "托运方汇总", "件数合计", "吨位合计", "编制日期",
        "签发人员", "港区", "航段", "舱单版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["航次编号", "货物清单", "托运方汇总"]
    STATUS_ORDER = ["草稿", "待签发", "已签发", "已归档"]
    ACTION_RULES = {"签发舱单": "已签发", "退回修正": "草稿", "归档舱单": "已归档"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 两种版本的舱单都能编制：旧版凭货物清单文本，新版必须带港区+航段。
        version = migration.VERSION_NEW if str(values.get("舱单版本") or "").strip() in (
            migration.VERSION_NEW, "新", "new") else migration.VERSION_LEGACY
        if version == migration.VERSION_NEW and not migration.mode_allows_new():
            return None, "舱单编制失败：系统已回滚至旧版，新版舱单不能编制"
        if version == migration.VERSION_NEW:
            yard = migration.normalize_area(values.get("港区"))
            leg = migration.normalize_area(values.get("航段"))
            if not yard or not leg:
                return None, "舱单编制失败：新版舱单必须引用本次业务的港区和航段"
            if not migration.extract_container_seals(values.get("货物清单")):
                return None, "舱单编制失败：新版舱单货物清单缺少可核对的箱号和封条编号"

        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        entry["舱单版本"] = version

        # 跨模块校验：航次必须存在
        voyage_id = values.get("航次编号", "")
        if voyage_id:
            ok, msg = voyage_exists(voyage_id)
            if not ok:
                return None, f"舱单编制失败：{msg}"

        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 幂等校验：重复签认同一舱单不重复更新
        if action == "签发舱单":
            entry = self.get_entry(entry_id)
            if entry:
                voyage_id = entry.get("航次编号", "")
                version = migration.manifest_version(entry)
                # 旧舱单与新版舱单是两条并行链路：旧版已签发不挡新版签发，反之亦然。
                conflicting = migration.signed_manifest_for(
                    voyage_id, version, exclude_id=entry_id)
                if conflicting is not None:
                    if entry.get("status") == "已签发":
                        return entry, "舱单已签发，无需重复操作"
                    return None, (
                        f"签发失败：航次 {voyage_id} 的{version}舱单 "
                        f"{conflicting.get('id')} 已签发，不能重复签认"
                    )

                # 迁移核对：用封签迁移回执核对签发和历史交付的箱实体归属
                ok, verified = migration.verify_manifest_seal(entry_id)
                if not ok:
                    return None, f"签发失败：{verified}"

                # 校验货物是否全部装载
                if voyage_id:
                    has_loaded, loaded_cargo = all_cargo_loaded_for_voyage(voyage_id)
                    if not has_loaded:
                        return None, f"签发失败：航次 {voyage_id} 没有已装载货物"

                result, message = super().run_action(entry_id, action)
                if result is not None:
                    scope = (
                        f"港区 {verified['港区']}/{verified['航段']}"
                        if verified.get("港区") else "旧版货物清单"
                    )
                    result["核对箱实体"] = verified["entities"]
                    result["港区"] = verified.get("港区", "")
                    result["航段"] = verified.get("航段", "")
                    return result, f"{message}；已按封签迁移回执核对 {scope} 的 {len(verified['entities'])} 个箱实体"
                return result, message
        return super().run_action(entry_id, action)

    # ---------------------------------------------------------- 迁移动作

    def verify_seals(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """舱单编制用封签迁移回执核对签发和历史交付的箱实体归属。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"舱单 {entry_id} 不存在或已归档"
        ok, verified = migration.verify_manifest_seal(entry_id)
        if not ok:
            return None, str(verified)
        return {
            "舱单编号": entry_id,
            "舱单版本": verified["manifest_version"],
            "港区": verified.get("港区", ""),
            "航段": verified.get("航段", ""),
            "箱实体": verified["entities"],
        }, f"舱单 {entry_id} 已核对 {len(verified['entities'])} 个箱实体归属"

    def deliver(self, entry_id: int, payload: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, str]:
        """按舱单办理交付：旧舱单与新舱单共用同一幂等入口。"""
        return migration.process_delivery(
            entry_id,
            container_no=payload.get("箱号") or payload.get("container_no"),
            source=payload.get("来源") or payload.get("source"),
            delivered_at=str(payload.get("交付日期") or payload.get("delivered_at") or ""),
        )

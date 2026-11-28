"""内存数据仓库：给每个业务模块准备一份可筛选、可流转的示例数据。

真实项目里这里会换成数据库访问层；当前实现只依赖标准库，保证克隆下来就能起。
"""
from __future__ import annotations

import threading
from typing import Any

from app.seed import SEED_ROWS

# 箱号登记迁移相关的新表：历史文本与新箱实体双轨并存，旧档导入、封签回执和交付
# 都单独留痕，方便回滚时继续按旧单办理。
MIGRATION_TABLES = ("container_entity", "seal_receipt", "delivery", "legacy_import")


class Store:
    def __init__(self) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = {
            name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()
        }
        for name in MIGRATION_TABLES:
            self._tables.setdefault(name, [])
        # 迁移期的写操作（导入旧档、登记回执、生成交付）共用一把可重入锁，
        # 保证旧封条补报与新舱单签发同时到达时只落一份有效交付。
        self.lock = threading.RLock()
        self.migration: dict[str, Any] = {
            "mode": "dual",          # dual=新旧双轨；new=新实体优先；legacy=回滚保留旧单
            "legacy_loaded": False,
            "loaded_at": "",
        }

    def module_names(self) -> list[str]:
        # 迁移辅助表（箱实体/回执/交付/旧档导入）不属于业务模块看板，
        # 通过 /api/container-migration 专用接口访问。
        return sorted(name for name in self._tables if name not in MIGRATION_TABLES)

    def rows(self, module: str) -> list[dict[str, Any]]:
        return self._tables.setdefault(module, [])

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        for row in self.rows(module):
            if int(row.get("id", 0)) == entry_id:
                return row
        return None

    def overview(self) -> dict[str, object]:
        modules: list[dict[str, object]] = []
        for name in self.module_names():
            rows = self.rows(name)
            modules.append({
                "name": name,
                "created": len(rows),
                "pending": sum(1 for row in rows if row.get("pending")),
                "abnormal": sum(1 for row in rows if row.get("abnormal")),
            })
        cards = [
            {"label": "业务模块", "value": len(modules)},
            {"label": "今日新增", "value": sum(int(item["created"]) for item in modules)},
            {"label": "待处理", "value": sum(int(item["pending"]) for item in modules)},
            {"label": "异常量", "value": sum(int(item["abnormal"]) for item in modules)},
        ]
        return {"cards": cards, "modules": modules}


store = Store()

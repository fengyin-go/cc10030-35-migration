"""箱号迁移业务测试：旧文本兼容、封签回执、幂等交付、回滚与旧档重复导入。"""
from __future__ import annotations

import threading

import pytest

from app.services import container_migration as migration
from app.services.container import ContainerService
from app.services.manifest import ManifestService
from app.store import store

MANIFEST_OLD = 4   # 旧舱单：货物清单 H17/S21
MANIFEST_NEW = 5   # 新版舱单：引用洋山港区 / V-2024-118-SHA
YARD = "洋山港区"
LEG = "V-2024-118-SHA"


@pytest.fixture(autouse=True)
def _isolate_migration_state():
    """迁移表是进程级内存状态，测试前后恢复，避免相互污染。"""
    snapshot = {
        name: [dict(row) for row in store.rows(name)]
        for name in ("container", "manifest", "container_entity", "seal_receipt",
                     "delivery", "legacy_import")
    }
    migration_state = dict(store.migration)
    yield
    for name, rows in snapshot.items():
        table = store.rows(name)
        table.clear()
        table.extend(rows)
    store.migration.clear()
    store.migration.update(migration_state)


def _valid_deliveries() -> list[dict]:
    return [row for row in store.rows("delivery") if row.get("status") == migration.DELIVERY_VALID]


def _receipt(container_no="H17", seal_no="S21", yard=YARD, leg=LEG, **extra):
    values = {"箱号": container_no, "封条编号": seal_no, "港区": yard, "航段": leg}
    values.update(extra)
    return migration.register_seal_receipt(values)


class TestLegacyTextCompatibility:
    def test_duplicate_container_and_seal_text_is_allowed(self):
        svc = ContainerService()
        first, missing = svc.create_entry({"箱号": "H17", "箱型尺寸": "40HQ", "封条编号": "S21"})
        second, missing2 = svc.create_entry({"箱号": "H17", "箱型尺寸": "40HQ", "封条编号": "S21"})
        assert first is not None and not missing
        assert second is not None and not missing2
        # 没有港区依据时不强行关联箱实体，保留历史文本可办理的状态。
        assert first["迁移状态"] == "未切换"

    def test_legacy_identity_restores_original_voyage_and_port(self):
        restored = migration.restore_legacy_identity("H17", "S21")
        assert restored is not None
        assert restored["箱号"] == "H17"
        assert restored["封条编号"] == "S21"
        assert restored["原航次编号"]
        assert restored["卸货港"] == "上海港"


class TestSealReceipt:
    def test_receipt_without_yard_goes_back_to_original_application(self):
        receipt, message = _receipt(yard="", leg="", container_no="H17", seal_no="S21")
        assert receipt is not None
        assert receipt["status"] == migration.RECEIPT_SUPPLEMENT
        assert receipt["原申请编号"] == "APP-H17S21"
        assert "补证" in message and receipt["原申请编号"] in message

    def test_receipt_with_yard_links_entity(self):
        receipt, _ = _receipt()
        assert receipt["status"] == migration.RECEIPT_VERIFIED
        entity = migration._entity_by_id(receipt["箱实体编号"])
        assert entity is not None
        assert entity["港区"] == YARD

    def test_supplement_completes_missing_yard(self):
        receipt, _ = _receipt(yard="", leg="")
        supplemented, message = migration.supplement_receipt(receipt["id"], {"港区": YARD, "航段": LEG})
        assert supplemented["status"] == migration.RECEIPT_VERIFIED
        assert supplemented["港区"] == YARD

    def test_conflicting_yard_requires_supplement(self):
        _receipt()
        receipt, message = migration.register_seal_receipt({
            "箱号": "H17", "封条编号": "S21", "港区": "外高桥港区", "航段": LEG,
        })
        assert receipt["status"] == migration.RECEIPT_SUPPLEMENT
        assert "补证" in message


class TestManifestVerification:
    def test_new_manifest_requires_yard_and_leg(self):
        svc = ManifestService()
        entry, message = svc.create_entry({
            "航次编号": "V-2024-118",
            "货物清单": "H17/S21",
            "托运方汇总": "旧档货主甲",
            "舱单版本": "新版",
        })
        assert entry is None
        assert "港区和航段" in message

    def test_manifest_without_receipt_fails_verification(self):
        entry, message = ManifestService().verify_seals(MANIFEST_OLD)
        assert entry is None
        assert "封签迁移回执" in message

    def test_old_manifest_and_new_manifest_both_verify_after_receipt(self):
        _receipt()
        svc = ManifestService()
        old, _ = svc.verify_seals(MANIFEST_OLD)
        new, _ = svc.verify_seals(MANIFEST_NEW)
        assert old is not None and new is not None
        assert old["舱单版本"] == "旧版"
        assert new["舱单版本"] == "新版"
        assert {item["箱实体编号"] for item in old["箱实体"]} == {item["箱实体编号"] for item in new["箱实体"]}

    def test_new_manifest_rejects_receipt_from_other_leg(self):
        _receipt(leg="V-2024-119-SHA")
        entry, message = ManifestService().verify_seals(MANIFEST_NEW)
        assert entry is None
        assert "不一致" in message


class TestDeliveryIdempotency:
    def test_old_and_new_manifest_yield_single_valid_delivery(self):
        _receipt()
        svc = ManifestService()
        first, msg1 = svc.deliver(MANIFEST_OLD, {})
        second, msg2 = svc.deliver(MANIFEST_NEW, {})
        assert first and second
        assert len(_valid_deliveries()) == 1
        assert "未重复生成" in msg2

    def test_sign_manifest_runs_verification(self):
        _receipt()
        svc = ManifestService()
        entry = store.find("manifest", MANIFEST_NEW)
        entry["status"] = "草稿"
        result, message = svc.run_action(MANIFEST_NEW, "签发舱单")
        assert result is not None, message
        assert "封签迁移回执" in message

    def test_delivery_without_yard_receipt_is_rejected(self):
        receipt, _ = _receipt(yard="", leg="")
        entries, message = ManifestService().deliver(MANIFEST_OLD, {})
        assert entries is None
        assert "补证" in message
        assert receipt["status"] == migration.RECEIPT_SUPPLEMENT


class TestLegacyImport:
    def _archive(self):
        return {
            "来源文件": "legacy_2019.json",
            "港区": YARD,
            "航段": LEG,
            "箱档": [{
                "箱号": "H17",
                "封条编号": "S21",
                "原航次编号": "V-2024-118",
                "卸货港": "上海港",
                "交付日期": "2024-11-20",
            }],
        }

    def test_duplicate_import_is_idempotent(self):
        first, msg1 = migration.load_legacy_archive(self._archive())
        second, msg2 = migration.load_legacy_archive(self._archive())
        assert first["id"] == second["id"]
        assert "已导入过" in msg2
        assert len(store.rows("legacy_import")) == 1
        assert len(_valid_deliveries()) == 1

    def test_import_builds_entity_and_receipt(self):
        import_record, message = migration.load_legacy_archive(self._archive())
        assert import_record["箱实体数量"] == 1
        assert len(store.rows("container_entity")) == 1
        receipts = store.rows("seal_receipt")
        assert receipts and receipts[0]["status"] == migration.RECEIPT_VERIFIED


class TestConcurrentReplay:
    def test_simultaneous_supplement_and_new_manifest_delivery(self):
        """回放同箱号 H17 两次港区交付：旧封条补报与新舱单签发同时到达。"""
        _receipt(yard="", leg="")  # 旧行尚未完成切换
        migration.supplement_receipt(store.rows("seal_receipt")[0]["id"], {"港区": YARD, "航段": LEG})

        outcomes: list[str] = []
        barrier = threading.Barrier(2)

        def legacy_supplement():
            barrier.wait()
            _, message = migration.register_seal_receipt({
                "箱号": "H17", "封条编号": "S21", "港区": YARD, "航段": LEG,
                "来源": "旧封条补报", "申报交付": True,
            })
            outcomes.append(message)

        def new_manifest_deliver():
            barrier.wait()
            _, message = ManifestService().deliver(MANIFEST_NEW, {})
            outcomes.append(message)

        threads = [threading.Thread(target=legacy_supplement), threading.Thread(target=new_manifest_deliver)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(_valid_deliveries()) == 1
        assert len(outcomes) == 2

    def test_two_yard_legs_produce_two_valid_deliveries(self):
        """同箱号 H17 的两次港区交付分属不同航段，应各留一份有效交付。"""
        migration.register_seal_receipt({
            "箱号": "H17", "封条编号": "S21", "港区": YARD, "航段": "V-2024-118-SHA",
            "来源": "旧封条补报", "申报交付": True,
        })
        migration.register_seal_receipt({
            "箱号": "H17", "封条编号": "S21", "港区": YARD, "航段": "V-2024-119-SHA",
            "来源": "旧封条补报", "申报交付": True,
        })
        assert len(_valid_deliveries()) == 2
        # 同一港区的箱实体只有一个明确归属，两次交付都指向它。
        entities = [row for row in store.rows("container_entity") if row["箱号"] == "H17"]
        assert len(entities) == 1
        assert {row["箱实体编号"] for row in _valid_deliveries()} == {entities[0]["id"]}


class TestRollback:
    def test_legacy_mode_keeps_old_manifest_and_blocks_new(self):
        _receipt()
        assert migration.switch_mode("legacy")[0] is not None

        ok, message = ManifestService().verify_seals(MANIFEST_NEW)
        assert not ok and "回滚" in message
        old_ok, _ = ManifestService().verify_seals(MANIFEST_OLD)
        assert old_ok

        entries, delivery_message = ManifestService().deliver(MANIFEST_OLD, {})
        assert entries is not None

    def test_rollback_keeps_legacy_text_rows_actionable(self):
        svc = ContainerService()
        entry, _ = svc.create_entry({
            "箱号": "H17", "箱型尺寸": "40HQ", "封条编号": "S21", "港区": YARD, "航段": LEG,
        })
        migration.switch_mode("legacy")
        result, message = svc.run_action(entry["id"], "确认交付")
        assert result is not None, message

    def test_rollback_can_deliver_old_manifest_without_prior_receipt(self):
        """回滚仍保留旧单可办范围：旧舱单按原编号还原原箱与封条后仍可交付。"""
        assert migration.switch_mode("legacy")[0] is not None
        assert not store.rows("seal_receipt")
        entries, message = ManifestService().deliver(MANIFEST_OLD, {})
        assert entries is not None, message
        assert len(_valid_deliveries()) == 1
        assert migration.find_receipt("H17", "S21") is not None

    def test_rollback_no_yard_credential_still_requires_supplement(self):
        migration.switch_mode("legacy")
        receipt, message = migration.register_seal_receipt({"箱号": "H99", "封条编号": "S99"})
        assert receipt["status"] == migration.RECEIPT_SUPPLEMENT
        assert "补证" in message

    def test_unknown_mode_rejected(self):
        entry, message = migration.switch_mode("bogus")
        assert entry is None and "可选" in message

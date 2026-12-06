from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastener_bolt_query import FastenerBoltPipeline
from fastener_bolt_query.bolt_dict_deploy import BoltDictDeployService
from fastener_bolt_query.core import (
    CatalogVault,
    InquiryEditionLockedError,
    InquiryLineNotFoundError,
    InquiryNotFoundError,
    InquiryStateError,
)
from fastener_bolt_query.inquiry_retract_ledger import (
    MERGE_POLICY_WHOLE_ORDER_RECOMPUTE,
    ORDER_MERGED,
    ORDER_OPEN,
    ORDER_RECOMPUTE_REQUIRED,
    InquiryLineSpec,
    InquiryRetractLedgerService,
)
from fastener_bolt_query.server import BoltApiApp


class TestInquiryRetractLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = CatalogVault(Path(self._tmp.name) / "inquiry.db")
        self.dict_svc = BoltDictDeployService(self.vault)
        self.snap = Path(self._tmp.name) / "inquiry_snap.json"
        self.svc = InquiryRetractLedgerService(self.vault, self.dict_svc, snapshot_path=str(self.snap))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _submit(self, line_ids: tuple[str, ...] = ("L1", "L2", "L3"), policy: str | None = None):
        lines = [InquiryLineSpec(line_id=lid, query_text=f"M12x1.75 10.9 #{lid}") for lid in line_ids]
        if policy is None:
            return self.svc.submit_inquiry(lines=lines)
        return self.svc.submit_inquiry(lines=lines, merge_policy=policy)

    def _line(self, receipt, line_id: str):
        return next(line for line in receipt.lines if line.line_id == line_id)

    def test_submit_locks_active_edition_and_lines_pending(self) -> None:
        edition = self.dict_svc.active_edition()
        receipt = self._submit()
        self.assertEqual(receipt.edition_id, edition.edition_id)
        self.assertEqual(receipt.config_hash, edition.config_hash)
        self.assertEqual(receipt.order_status, ORDER_OPEN)
        self.assertEqual(receipt.last_event, "SUBMITTED")
        self.assertEqual(len(receipt.lines), 3)
        for line in receipt.lines:
            self.assertEqual(line.rewrite_status, "PENDING")
            self.assertEqual(line.verify_status, "PENDING")
            self.assertFalse(line.releasable)
        # 回执必须说明整单口径
        self.assertEqual(receipt.merge_policy, "PARTIAL_RETRACT")
        self.assertIn("PARTIAL_RETRACT", receipt.policy_statement)

    def test_per_line_receipt_tracks_rewrite_and_verify_status(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        r1 = self.svc.record_rewrite(iid, "L1", {"seed_term": "M12x1.75-10.9", "branches": 3})
        self.assertEqual(self._line(r1, "L1").rewrite_status, "RETURNED")
        self.assertEqual(self._line(r1, "L2").rewrite_status, "PENDING")
        self.assertEqual(r1.last_event, "REWRITE_RECORDED")

        r2 = self.svc.record_verification(iid, "L1", approved=True, verify_payload={"top_sku_id": "SKU-1"})
        self.assertEqual(self._line(r2, "L1").verify_status, "APPROVED")
        self.assertTrue(self._line(r2, "L1").releasable)
        self.assertEqual(r2.releasable_line_ids, ("L1",))
        self.assertEqual(self.svc.release_list(iid), ("L1",))

    def test_withdrawn_line_excluded_from_releasable_and_conclusion_preserved(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        self.svc.record_rewrite(iid, "L1", {"seed_term": "M12x1.75-10.9"})
        self.svc.record_verification(iid, "L1", approved=True, verify_payload={"top_sku_id": "SKU-1"})

        wd = self.svc.withdraw_line(iid, "L1", withdrawal_id="WD-1", reason="采购取消")
        line = self._line(wd, "L1")
        self.assertTrue(line.invalidated)
        self.assertFalse(line.releasable)
        self.assertEqual(wd.releasable_line_ids, ())
        self.assertEqual(wd.withdrawn_line_ids, ("L1",))
        # 已写入的结论原样保留，追加失效标记
        self.assertTrue(line.conclusion_preserved)
        self.assertIsNotNone(line.invalidation_marker)
        self.assertEqual(line.invalidation_marker["withdrawal_id"], "WD-1")
        self.assertTrue(line.invalidation_marker["conclusion_preserved"])

    def test_withdrawal_retry_idempotent_no_accumulation(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        first = self.svc.withdraw_line(iid, "L2", withdrawal_id="WD-2", reason="取消")
        self.assertEqual(first.last_event, "WITHDRAW_APPLIED")
        self.assertEqual(first.withdrawal_count, 1)

        retry = self.svc.withdraw_line(iid, "L2", withdrawal_id="WD-2", reason="取消")
        self.assertEqual(retry.last_event, "WITHDRAW_DUPLICATE")
        self.assertEqual(retry.withdrawal_count, 1)
        self.assertEqual(retry.withdrawn_line_ids, ("L2",))
        marker = self._line(retry, "L2").invalidation_marker
        self.assertEqual(marker["marked_at_utc"], self._line(first, "L2").invalidation_marker["marked_at_utc"])

        # 不同 withdrawal_id 指向已撤回行：同样不重复作废、不累计
        again = self.svc.withdraw_line(iid, "L2", withdrawal_id="WD-2-NEW", reason="重复取消")
        self.assertEqual(again.last_event, "WITHDRAW_ALREADY_WITHDRAWN")
        self.assertEqual(again.withdrawal_count, 1)
        self.assertEqual(self._line(again, "L2").invalidation_marker["withdrawal_id"], "WD-2")

    def test_late_result_after_withdrawal_recorded_but_not_releasable(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        # 核对没返回就撤走
        self.svc.withdraw_line(iid, "L3", withdrawal_id="WD-3", reason="撤走")
        late = self.svc.record_verification(iid, "L3", approved=True, verify_payload={"top_sku_id": "SKU-9"})
        self.assertEqual(late.last_event, "LATE_RESULT_RECORDED")
        line = self._line(late, "L3")
        # 迟到的结论原样落账，但行保持失效、不得放行
        self.assertEqual(line.verify_status, "APPROVED")
        self.assertTrue(line.conclusion_preserved)
        self.assertTrue(line.late_result_after_withdrawal)
        self.assertTrue(line.invalidated)
        self.assertFalse(line.releasable)
        self.assertEqual(late.releasable_line_ids, ())

    def test_edition_lock_rejects_result_from_newer_edition(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        ed1 = self.dict_svc.active_edition()
        self.dict_svc.deploy_edition(ed1.edition_id, "ed-2", "10.9", [], [])
        # 换版不能只改几行：新版词典下计算的行结果不得混入锁定旧版的询价
        with self.assertRaises(InquiryEditionLockedError) as ctx:
            self.svc.record_verification(iid, "L1", approved=True)
        self.assertEqual(ctx.exception.locked_edition_id, ed1.edition_id)
        # 旧版锁定的行状态未被污染
        current = self.svc.receipt(iid)
        self.assertEqual(current.edition_id, ed1.edition_id)
        self.assertEqual(self._line(current, "L1").verify_status, "PENDING")

    def test_partial_retract_after_merge_keeps_completed_lines(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        for lid in ("L1", "L2", "L3"):
            self.svc.record_verification(iid, lid, approved=True)
        merged = self.svc.merge_order(iid)
        self.assertEqual(merged.order_status, ORDER_MERGED)
        self.assertEqual(set(merged.releasable_line_ids), {"L1", "L2", "L3"})

        wd = self.svc.withdraw_line(iid, "L2", withdrawal_id="WD-L2", reason="并入整单后撤回")
        # 口径=PARTIAL_RETRACT：保留已完成行，只收回撤回行，其余行不被拖住
        self.assertEqual(wd.order_status, ORDER_MERGED)
        self.assertEqual(set(wd.releasable_line_ids), {"L1", "L3"})
        self.assertIn("PARTIAL_RETRACT", wd.policy_statement)
        self.assertEqual(
            self._line(wd, "L2").invalidation_marker["order_status_at_withdrawal"], ORDER_MERGED
        )
        # 部分收回口径下不允许整单重算
        with self.assertRaises(InquiryStateError):
            self.svc.recompute_order(iid)

    def test_whole_order_recompute_blocks_all_until_recomputed(self) -> None:
        receipt = self._submit(line_ids=("W1", "W2"), policy=MERGE_POLICY_WHOLE_ORDER_RECOMPUTE)
        iid = receipt.inquiry_id
        self.assertIn("WHOLE_ORDER_RECOMPUTE", receipt.policy_statement)
        self.svc.record_verification(iid, "W1", approved=True)
        self.svc.record_verification(iid, "W2", approved=True)
        self.svc.merge_order(iid)

        wd = self.svc.withdraw_line(iid, "W2", withdrawal_id="WD-W2", reason="批次召回")
        # 口径=WHOLE_ORDER_RECOMPUTE：整单一起退回重算，全部行暂停放行
        self.assertEqual(wd.order_status, ORDER_RECOMPUTE_REQUIRED)
        self.assertEqual(wd.releasable_line_ids, ())
        self.assertFalse(self._line(wd, "W1").releasable)

        recomputed = self.svc.recompute_order(iid)
        self.assertEqual(recomputed.order_status, ORDER_MERGED)
        self.assertEqual(recomputed.merge_seq, 2)
        # 重算后撤回行仍永久排除，其余行恢复放行
        self.assertEqual(recomputed.releasable_line_ids, ("W1",))
        self.assertEqual(recomputed.withdrawn_line_ids, ("W2",))

    def test_merge_requires_all_active_lines_verified(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        self.svc.record_verification(iid, "L1", approved=True)
        with self.assertRaises(InquiryStateError):
            self.svc.merge_order(iid)
        # 撤走的行不拖住整单合并
        self.svc.withdraw_line(iid, "L2", withdrawal_id="WD-L2")
        self.svc.record_verification(iid, "L3", approved=False)
        merged = self.svc.merge_order(iid)
        self.assertEqual(merged.order_status, ORDER_MERGED)
        self.assertEqual(merged.releasable_line_ids, ("L1",))

    def test_unknown_inquiry_and_line_raise(self) -> None:
        with self.assertRaises(InquiryNotFoundError):
            self.svc.receipt("INQ-MISSING")
        receipt = self._submit()
        with self.assertRaises(InquiryLineNotFoundError):
            self.svc.withdraw_line(receipt.inquiry_id, "LX", withdrawal_id="WD-X")

    def test_receipt_survives_service_restart_and_replay_still_idempotent(self) -> None:
        receipt = self._submit()
        iid = receipt.inquiry_id
        self.svc.record_verification(iid, "L1", approved=True)
        self.svc.withdraw_line(iid, "L1", withdrawal_id="WD-1", reason="取消")

        restarted = InquiryRetractLedgerService(self.vault, self.dict_svc)
        current = restarted.receipt(iid)
        self.assertEqual(current.withdrawal_count, 1)
        self.assertEqual(current.withdrawn_line_ids, ("L1",))
        replay = restarted.withdraw_line(iid, "L1", withdrawal_id="WD-1", reason="取消")
        self.assertEqual(replay.last_event, "WITHDRAW_DUPLICATE")
        self.assertEqual(replay.withdrawal_count, 1)

    def test_atomic_snapshot_exported(self) -> None:
        receipt = self._submit()
        self.svc.record_verification(receipt.inquiry_id, "L1", approved=True)
        self.assertTrue(self.snap.is_file())
        data = json.loads(self.snap.read_text(encoding="utf-8"))
        self.assertEqual(len(data["recent_inquiries"]), 1)
        self.assertEqual(data["recent_inquiries"][0]["inquiry_id"], receipt.inquiry_id)


class TestInquiryRetractLedgerHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.pipe = FastenerBoltPipeline(Path(self._tmp.name) / "http_inquiry.db")
        self.app = BoltApiApp(self.pipe)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_inquiry_flow_and_edition_lock_conflict(self) -> None:
        status, submitted = self.app.dispatch("POST", "/api/v1/fastener/inquiry/submit", {
            "lines": [
                {"line_id": "L1", "query_text": "M12x1.75 10.9"},
                {"line_id": "L2", "query_text": "M10x1.5 8.8"},
            ]
        })
        self.assertEqual(status, 200)
        iid = submitted["inquiry_id"]
        self.assertEqual(submitted["merge_policy"], "PARTIAL_RETRACT")

        status, verified = self.app.dispatch("POST", "/api/v1/fastener/inquiry/result", {
            "inquiry_id": iid, "line_id": "L1", "stage": "verify", "approved": True,
            "payload": {"top_sku_id": "SKU-1"},
        })
        self.assertEqual(status, 200)
        self.assertEqual(verified["releasable_line_ids"], ["L1"])

        # 撤回重试通过 HTTP 同样幂等
        for _ in range(2):
            status, wd = self.app.dispatch("POST", "/api/v1/fastener/inquiry/withdraw", {
                "inquiry_id": iid, "line_id": "L1", "withdrawal_id": "WD-HTTP-1", "reason": "取消",
            })
            self.assertEqual(status, 200)
        self.assertEqual(wd["withdrawal_count"], 1)
        self.assertEqual(wd["last_event"], "WITHDRAW_DUPLICATE")
        self.assertEqual(wd["releasable_line_ids"], [])

        status, receipt = self.app.dispatch("GET", f"/api/v1/fastener/inquiry/receipt?inquiry_id={iid}", {})
        self.assertEqual(status, 200)
        self.assertEqual(receipt["withdrawn_line_ids"], ["L1"])

        # 词典换版后，旧询价锁定版本，行结果提交返回 409
        ed = self.pipe.dict_deploy.active_edition()
        self.pipe.dict_deploy.deploy_edition(ed.edition_id, "ed-http-2", "10.9", [], [])
        status, conflict = self.app.dispatch("POST", "/api/v1/fastener/inquiry/result", {
            "inquiry_id": iid, "line_id": "L2", "stage": "verify", "approved": True,
        })
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "INQUIRY_EDITION_LOCKED")
        self.assertEqual(conflict["locked_edition_id"], ed.edition_id)

        status, missing = self.app.dispatch("GET", "/api/v1/fastener/inquiry/receipt?inquiry_id=INQ-NOPE", {})
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"], "INQUIRY_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()

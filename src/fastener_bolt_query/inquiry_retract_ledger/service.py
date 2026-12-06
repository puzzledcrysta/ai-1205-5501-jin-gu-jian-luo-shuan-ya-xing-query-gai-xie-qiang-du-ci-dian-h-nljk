from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from ..bolt_dict_deploy import BoltDictDeployService
from ..core import CatalogVault
from .contracts import (
    MERGE_POLICY_PARTIAL_RETRACT,
    VERIFY_APPROVED,
    VERIFY_REJECTED,
    InquiryLineSpec,
    InquiryReceipt,
)
from .retract_ledger import STAGE_REWRITE, STAGE_VERIFY, InquiryRetractLedger


class InquiryRetractLedgerService:
    """Public multi-line inquiry service with edition lock and idempotent withdrawal receipts.

    The whole inquiry locks the dictionary edition active at submit time; a
    dictionary deploy/rollback never retro-applies to a subset of lines — line
    results computed under a different edition are rejected with
    ``InquiryEditionLockedError`` (换版不能只改几行). The ledger keeps no
    edition-keyed cache, so it registers no invalidation hook.
    """

    def __init__(
        self,
        vault: CatalogVault,
        dict_service: BoltDictDeployService,
        snapshot_path: str | Path | None = None,
    ) -> None:
        self._dict_service = dict_service
        self._ledger = InquiryRetractLedger(vault, snapshot_path=snapshot_path)

    def submit_inquiry(
        self,
        lines: list[InquiryLineSpec],
        merge_policy: str = MERGE_POLICY_PARTIAL_RETRACT,
        inquiry_id: str | None = None,
    ) -> InquiryReceipt:
        edition = self._dict_service.active_edition()
        iid = inquiry_id or f"INQ-{uuid.uuid4().hex[:12].upper()}"
        event = self._ledger.submit_inquiry(
            inquiry_id=iid,
            lines=lines,
            merge_policy=merge_policy,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
        )
        receipt = self._ledger.build_receipt(iid, last_event=event)
        self._ledger.export_snapshot()
        return receipt

    def record_rewrite(
        self,
        inquiry_id: str,
        line_id: str,
        rewrite_payload: dict[str, Any],
    ) -> InquiryReceipt:
        edition = self._dict_service.active_edition()
        event = self._ledger.record_result(
            inquiry_id=inquiry_id,
            line_id=line_id,
            stage=STAGE_REWRITE,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            payload=rewrite_payload,
        )
        receipt = self._ledger.build_receipt(inquiry_id, last_event=event)
        self._ledger.export_snapshot()
        return receipt

    def record_verification(
        self,
        inquiry_id: str,
        line_id: str,
        approved: bool,
        verify_payload: dict[str, Any] | None = None,
    ) -> InquiryReceipt:
        edition = self._dict_service.active_edition()
        event = self._ledger.record_result(
            inquiry_id=inquiry_id,
            line_id=line_id,
            stage=STAGE_VERIFY,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            payload=verify_payload or {},
            verify_status=VERIFY_APPROVED if approved else VERIFY_REJECTED,
        )
        receipt = self._ledger.build_receipt(inquiry_id, last_event=event)
        self._ledger.export_snapshot()
        return receipt

    def withdraw_line(
        self,
        inquiry_id: str,
        line_id: str,
        withdrawal_id: str,
        reason: str = "",
    ) -> InquiryReceipt:
        event = self._ledger.withdraw_line(
            inquiry_id=inquiry_id,
            line_id=line_id,
            withdrawal_id=withdrawal_id,
            reason=reason,
        )
        receipt = self._ledger.build_receipt(inquiry_id, last_event=event)
        self._ledger.export_snapshot()
        return receipt

    def merge_order(self, inquiry_id: str) -> InquiryReceipt:
        event = self._ledger.merge_order(inquiry_id)
        receipt = self._ledger.build_receipt(inquiry_id, last_event=event)
        self._ledger.export_snapshot()
        return receipt

    def recompute_order(self, inquiry_id: str) -> InquiryReceipt:
        event = self._ledger.recompute_order(inquiry_id)
        receipt = self._ledger.build_receipt(inquiry_id, last_event=event)
        self._ledger.export_snapshot()
        return receipt

    def receipt(self, inquiry_id: str) -> InquiryReceipt:
        return self._ledger.build_receipt(inquiry_id)

    def release_list(self, inquiry_id: str) -> tuple[str, ...]:
        return self._ledger.build_receipt(inquiry_id).releasable_line_ids

    def recent_receipts(self, limit: int = 20) -> list[InquiryReceipt]:
        return self._ledger.recent_receipts(limit=limit)

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core import (
    CatalogVault,
    InquiryEditionLockedError,
    InquiryLineNotFoundError,
    InquiryNotFoundError,
    InquiryStateError,
    atomic_write_json,
)
from .contracts import (
    MERGE_POLICIES,
    MERGE_POLICY_WHOLE_ORDER_RECOMPUTE,
    ORDER_MERGED,
    ORDER_OPEN,
    ORDER_RECOMPUTE_REQUIRED,
    REWRITE_RETURNED,
    VERIFY_APPROVED,
    VERIFY_PENDING,
    VERIFY_REJECTED,
    InquiryLineReceipt,
    InquiryLineSpec,
    InquiryReceipt,
    policy_statement_for,
)

STAGE_REWRITE = "rewrite"
STAGE_VERIFY = "verify"
RESULT_STAGES = (STAGE_REWRITE, STAGE_VERIFY)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class InquiryRetractLedger:
    """SQLite WAL ledger for multi-line procurement inquiries with idempotent withdrawals.

    Race semantics: withdrawal and line-result commits are serialized by
    ``BEGIN IMMEDIATE``; the final state is independent of commit order —
    conclusions are preserved as-is, an invalidation marker is appended, and a
    withdrawn line never enters the releasable list.
    """

    def __init__(self, vault: CatalogVault, snapshot_path: str | Path | None = None) -> None:
        self.vault = vault
        self.snapshot_path = Path(snapshot_path) if snapshot_path else None

    # ------------------------------------------------------------------
    # internal helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _fetch_batch(conn: sqlite3.Connection, inquiry_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM inquiry_batches WHERE inquiry_id = ?", (inquiry_id,)
        ).fetchone()
        if row is None:
            raise InquiryNotFoundError(f"Inquiry {inquiry_id} not found")
        return row

    @staticmethod
    def _fetch_line(conn: sqlite3.Connection, inquiry_id: str, line_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM inquiry_lines WHERE inquiry_id = ? AND line_id = ?",
            (inquiry_id, line_id),
        ).fetchone()
        if row is None:
            raise InquiryLineNotFoundError(f"Line {line_id} not found in inquiry {inquiry_id}")
        return row

    @staticmethod
    def _assert_edition_lock(
        batch: sqlite3.Row, edition_id: int, config_hash: str
    ) -> None:
        locked_edition = int(batch["edition_id"])
        locked_hash = str(batch["config_hash"])
        if locked_edition != int(edition_id) or locked_hash != str(config_hash):
            raise InquiryEditionLockedError(
                inquiry_id=str(batch["inquiry_id"]),
                locked_edition_id=locked_edition,
                provided_edition_id=int(edition_id),
            )

    # ------------------------------------------------------------------
    # mutations (each returns the receipt last_event tag)
    # ------------------------------------------------------------------
    def submit_inquiry(
        self,
        inquiry_id: str,
        lines: list[InquiryLineSpec],
        merge_policy: str,
        edition_id: int,
        config_hash: str,
    ) -> str:
        if not lines:
            raise ValueError("inquiry requires at least one line")
        if merge_policy not in MERGE_POLICIES:
            raise ValueError(f"merge_policy must be one of {MERGE_POLICIES}")
        seen: set[str] = set()
        for spec in lines:
            if not spec.line_id.strip():
                raise ValueError("line_id must be non-blank")
            if spec.line_id in seen:
                raise ValueError(f"duplicate line_id: {spec.line_id}")
            seen.add(spec.line_id)

        now = _utc_now()
        with self.vault.write_tx() as conn:
            existing = conn.execute(
                "SELECT inquiry_id FROM inquiry_batches WHERE inquiry_id = ?", (inquiry_id,)
            ).fetchone()
            if existing is not None:
                raise InquiryStateError(f"Inquiry {inquiry_id} already submitted")
            conn.execute(
                """
                INSERT INTO inquiry_batches (
                    inquiry_id, edition_id, config_hash, merge_policy,
                    order_status, merge_seq, created_at_utc, merged_at_utc
                ) VALUES (?, ?, ?, ?, ?, 0, ?, NULL)
                """,
                (inquiry_id, edition_id, config_hash, merge_policy, ORDER_OPEN, now),
            )
            for seq, spec in enumerate(lines):
                conn.execute(
                    """
                    INSERT INTO inquiry_lines (
                        inquiry_id, line_id, line_seq, query_text,
                        rewrite_status, verify_status, conclusion_json,
                        invalidated, invalidation_marker_json,
                        late_result_after_withdrawal, updated_at_utc
                    ) VALUES (?, ?, ?, ?, 'PENDING', 'PENDING', NULL, 0, NULL, 0, ?)
                    """,
                    (inquiry_id, spec.line_id, seq, spec.query_text, now),
                )
        return "SUBMITTED"

    def record_result(
        self,
        inquiry_id: str,
        line_id: str,
        stage: str,
        edition_id: int,
        config_hash: str,
        payload: dict[str, Any],
        verify_status: str | None = None,
    ) -> str:
        """Record a per-line rewrite/verification result under the locked edition.

        A result arriving after the line was withdrawn is still preserved
        as-is (conclusion kept, late flag set) but the line stays invalidated
        and never becomes releasable.
        """
        if stage not in RESULT_STAGES:
            raise ValueError(f"stage must be one of {RESULT_STAGES}")
        if stage == STAGE_VERIFY and verify_status not in (VERIFY_APPROVED, VERIFY_REJECTED):
            raise ValueError("verify_status must be APPROVED or REJECTED for stage=verify")

        with self.vault.write_tx() as conn:
            batch = self._fetch_batch(conn, inquiry_id)
            # 整份询价锁定同一版词典：换版后的行结果不得混入旧单（换版不能只改几行）
            self._assert_edition_lock(batch, edition_id, config_hash)
            row = self._fetch_line(conn, inquiry_id, line_id)

            conclusion = json.loads(row["conclusion_json"]) if row["conclusion_json"] else {}
            conclusion[stage] = dict(payload)
            invalidated = bool(row["invalidated"])
            late_flag = 1 if invalidated else int(row["late_result_after_withdrawal"])
            now = _utc_now()

            if stage == STAGE_REWRITE:
                conn.execute(
                    """
                    UPDATE inquiry_lines
                    SET rewrite_status = ?, conclusion_json = ?,
                        late_result_after_withdrawal = ?, updated_at_utc = ?
                    WHERE inquiry_id = ? AND line_id = ?
                    """,
                    (
                        REWRITE_RETURNED,
                        json.dumps(conclusion, ensure_ascii=False),
                        late_flag,
                        now,
                        inquiry_id,
                        line_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE inquiry_lines
                    SET verify_status = ?, conclusion_json = ?,
                        late_result_after_withdrawal = ?, updated_at_utc = ?
                    WHERE inquiry_id = ? AND line_id = ?
                    """,
                    (
                        str(verify_status),
                        json.dumps(conclusion, ensure_ascii=False),
                        late_flag,
                        now,
                        inquiry_id,
                        line_id,
                    ),
                )
        if invalidated:
            return "LATE_RESULT_RECORDED"
        return "REWRITE_RECORDED" if stage == STAGE_REWRITE else "VERIFY_RECORDED"

    def withdraw_line(
        self,
        inquiry_id: str,
        line_id: str,
        withdrawal_id: str,
        reason: str = "",
    ) -> str:
        """Invalidate a line idempotently; retry of the same withdrawal never accumulates."""
        if not withdrawal_id.strip():
            raise ValueError("withdrawal_id must be non-blank")

        with self.vault.write_tx() as conn:
            batch = self._fetch_batch(conn, inquiry_id)
            row = self._fetch_line(conn, inquiry_id, line_id)

            existing = conn.execute(
                "SELECT * FROM inquiry_withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
            ).fetchone()
            if existing is not None:
                if str(existing["inquiry_id"]) != inquiry_id or str(existing["line_id"]) != line_id:
                    raise InquiryStateError(
                        f"withdrawal_id {withdrawal_id} already bound to "
                        f"{existing['inquiry_id']}/{existing['line_id']}"
                    )
                # 同一撤回重试：不重复作废、不累计，直接回放大局回执
                return "WITHDRAW_DUPLICATE"
            if bool(row["invalidated"]):
                # 该行已被其他撤回作废：保持单一失效标记，不累计
                return "WITHDRAW_ALREADY_WITHDRAWN"

            now = _utc_now()
            marker = {
                "withdrawal_id": withdrawal_id,
                "reason": str(reason),
                "marked_at_utc": now,
                "merge_policy": str(batch["merge_policy"]),
                "order_status_at_withdrawal": str(batch["order_status"]),
                "conclusion_preserved": row["conclusion_json"] is not None,
            }
            conn.execute(
                """
                INSERT INTO inquiry_withdrawals (
                    withdrawal_id, inquiry_id, line_id, reason, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (withdrawal_id, inquiry_id, line_id, str(reason), now),
            )
            # 已写入的结论原样保留（conclusion_json 不动），仅追加失效标记
            conn.execute(
                """
                UPDATE inquiry_lines
                SET invalidated = 1, invalidation_marker_json = ?, updated_at_utc = ?
                WHERE inquiry_id = ? AND line_id = ?
                """,
                (json.dumps(marker, ensure_ascii=False), now, inquiry_id, line_id),
            )
            # 撤回到达时结论已并入整单：按口径决定整单一起退回重算或只收回本行
            if (
                str(batch["order_status"]) == ORDER_MERGED
                and str(batch["merge_policy"]) == MERGE_POLICY_WHOLE_ORDER_RECOMPUTE
            ):
                conn.execute(
                    "UPDATE inquiry_batches SET order_status = ? WHERE inquiry_id = ?",
                    (ORDER_RECOMPUTE_REQUIRED, inquiry_id),
                )
        return "WITHDRAW_APPLIED"

    def merge_order(self, inquiry_id: str) -> str:
        """Merge all returned line conclusions into the whole-order conclusion."""
        with self.vault.write_tx() as conn:
            batch = self._fetch_batch(conn, inquiry_id)
            if str(batch["order_status"]) != ORDER_OPEN:
                raise InquiryStateError(
                    f"Inquiry {inquiry_id} in status {batch['order_status']} cannot be merged"
                )
            pending = conn.execute(
                """
                SELECT COUNT(*) AS c FROM inquiry_lines
                WHERE inquiry_id = ? AND invalidated = 0 AND verify_status = ?
                """,
                (inquiry_id, VERIFY_PENDING),
            ).fetchone()
            if int(pending["c"]) > 0:
                raise InquiryStateError(
                    f"Inquiry {inquiry_id} has {pending['c']} active line(s) pending verification"
                )
            conn.execute(
                """
                UPDATE inquiry_batches
                SET order_status = ?, merge_seq = merge_seq + 1, merged_at_utc = ?
                WHERE inquiry_id = ?
                """,
                (ORDER_MERGED, _utc_now(), inquiry_id),
            )
        return "MERGED"

    def recompute_order(self, inquiry_id: str) -> str:
        """Complete whole-order recompute after a WHOLE_ORDER_RECOMPUTE withdrawal."""
        with self.vault.write_tx() as conn:
            batch = self._fetch_batch(conn, inquiry_id)
            if str(batch["order_status"]) != ORDER_RECOMPUTE_REQUIRED:
                raise InquiryStateError(
                    f"Inquiry {inquiry_id} in status {batch['order_status']} does not require recompute"
                )
            conn.execute(
                """
                UPDATE inquiry_batches
                SET order_status = ?, merge_seq = merge_seq + 1, merged_at_utc = ?
                WHERE inquiry_id = ?
                """,
                (ORDER_MERGED, _utc_now(), inquiry_id),
            )
        return "RECOMPUTED"

    # ------------------------------------------------------------------
    # receipt assembly
    # ------------------------------------------------------------------
    def build_receipt(self, inquiry_id: str, last_event: str = "") -> InquiryReceipt:
        with self.vault.read_conn() as conn:
            batch = self._fetch_batch(conn, inquiry_id)
            rows = conn.execute(
                "SELECT * FROM inquiry_lines WHERE inquiry_id = ? ORDER BY line_seq ASC",
                (inquiry_id,),
            ).fetchall()
            count_row = conn.execute(
                "SELECT COUNT(*) AS c FROM inquiry_withdrawals WHERE inquiry_id = ?",
                (inquiry_id,),
            ).fetchone()

        order_status = str(batch["order_status"])
        merge_policy = str(batch["merge_policy"])
        line_entries: list[InquiryLineReceipt] = []
        releasable: list[str] = []
        withdrawn: list[str] = []
        for row in rows:
            invalidated = bool(row["invalidated"])
            # 撤回的行不得进入可放行清单；整单退回重算期间全部行暂停放行
            is_releasable = (
                str(row["verify_status"]) == VERIFY_APPROVED
                and not invalidated
                and order_status != ORDER_RECOMPUTE_REQUIRED
            )
            marker = (
                json.loads(row["invalidation_marker_json"])
                if row["invalidation_marker_json"]
                else None
            )
            if invalidated:
                withdrawn.append(str(row["line_id"]))
            if is_releasable:
                releasable.append(str(row["line_id"]))
            line_entries.append(
                InquiryLineReceipt(
                    line_id=str(row["line_id"]),
                    query_text=str(row["query_text"]),
                    rewrite_status=str(row["rewrite_status"]),
                    verify_status=str(row["verify_status"]),
                    invalidated=invalidated,
                    invalidation_marker=marker,
                    conclusion_preserved=row["conclusion_json"] is not None,
                    late_result_after_withdrawal=bool(row["late_result_after_withdrawal"]),
                    releasable=is_releasable,
                )
            )

        return InquiryReceipt(
            inquiry_id=str(batch["inquiry_id"]),
            edition_id=int(batch["edition_id"]),
            config_hash=str(batch["config_hash"]),
            merge_policy=merge_policy,
            policy_statement=policy_statement_for(merge_policy),
            order_status=order_status,
            merge_seq=int(batch["merge_seq"]),
            lines=tuple(line_entries),
            releasable_line_ids=tuple(releasable),
            withdrawn_line_ids=tuple(withdrawn),
            withdrawal_count=int(count_row["c"]),
            last_event=last_event,
            recorded_at_utc=_utc_now(),
        )

    def recent_receipts(self, limit: int = 20) -> list[InquiryReceipt]:
        with self.vault.read_conn() as conn:
            rows = conn.execute(
                "SELECT inquiry_id FROM inquiry_batches ORDER BY rowid DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [self.build_receipt(str(row["inquiry_id"])) for row in rows]

    def export_snapshot(self, path: str | Path | None = None) -> Path | None:
        target = Path(path) if path else self.snapshot_path
        if target is None:
            return None
        payload = {
            "recent_inquiries": [r.as_dict() for r in self.recent_receipts(limit=20)],
            "exported_at_utc": _utc_now(),
        }
        return atomic_write_json(target, payload)

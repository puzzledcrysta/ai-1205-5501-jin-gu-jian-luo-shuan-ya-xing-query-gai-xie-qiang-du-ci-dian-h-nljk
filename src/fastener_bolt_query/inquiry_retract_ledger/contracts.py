from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

# 行级改写状态：改写结果是否已返回
REWRITE_PENDING = "PENDING"
REWRITE_RETURNED = "RETURNED"
REWRITE_STATUSES = (REWRITE_PENDING, REWRITE_RETURNED)

# 行级核对状态：核对结论（放行/拦截）是否已返回
VERIFY_PENDING = "PENDING"
VERIFY_APPROVED = "APPROVED"
VERIFY_REJECTED = "REJECTED"
VERIFY_STATUSES = (VERIFY_PENDING, VERIFY_APPROVED, VERIFY_REJECTED)

# 整单状态
ORDER_OPEN = "OPEN"
ORDER_MERGED = "MERGED"
ORDER_RECOMPUTE_REQUIRED = "RECOMPUTE_REQUIRED"
ORDER_STATUSES = (ORDER_OPEN, ORDER_MERGED, ORDER_RECOMPUTE_REQUIRED)

# 整单撤回口径：撤回到达时结论已并入整单的处理策略
MERGE_POLICY_PARTIAL_RETRACT = "PARTIAL_RETRACT"
MERGE_POLICY_WHOLE_ORDER_RECOMPUTE = "WHOLE_ORDER_RECOMPUTE"
MERGE_POLICIES = (MERGE_POLICY_PARTIAL_RETRACT, MERGE_POLICY_WHOLE_ORDER_RECOMPUTE)

POLICY_STATEMENTS = {
    MERGE_POLICY_PARTIAL_RETRACT: (
        "口径=PARTIAL_RETRACT：撤回到达时结论已并入整单的，保留已完成行、只收回撤回行；"
        "撤回行已写入的结论原样保留并追加失效标记，永不进入可放行清单。"
    ),
    MERGE_POLICY_WHOLE_ORDER_RECOMPUTE: (
        "口径=WHOLE_ORDER_RECOMPUTE：撤回到达时结论已并入整单的，整单一起退回重算，"
        "全部行暂停放行直至重算完成；撤回行永久排除，重算后仍不得放行。"
    ),
}


def policy_statement_for(merge_policy: str) -> str:
    if merge_policy not in POLICY_STATEMENTS:
        raise ValueError(f"Unknown merge_policy: {merge_policy}")
    return POLICY_STATEMENTS[merge_policy]


@dataclass(frozen=True)
class InquiryLineSpec:
    line_id: str
    query_text: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class InquiryLineReceipt:
    """Per-line rewrite/verify status as reported on the inquiry receipt (回执逐行状态)."""

    line_id: str
    query_text: str
    rewrite_status: str
    verify_status: str
    invalidated: bool
    invalidation_marker: dict[str, Any] | None
    conclusion_preserved: bool
    late_result_after_withdrawal: bool
    releasable: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class InquiryReceipt:
    """Whole-inquiry receipt echoing the locked edition and the merge policy statement (口径)."""

    inquiry_id: str
    edition_id: int
    config_hash: str
    merge_policy: str
    policy_statement: str
    order_status: str
    merge_seq: int
    lines: tuple[InquiryLineReceipt, ...]
    releasable_line_ids: tuple[str, ...]
    withdrawn_line_ids: tuple[str, ...]
    withdrawal_count: int
    last_event: str
    recorded_at_utc: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "inquiry_id": self.inquiry_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "merge_policy": self.merge_policy,
            "policy_statement": self.policy_statement,
            "order_status": self.order_status,
            "merge_seq": self.merge_seq,
            "lines": [line.as_dict() for line in self.lines],
            "releasable_line_ids": list(self.releasable_line_ids),
            "withdrawn_line_ids": list(self.withdrawn_line_ids),
            "withdrawal_count": self.withdrawal_count,
            "last_event": self.last_event,
            "recorded_at_utc": self.recorded_at_utc,
        }

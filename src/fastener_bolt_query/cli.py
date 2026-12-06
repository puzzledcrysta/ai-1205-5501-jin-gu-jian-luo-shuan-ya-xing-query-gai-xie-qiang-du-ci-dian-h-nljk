from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import FastenerBoltPipeline, load_sample_catalog
from .core import StaleDictionaryRevisionError
from .inquiry_retract_ledger import (
    MERGE_POLICY_WHOLE_ORDER_RECOMPUTE,
    InquiryLineSpec,
)


def _run_demo(db_path: str | None) -> dict[str, Any]:
    root_dir = Path(__file__).resolve().parents[2]
    queries = json.loads((root_dir / "sample_data" / "procurement_queries.json").read_text(encoding="utf-8"))
    catalog = load_sample_catalog(root_dir / "sample_data" / "fastener_catalog_skus.json")

    with tempfile.TemporaryDirectory() as tmp:
        target_db = Path(db_path) if db_path else Path(tmp) / "bolt_demo.db"
        pipe = FastenerBoltPipeline(target_db, snapshot_dir=target_db.parent)
        first_edition = pipe.dict_deploy.active_edition()

        results = [
            pipe.process_query(
                raw_query=q["raw_query"],
                candidates=catalog,
                requested_torque_nm=q.get("requested_torque_nm"),
                check_time_utc=q.get("query_time_utc", "2026-12-05T10:00:00Z"),
            )
            for q in queries
        ]

        # Deploy an updated dictionary edition and verify downstream cache invalidation
        updated_edges = [edge.as_dict() for edge in first_edition.synonym_edges] + [
            {"src": "M12x1.75-10.9", "dst": "GB/T5783 M12x1.75 10.9", "grade": "10.9", "cost": 0.06}
        ]
        deploy_res = pipe.dict_deploy.deploy_edition(
            expected_version=first_edition.edition_id,
            edition_tag="ed-2026.12-r2",
            min_allowed_grade="8.8",
            synonym_edges=updated_edges,
            recall_windows=[r.as_dict() for r in first_edition.recall_windows],
        )
        post_deploy = pipe.process_query(
            raw_query=queries[0]["raw_query"],
            candidates=catalog,
            requested_torque_nm=queries[0]["requested_torque_nm"],
            check_time_utc=queries[0]["query_time_utc"],
        )
        return {
            "mode": "demo",
            "initial_edition_id": first_edition.edition_id,
            "initial_config_hash": first_edition.config_hash,
            "deployed_edition_id": deploy_res.edition.edition_id,
            "deployed_config_hash": deploy_res.edition.config_hash,
            "notified_consumers": list(deploy_res.notified_consumers),
            "query_results": results,
            "post_deploy_result": post_deploy,
            "summary": pipe.trace_log.edition_summary().as_dict(),
        }


def _run_degraded(db_path: str | None) -> dict[str, Any]:
    root_dir = Path(__file__).resolve().parents[2]
    dirty_cases = json.loads((root_dir / "sample_data" / "dirty_bolt_edge_cases.json").read_text(encoding="utf-8"))
    catalog = load_sample_catalog(root_dir / "sample_data" / "fastener_catalog_skus.json")

    with tempfile.TemporaryDirectory() as tmp:
        target_db = Path(db_path) if db_path else Path(tmp) / "bolt_degraded.db"
        pipe = FastenerBoltPipeline(target_db, snapshot_dir=target_db.parent)
        active = pipe.dict_deploy.active_edition()

        case_outputs = []
        for item in dirty_cases["dirty_queries"]:
            case_outputs.append(
                {
                    "case_name": item["case_name"],
                    "outcome": pipe.process_query(
                        raw_query=item["raw_query"],
                        candidates=catalog,
                        check_time_utc="2026-12-05T12:00:00Z",
                    ),
                }
            )

        stale_conflict = False
        try:
            pipe.dict_deploy.deploy_edition(
                expected_version=active.edition_id + 99,
                edition_tag="stale-attempt",
                min_allowed_grade="8.8",
                synonym_edges=[],
                recall_windows=[],
            )
        except StaleDictionaryRevisionError as exc:
            stale_conflict = True
            conflict_msg = str(exc)
        else:
            conflict_msg = ""

        return {
            "mode": "degraded",
            "dirty_case_outputs": case_outputs,
            "stale_version_rejected": stale_conflict,
            "conflict_detail": conflict_msg,
        }


def _run_inquiry_demo(db_path: str | None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        target_db = Path(db_path) if db_path else Path(tmp) / "bolt_inquiry.db"
        pipe = FastenerBoltPipeline(target_db, snapshot_dir=target_db.parent)
        svc = pipe.inquiry_ledger

        # 采购提交三行规格询价（整单锁定当前词典版本，默认 PARTIAL_RETRACT 口径）
        partial = svc.submit_inquiry(
            lines=[
                InquiryLineSpec("L1", "M12x1.75 10.9 达克罗"),
                InquiryLineSpec("L2", 'UNC 1/2"-13 A490'),
                InquiryLineSpec("L3", "M10x1.25 8.8 电镀锌"),
            ]
        )
        iid = partial.inquiry_id
        svc.record_rewrite(iid, "L1", {"seed_term": "M12x1.75-10.9", "branches": 3})
        svc.record_verification(iid, "L1", approved=True, verify_payload={"top_sku_id": "BOLT-M12-109-ISO4017"})
        svc.record_rewrite(iid, "L2", {"seed_term": "UNC 1/2-13 A490", "branches": 2})
        # 撤回与核对竞态：L2 核对未返回即被撤走；同一撤回重试不重复作废或累计
        svc.withdraw_line(iid, "L2", withdrawal_id="WD-L2-001", reason="采购取消该行")
        duplicate = svc.withdraw_line(iid, "L2", withdrawal_id="WD-L2-001", reason="采购取消该行")
        # L2 迟到的核对结果仍原样落账，但行保持失效、不得放行
        svc.record_verification(iid, "L2", approved=True, verify_payload={"top_sku_id": "BOLT-UNC-12-A490"})
        svc.record_rewrite(iid, "L3", {"seed_term": "M10x1.25-8.8", "branches": 2})
        svc.record_verification(iid, "L3", approved=False, verify_payload={"reason": "ZINC_12_9_HYDROGEN_RISK"})
        merged = svc.merge_order(iid)

        # 整单口径对照：WHOLE_ORDER_RECOMPUTE 下撤回到达时已并入整单 → 整单退回重算
        whole = svc.submit_inquiry(
            lines=[
                InquiryLineSpec("W1", "M12x1.75 10.9 达克罗"),
                InquiryLineSpec("W2", "M8x1.25 10.9 发黑"),
            ],
            merge_policy=MERGE_POLICY_WHOLE_ORDER_RECOMPUTE,
        )
        wid = whole.inquiry_id
        svc.record_verification(wid, "W1", approved=True, verify_payload={"top_sku_id": "BOLT-M12-109-ISO4017"})
        svc.record_verification(wid, "W2", approved=True, verify_payload={"top_sku_id": "BOLT-M8-109-BLK"})
        svc.merge_order(wid)
        recalled = svc.withdraw_line(wid, "W2", withdrawal_id="WD-W2-001", reason="供应商批次召回")
        recomputed = svc.recompute_order(wid)

        return {
            "mode": "inquiry",
            "partial_retract": {
                "inquiry_id": iid,
                "duplicate_withdrawal_event": duplicate.last_event,
                "duplicate_withdrawal_count": duplicate.withdrawal_count,
                "merged_receipt": merged.as_dict(),
            },
            "whole_order_recompute": {
                "inquiry_id": wid,
                "recalled_receipt": recalled.as_dict(),
                "recomputed_receipt": recomputed.as_dict(),
            },
        }


def _run_lex(query_text: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        pipe = FastenerBoltPipeline(Path(tmp) / "bolt_lex.db")
        return pipe.lexer.tokenize(query_text).as_dict()


def _run_deploy_dict(db_path: str, expected_version: int, edition_tag: str, min_grade: str) -> dict[str, Any]:
    pipe = FastenerBoltPipeline(db_path)
    active = pipe.dict_deploy.active_edition()
    res = pipe.dict_deploy.deploy_edition(
        expected_version=expected_version,
        edition_tag=edition_tag,
        min_allowed_grade=min_grade,
        synonym_edges=[e.as_dict() for e in active.synonym_edges],
        recall_windows=[r.as_dict() for r in active.recall_windows],
    )
    return res.as_dict()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fastener_bolt_query", description="Fastener bolt query CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run standard fastener rewrite and edition deploy demo")
    p_demo.add_argument("--db-path", default=None)

    p_deg = sub.add_parser("degraded", help="Run dirty query, downgrade block, and stale lock demo")
    p_deg.add_argument("--db-path", default=None)

    p_inq = sub.add_parser("inquiry", help="Run multi-line inquiry withdrawal race demo")
    p_inq.add_argument("--db-path", default=None)

    p_lex = sub.add_parser("lex", help="Tokenize fastener specification query with byte offsets")
    p_lex.add_argument("--query", required=True)

    p_dep = sub.add_parser("deploy-dict", help="Deploy new fastener strength dictionary edition")
    p_dep.add_argument("--db-path", required=True)
    p_dep.add_argument("--expected-version", type=int, required=True)
    p_dep.add_argument("--edition-tag", required=True)
    p_dep.add_argument("--min-grade", default="8.8")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        output = _run_demo(args.db_path)
    elif args.command == "degraded":
        output = _run_degraded(args.db_path)
    elif args.command == "inquiry":
        output = _run_inquiry_demo(args.db_path)
    elif args.command == "lex":
        output = _run_lex(args.query)
    elif args.command == "deploy-dict":
        output = _run_deploy_dict(args.db_path, args.expected_version, args.edition_tag, args.min_grade)
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

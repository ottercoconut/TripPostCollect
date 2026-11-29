"""#251：微博 show 返回 ok=0 的目标算不可得，不计候选失败，不再重试。"""

from __future__ import annotations

import argparse
import sys
from importlib import import_module
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from trippostcollect.application.repair import (  # noqa: E402
    WEIBO_UNAVAILABLE_CODES,
    post_repair_pagination_evidence,
)
from trippostcollect.platforms.weibo.detail_page import (  # noqa: E402
    DETAIL_NOT_FOUND,
    DETAIL_SHOW_UNAVAILABLE,
)

repair = import_module("repair_post_details")


def test_code_sets_agree() -> None:
    assert WEIBO_UNAVAILABLE_CODES == {DETAIL_SHOW_UNAVAILABLE, DETAIL_NOT_FOUND}


def test_ok0_target_is_listed_unavailable_not_failed() -> None:
    evidence = post_repair_pagination_evidence(
        [{"platform_post_id": "101"}, {"platform_post_id": "102"}],
        platform="weibo",
        successful_identities={"weibo:id:101"},
        target_outcomes=[{
            "platform_post_id": "102",
            "error_code": DETAIL_SHOW_UNAVAILABLE,
            "evidence_source": "weibo_detail",
            "attempts": 1,
            "retryable": False,
        }],
    )
    assert evidence["skipped_candidate_count"] == 0
    assert evidence["unavailable_candidate_ids"] == ["102"]


def test_show_missing_stays_a_candidate_failure() -> None:
    evidence = post_repair_pagination_evidence(
        [{"platform_post_id": "102"}],
        platform="weibo",
        successful_identities=set(),
        target_outcomes=[{
            "platform_post_id": "102",
            "error_code": "detail_show_missing",
            "evidence_source": "weibo_detail",
            "attempts": 1,
            "retryable": True,
        }],
    )
    assert evidence["skipped_candidate_count"] == 1
    assert "unavailable_candidate_ids" not in evidence


def test_weibo_and_every_zhihu_mode_track_unavailable() -> None:
    assert repair.tracks_unavailable(argparse.Namespace(platform="weibo", admit_seen=False))
    assert repair.tracks_unavailable(argparse.Namespace(platform="zhihu", admit_seen=True))
    # #254：知乎默认修复与全量刷新也单列不可得。
    assert repair.tracks_unavailable(argparse.Namespace(platform="zhihu", admit_seen=False))
    assert not repair.tracks_unavailable(argparse.Namespace(platform="douyin", admit_seen=False))


def test_refresh_results_mark_unavailable_rows() -> None:
    targets = [
        {"platform_post_id": "101", "web_post_id": 1},
        {"platform_post_id": "102", "web_post_id": 2},
        {"platform_post_id": "103", "web_post_id": 3},
    ]
    results = repair.build_target_results(
        targets=targets,
        rejected=[],
        statuses={"101": {"recovered": True}},
        candidate_failures=[{"platform_post_id": "103", "error_code": "missing_content_image"}],
        executed=True,
        unavailable_ids={"102"},
    )
    assert [(item["platform_post_id"], item["outcome"]) for item in results] == [
        ("101", "refreshed"),
        ("102", "unavailable"),
        ("103", "candidate_failed"),
    ]

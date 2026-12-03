"""结构化抓取的分页与来源耗尽。"""

from __future__ import annotations

import json
import sqlite3
import sys
from importlib import import_module
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

mediacrawler_crawl = import_module("mediacrawler_crawl")


def write_state(path: Path, events: list[dict]) -> None:
    path.write_text(json.dumps({"events": events}), encoding="utf-8")


def test_weibo_page_audit_is_projected_only_when_the_event_has_the_keys(tmp_path: Path) -> None:
    """#219：微博停止事件与批次投影带分页审计；其他平台事件不带这些键时投影不变。"""

    weibo_path = tmp_path / "weibo.json"
    douyin_path = tmp_path / "douyin.json"
    write_state(
        weibo_path,
        [
            {
                "type": "adaptive_batch_completed",
                "details": {
                    "platform": "weibo",
                    "batch_no": 1,
                    "source_page": 2,
                    "source_page_info": "共50页/500条",
                    "source_max_page": 50,
                    "page_cap_reached": True,
                },
            },
            {
                "type": "adaptive_search_stopped",
                "details": {
                    "platform": "weibo",
                    "stop_reason": "source_exhausted",
                    "stop_detail": "next_disabled",
                    "source_page": 2,
                    "source_page_info": "",
                    "source_max_page": 2,
                    "page_cap_reached": False,
                    "secret_url": "https://weibo.com/should-not-project",
                },
            },
        ],
    )
    write_state(
        douyin_path,
        [
            {
                "type": "adaptive_batch_completed",
                "details": {
                    "platform": "douyin",
                    "batch_no": 1,
                    "candidate_count": 3,
                    "source_page": 1,
                    "batch_complete": True,
                },
            },
            {
                "type": "adaptive_search_stopped",
                "details": {
                    "platform": "douyin",
                    "stop_reason": "source_exhausted",
                    "stop_detail": "has_more_false",
                    "source_page": 1,
                    "source_offset": 0,
                    "candidate_count": 3,
                },
            },
        ],
    )

    weibo = mediacrawler_crawl.load_pagination_evidence(weibo_path)
    douyin = mediacrawler_crawl.load_pagination_evidence(douyin_path)

    assert weibo["stop_event"]["source_page_info"] == ""
    assert weibo["stop_event"]["source_max_page"] == 2
    assert weibo["stop_event"]["page_cap_reached"] is False
    assert weibo["stop_event"]["stop_detail"] == "next_disabled"
    assert "secret_url" not in weibo["stop_event"]
    assert weibo["batches"][0]["source_page_info"] == "共50页/500条"
    assert weibo["batches"][0]["source_max_page"] == 50
    assert weibo["batches"][0]["page_cap_reached"] is True
    assert set(douyin["stop_event"]) == {
        "platform",
        "stop_reason",
        "stop_detail",
        "source_page",
        "source_offset",
        "candidate_count",
    }
    assert set(douyin["batches"][0]) == {
        "platform",
        "batch_no",
        "candidate_count",
        "source_page",
        "batch_complete",
    }


def test_login_runtime_terminal_is_preserved_without_pagination(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    terminal = {
        "phase": "login",
        "failure_type": "sms_verification_terminal",
        "stop_reason": "runtime_failed",
        "stop_detail": "xhs_sms_verification_parameter_error",
        "checkpoint_kind": "sms_verification",
        "manual_progress_observed": True,
        "matched_markers": ["Parameter error"],
        "retryable": False,
    }
    write_state(
        state_path,
        [{"type": "xhs_runtime_terminal", "details": terminal}],
    )

    evidence = mediacrawler_crawl.load_pagination_evidence(state_path)

    assert evidence["available"] is False
    assert evidence["stop_event"] is None
    assert evidence["runtime_terminal"] == terminal
    assert mediacrawler_crawl.runtime_blocker_from_terminal_event(terminal) == {
        "platform": "xhs",
        "status": "blocked",
        "failure_type": "sms_verification_terminal",
        "stop_reason": "runtime_failed",
        "reason": "xhs_sms_verification_parameter_error",
        "retryable": False,
        "source": "xhs_runtime_terminal",
    }


def test_unknown_login_runtime_code_keeps_structured_detail() -> None:
    terminal = {
        "phase": "login",
        "failure_type": "login_runtime_error",
        "stop_reason": "runtime_failed",
        "stop_detail": "xhs_future_login_terminal",
        "retryable": False,
    }

    assert mediacrawler_crawl.runtime_blocker_from_terminal_event(terminal) == {
        "platform": "xhs",
        "status": "blocked",
        "failure_type": "login_runtime_error",
        "stop_reason": "runtime_failed",
        "reason": "xhs_future_login_terminal",
        "retryable": False,
        "source": "xhs_runtime_terminal",
    }


def test_runtime_failed_pagination_event_recovers_precise_blocker() -> None:
    evidence = {
        "available": True,
        "stopped": True,
        "stop_reason": "runtime_failed",
        "stop_detail": "xhs_sms_verification_daily_limit",
        "stop_event": {
            "type": "adaptive_search_stopped",
            "platform": "xhs",
            "stop_reason": "runtime_failed",
            "stop_detail": "xhs_sms_verification_daily_limit",
        },
    }

    assert mediacrawler_crawl.runtime_blocker_from_pagination_evidence(
        evidence,
        ["xhs"],
    ) == {
        "platform": "xhs",
        "status": "blocked",
        "failure_type": "sms_verification_terminal",
        "stop_reason": "runtime_failed",
        "reason": "xhs_sms_verification_daily_limit",
        "retryable": False,
        "source": "adaptive_search_stopped",
    }


def bilibili_record(post_id: str) -> dict:
    return {
        "content_id": post_id,
        "content_type": "article",
        "title": f"title-{post_id}",
        "desc": "body",
        "content_text": "青岛 detail body",
        "content_detail_status": "detail_observed",
        "content_detail_source": "article_view_api",
        "content_images_detail_status": "detail_observed",
        "pub_time": "2026-07-13 12:00:00",
        "user_id": "author-1",
        "nickname": "author",
        "image_urls": [f"https://example.test/{post_id}-1.jpg"],
        "followers_count": 100,
        "followers_observed": True,
        "author_followers_source": "relation_stat",
        "liked_count": 1,
        "comment_count": 2,
        "view_count": 3,
    }


def test_irrelevant_structural_record_is_selected_but_not_counted_relevant(
    tmp_path: Path,
) -> None:
    record = bilibili_record("irrelevant")
    record["title"] = "普通标题"
    record["content_text"] = "普通正文"
    record["source_keyword"] = "青岛旅游"
    jsonl_path = tmp_path / "bili" / "jsonl" / "search_contents_2026-08-26.jsonl"
    jsonl_path.parent.mkdir(parents=True)
    jsonl_path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    validation, selected = mediacrawler_crawl.collect_formal_records(
        {
            "keyword": "回退关键词",
            "records": [{"output": {"jsonl_files": [str(jsonl_path)]}}],
        },
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence={
            "stopped": True,
            "stop_reason": "source_exhausted",
            "stop_detail": "empty_page",
            "candidate_count": 1,
            "candidate_identities": ["irrelevant"],
        },
    )

    assert len(selected) == 1
    assert selected[0]["topic_relevant"] is False
    assert validation["valid_new_count"] == 0
    assert validation["topic_irrelevant_new_count"] == 1
    assert validation["source_exhausted_met"] is True
    assert validation["completion_met"] is True


def test_bilibili_final_title_alone_marks_record_relevant(tmp_path: Path) -> None:
    record = bilibili_record("title-relevant")
    record["title"] = "青岛老城散步"
    record["content_text"] = "普通但结构完整的正文"
    record["source_keyword"] = "别的检索词"
    jsonl_path = tmp_path / "bili" / "jsonl" / "search_contents_2026-08-26.jsonl"
    jsonl_path.parent.mkdir(parents=True)
    jsonl_path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    validation, selected = mediacrawler_crawl.collect_formal_records(
        {
            "keyword": "回退关键词",
            "records": [{"output": {"jsonl_files": [str(jsonl_path)]}}],
        },
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence={
            "stopped": True,
            "stop_reason": "source_exhausted",
            "candidate_count": 1,
            "candidate_identities": ["title-relevant"],
        },
    )

    assert len(selected) == 1
    assert selected[0]["topic_relevant"] is True
    assert validation["valid_new_count"] == 1
    assert validation["topic_relevant_new_count"] == 1
    assert validation["source_exhausted_met"] is True
    assert validation["completion_met"] is True


def test_import_reports_related_and_unrelated_atomic_counts(tmp_path: Path) -> None:
    relevant = bilibili_record("relevant-import")
    irrelevant = bilibili_record("irrelevant-import")
    irrelevant["title"] = "普通标题"
    irrelevant["content_text"] = "普通正文"
    irrelevant["source_keyword"] = "青岛旅游"
    result = mediacrawler_crawl.import_valid_records(
        {
            "captured_at": "2026-08-26T00:00:00+08:00",
            "keyword": "青岛旅游",
            "batch_dir": str(tmp_path),
        },
        [
            {"platform": "bilibili", "record": relevant},
            {"platform": "bilibili", "record": irrelevant},
        ],
        tmp_path / "posts.sqlite",
    )

    assert result["inserted_rows"] == 2
    assert result["topic_relevant_inserted_rows"] == 1
    assert result["topic_irrelevant_inserted_rows"] == 1
    with sqlite3.connect(tmp_path / "posts.sqlite") as conn:
        assert conn.execute(
            "SELECT GROUP_CONCAT(topic_relevant, '') FROM web_posts ORDER BY platform_post_id"
        ).fetchone()[0] in {"01", "10"}


def test_unfinished_pagination_is_not_reported_as_source_exhausted(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    write_state(
        state_path,
        [
            {
                "type": "adaptive_batch_completed",
                "details": {
                    "platform": "xhs",
                    "batch_no": 1,
                    "candidate_count": 20,
                    "valid_new_count": 11,
                    "source_page": 1,
                    "source_has_more": True,
                    "raw_batch_count": 20,
                    "stop_reason": "continue",
                },
            }
        ],
    )

    evidence = mediacrawler_crawl.load_pagination_evidence(state_path)
    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": []},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=evidence,
    )

    assert evidence["batch_count"] == 1
    assert evidence["stopped"] is False
    assert validation["candidate_count"] == 20
    assert validation["stop_reason"] == "runtime_failed"


def test_skipped_image_candidate_does_not_block_source_exhaustion_completion(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    write_state(
        state_path,
        [
            {
                "type": "adaptive_search_stopped",
                "details": {
                    "platform": "xhs",
                    "candidate_count": 1,
                    "valid_new_count": 0,
                    "stop_reason": "source_exhausted",
                    "stop_detail": "empty_page",
                    "resume_page": 3,
                    "resume_cursor": "search-id",
                    "source_has_more": False,
                    "batch_complete": True,
                    "skipped_candidate_count": 1,
                    "skipped_candidate_failures": [
                        {
                            "identity": "note-1",
                            "failure_scope": "image",
                            "error_code": "image_download_retryable",
                            "attempts": 3,
                        }
                    ],
                    "candidate_identities": ["note-1"],
                },
            }
        ],
    )

    evidence = mediacrawler_crawl.load_pagination_evidence(state_path)
    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": []},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=evidence,
    )

    assert validation["source_exhausted_met"] is True
    assert validation["completion_met"] is True
    assert validation["stop_reason"] == "source_exhausted"
    assert evidence["stop_event"]["skipped_candidate_count"] == 1


def test_exhaustion_event_accepts_recorded_skipped_candidate(
    tmp_path: Path,
) -> None:
    pagination = {
        "stopped": True,
        "stop_reason": "source_exhausted",
        "stop_detail": "empty_page",
        "candidate_count": 1,
        "stop_event": {
            "platform": "bilibili",
            "stop_reason": "source_exhausted",
            "stop_detail": "empty_page",
            "source_page": 2,
            "raw_batch_count": 0,
            "skipped_candidate_count": 1,
            "skipped_candidate_failures": [
                {
                    "identity": "article-1",
                    "failure_scope": "image",
                    "error_code": "image_download_retryable",
                    "attempts": 3,
                }
            ],
        },
    }

    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": []},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=pagination,
    )

    assert validation["skipped_candidate_count"] == 1
    assert validation["source_exhausted_met"] is True
    assert validation["completion_met"] is True
    assert validation["stop_reason"] == "source_exhausted"


def test_skipped_candidate_failures_are_reflected_in_materialization_summary() -> None:
    materialization = {
        "retryable_failures": 0,
        "terminal_failures": 0,
        "complete": True,
    }
    pagination = {
        "stop_event": {
            "skipped_candidate_count": 3,
            "skipped_candidate_failures": [
                {
                    "identity": "retryable",
                    "failure_scope": "image",
                    "error_code": "image_download_retryable",
                    "retryable": True,
                    "attempts": 3,
                },
                {
                    "identity": "terminal",
                    "failure_scope": "image",
                    "error_code": "image_source_unavailable",
                    "retryable": False,
                    "attempts": 1,
                },
                {
                    "identity": "detail",
                    "failure_scope": "post",
                    "error_code": "detail_request_failed",
                    "retryable": True,
                    "attempts": 3,
                },
            ],
        }
    }

    summary = mediacrawler_crawl.attach_skipped_candidate_evidence(
        materialization,
        pagination,
    )

    assert summary["complete"] is True
    assert summary["skipped_candidate_count"] == 3
    assert summary["retryable_failures"] == 1
    assert summary["terminal_failures"] == 1
    assert len(summary["skipped_candidate_failures"]) == 3


def test_incomplete_run_keeps_latest_safe_batch_after_candidate_skip(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    write_state(
        state_path,
        [
            {
                "type": "candidate_skipped",
                "details": {
                    "platform": "weibo",
                    "identity": "failed-post",
                    "failure_scope": "image",
                    "detail": "image_download_failed",
                    "error_code": "image_source_unavailable",
                    "retryable": False,
                    "attempts": 1,
                    "source_index": 1,
                    "source_page": 10,
                    "discovery_phase": "frontier",
                },
            },
            {
                "type": "adaptive_batch_completed",
                "details": {
                    "platform": "weibo",
                    "candidate_count": 10,
                    "valid_new_count": 5,
                    "source_page": 10,
                    "resume_page": 11,
                    "batch_complete": True,
                    "stop_reason": "continue",
                    "candidate_identities": ["failed-post", "success-10"],
                },
            },
            {
                "type": "adaptive_batch_completed",
                "details": {
                    "platform": "weibo",
                    "candidate_count": 20,
                    "valid_new_count": 9,
                    "source_page": 11,
                    "resume_page": 12,
                    "batch_complete": True,
                    "stop_reason": "continue",
                    "candidate_identities": [
                        "failed-post",
                        "success-10",
                        "success-11",
                    ],
                },
            },
        ],
    )

    evidence = mediacrawler_crawl.load_pagination_evidence(state_path)
    checkpoint_event = mediacrawler_crawl.effective_discovery_checkpoint_event(
        evidence
    )
    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": []},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=evidence,
    )

    assert evidence["stopped"] is False
    assert evidence["skipped_candidate_count"] == 1
    assert evidence["skipped_candidate_failures"][0]["identity"] == "failed-post"
    assert checkpoint_event is not None
    assert checkpoint_event["resume_page"] == 12
    assert checkpoint_event["batch_complete"] is True
    assert checkpoint_event["stop_reason"] == "continue"
    assert validation["pagination_incomplete"] is True
    assert validation["skipped_candidate_count"] == 1
    assert validation["stop_reason"] == "runtime_failed"
    assert validation["completion_met"] is False


def test_valid_records_without_stop_event_never_complete_discovery(
    tmp_path: Path,
) -> None:
    jsonl_path = tmp_path / "bili" / "jsonl" / "search_contents_2026-07-13.jsonl"
    jsonl_path.parent.mkdir(parents=True)
    jsonl_path.write_text(
        json.dumps(bilibili_record("new")) + "\n",
        encoding="utf-8",
    )
    pagination = {
        "available": True,
        "stopped": False,
        "candidate_count": 267,
        "batches": [
            {
                "candidate_count": 267,
                "valid_new_count": 208,
                "stop_reason": "continue",
                "source_page": 17,
                "source_has_more": True,
            }
        ],
    }

    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": [{"output": {"jsonl_files": [str(jsonl_path)]}}]},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=pagination,
    )

    assert validation["valid_new_count"] == 1
    assert "new_target_met" not in validation
    assert validation["source_exhausted_met"] is False
    assert validation["completion_met"] is False
    assert validation["stop_reason"] == "runtime_failed"


def test_runtime_failed_pagination_overrides_valid_records(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "bili" / "jsonl" / "search_contents_test.jsonl"
    jsonl_path.parent.mkdir(parents=True)
    jsonl_path.write_text(
        json.dumps(bilibili_record("new")) + "\n",
        encoding="utf-8",
    )
    pagination = {
        "available": True,
        "stopped": True,
        "stop_reason": "runtime_failed",
        "candidate_count": 1,
        "stop_event": {
            "platform": "bilibili",
            "stop_reason": "runtime_failed",
            "batch_complete": False,
            "candidate_count": 1,
            "valid_new_count": 1,
        },
    }

    validation, selected = mediacrawler_crawl.collect_formal_records(
        {"records": [{"output": {"jsonl_files": [str(jsonl_path)]}}]},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=pagination,
    )

    assert len(selected) == 1
    assert validation["valid_new_count"] == 1
    assert validation["pagination_runtime_blocked"] is True
    assert validation["completion_met"] is False
    assert validation["stop_reason"] == "runtime_failed"


def test_explicit_empty_page_proves_source_exhaustion(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    write_state(
        state_path,
        [
            {
                "type": "adaptive_search_stopped",
                "details": {
                    "platform": "douyin",
                    "candidate_count": 84,
                    "valid_new_count": 0,
                    "pages_fetched": 6,
                    "source_page": 7,
                    "source_has_more": False,
                    "raw_batch_count": 0,
                    "stop_reason": "source_exhausted",
                    "stop_detail": "empty_page",
                },
            }
        ],
    )

    evidence = mediacrawler_crawl.load_pagination_evidence(state_path)
    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": []},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=evidence,
    )

    assert evidence["stopped"] is True
    assert validation["candidate_count"] == 84
    assert validation["stop_reason"] == "source_exhausted"
    assert validation["stop_detail"] == "empty_page"


def test_unverified_douyin_first_page_empty_is_runtime_failure(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    write_state(
        state_path,
        [
            {
                "type": "adaptive_search_stopped",
                "details": {
                    "platform": "douyin",
                    "candidate_count": 0,
                    "valid_new_count": 0,
                    "pages_fetched": 1,
                    "source_page": 1,
                    "source_offset": 0,
                    "source_cursor": "",
                    "source_has_more": False,
                    "raw_batch_count": 0,
                    "stop_reason": "source_exhausted",
                    "stop_detail": "empty_page",
                },
            }
        ],
    )

    evidence = mediacrawler_crawl.load_pagination_evidence(state_path)
    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": []},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=evidence,
    )

    assert validation["source_exhausted_met"] is False
    assert validation["completion_met"] is False
    assert validation["stop_reason"] == "runtime_failed"
    assert validation["stop_detail"] == "unverified_empty_first_page"


def test_verified_douyin_first_page_empty_can_prove_exhaustion(tmp_path: Path) -> None:
    pagination = {
        "stopped": True,
        "stop_reason": "source_exhausted",
        "stop_detail": "verified_empty_first_page",
        "candidate_count": 0,
        "stop_event": {
            "platform": "douyin",
            "source_page": 1,
            "source_offset": 0,
            "source_cursor": "",
            "raw_batch_count": 0,
            "stop_reason": "source_exhausted",
            "stop_detail": "verified_empty_first_page",
        },
    }

    validation, _ = mediacrawler_crawl.collect_formal_records(
        {"records": []},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=pagination,
    )

    assert validation["source_exhausted_met"] is True
    assert validation["completion_met"] is True
    assert validation["stop_reason"] == "source_exhausted"
    assert validation["stop_detail"] == "verified_empty_first_page"


def test_source_exhausted_completion_keeps_all_discovered_records(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "bili" / "jsonl" / "search_contents_2026-07-13.jsonl"
    jsonl_path.parent.mkdir(parents=True)
    jsonl_path.write_text(
        "\n".join(
            json.dumps(record)
            for record in (bilibili_record("first"), bilibili_record("second"))
        )
        + "\n",
        encoding="utf-8",
    )
    pagination = {
        "stopped": True,
        "stop_reason": "source_exhausted",
        "stop_detail": "empty_page",
        "candidate_count": 2,
    }

    validation, selected = mediacrawler_crawl.collect_formal_records(
        {"records": [{"output": {"jsonl_files": [str(jsonl_path)]}}]},
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence=pagination,
    )

    assert len(selected) == 2
    assert validation["candidate_count"] == 2
    assert validation["source_exhausted_met"] is True
    assert validation["completion_met"] is True
    assert "quantity_limits_enforced" not in validation


def test_existing_valid_record_is_reported_as_update(tmp_path: Path) -> None:
    db_path = tmp_path / "posts.sqlite"
    existing = bilibili_record("existing")
    new = bilibili_record("new")
    import_summary = {
        "captured_at": "2026-07-13T12:00:00+08:00",
        "keyword": "青岛旅游",
        "batch_dir": str(tmp_path),
    }
    first_import = mediacrawler_crawl.import_valid_records(
        import_summary,
        [{"platform": "bilibili", "record": existing}],
        db_path,
    )
    assert first_import["inserted_rows"] == 1

    jsonl_path = tmp_path / "bili" / "jsonl" / "search_contents_2026-07-13.jsonl"
    jsonl_path.parent.mkdir(parents=True)
    jsonl_path.write_text(
        "\n".join(json.dumps(item) for item in (existing, new)) + "\n",
        encoding="utf-8",
    )
    summary = {"records": [{"output": {"jsonl_files": [str(jsonl_path)]}}]}

    validation, selected = mediacrawler_crawl.collect_formal_records(
        summary,
        db_path=db_path,
    )
    imported = mediacrawler_crawl.import_valid_records(import_summary, selected, db_path)

    assert validation["valid_new_count"] == 1
    assert validation["valid_existing_count"] == 1
    assert validation["valid_total_count"] == 2
    assert "new_target_met" not in validation
    assert imported["inserted_rows"] == 1
    assert imported["updated_rows"] == 1


def test_zhihu_missing_image_distinguishes_unobserved_detail() -> None:
    base = {
        "content_id": "answer-1",
        "content_type": "answer",
        "content_text": "正文",
        "content_url": "https://www.zhihu.com/question/1/answer/answer-1",
        "created_time": 1_700_000_000,
        "author_platform_id": "author-1",
        "user_nickname": "author",
        "followers_count": 10,
        "followers_observed": True,
        "author_followers_source": "search_author",
        "voteup_count": 1,
        "comment_count": 2,
        "image_list": [],
    }

    request_failed = mediacrawler_crawl.validate_formal_record(
        "zhihu",
        {**base, "content_detail_status": "request_failed"},
        set(),
    )
    observed_without_image = mediacrawler_crawl.validate_formal_record(
        "zhihu",
        {**base, "content_detail_status": "detail_observed"},
        set(),
    )

    assert "content_detail_unobserved" in request_failed["reasons"]
    assert "missing_content_image" not in request_failed["reasons"]
    assert "missing_content_image" in observed_without_image["reasons"]
    assert "content_detail_unobserved" not in observed_without_image["reasons"]


def test_load_zhihu_detail_urls_accepts_only_answer_and_article(tmp_path: Path) -> None:
    path = tmp_path / "zhihu-urls.json"
    path.write_text(
        json.dumps(
            [
                "https://www.zhihu.com/question/123/answer/456?utm_source=test",
                "https://zhuanlan.zhihu.com/p/789",
                "https://zhuanlan.zhihu.com/p/789",
            ]
        ),
        encoding="utf-8",
    )

    assert mediacrawler_crawl.load_zhihu_detail_urls(path) == [
        "https://www.zhihu.com/question/123/answer/456",
        "https://zhuanlan.zhihu.com/p/789",
    ]

    path.write_text(
        json.dumps(["https://www.zhihu.com/zvideo/123"]),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="unsupported Zhihu detail URL"):
        mediacrawler_crawl.load_zhihu_detail_urls(path)


def test_campaign_validation_keeps_all_cross_run_records(tmp_path: Path) -> None:
    first_path = tmp_path / "first" / "bili" / "jsonl" / "search_contents_1.jsonl"
    second_path = tmp_path / "second" / "bili" / "jsonl" / "search_contents_2.jsonl"
    first_path.parent.mkdir(parents=True)
    second_path.parent.mkdir(parents=True)
    first_path.write_text(
        "\n".join(json.dumps(bilibili_record(f"old-{index}")) for index in range(3)) + "\n",
        encoding="utf-8",
    )
    second_path.write_text(
        "\n".join(json.dumps(bilibili_record(f"new-{index}")) for index in range(3)) + "\n",
        encoding="utf-8",
    )

    validation, selected = mediacrawler_crawl.collect_formal_records(
        {
            "records": [
                {"output": {"jsonl_files": [str(first_path)]}},
                {"output": {"jsonl_files": [str(second_path)]}},
            ]
        },
        db_path=tmp_path / "missing.sqlite",
        pagination_evidence={"candidate_count": 3, "stopped": True},
    )

    assert validation["candidate_count"] == 6
    assert validation["run_candidate_count"] == 3
    assert "candidate_hard_limit" not in validation
    assert len(selected) == 6


def test_local_image_completeness_is_part_of_formal_record_selection(
    tmp_path: Path,
) -> None:
    jsonl_path = tmp_path / "bili" / "jsonl" / "search_contents_1.jsonl"
    jsonl_path.parent.mkdir(parents=True)
    record = bilibili_record("requires-local-image")
    jsonl_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    summary = {
        "records": [
            {
                "output": {
                    "jsonl_files": [str(jsonl_path)],
                    "image_manifest_paths": [],
                }
            }
        ]
    }

    validation, selected = mediacrawler_crawl.collect_formal_records(
        summary,
        db_path=tmp_path / "missing.sqlite",
        require_local_images=True,
        localized_identities=set(),
    )

    assert selected == []
    assert validation["local_images_required"] is True
    assert validation["local_images_complete"] is False
    assert validation["completion_met"] is False
    assert validation["invalid_reason_counts"] == {"local_images_incomplete": 1}


def test_xhs_exhaustion_stop_event_keeps_its_source_visit_for_the_visit_gate(tmp_path: Path) -> None:
    # #71：门禁 G2 经停止事件的 source_visit_id 回读目标会话末页；摘要白名单不得把它丢掉。
    state_path = tmp_path / "state.json"
    visit_id = "ab" * 16 + ":v000042"
    write_state(
        state_path,
        [
            {
                "type": "adaptive_search_stopped",
                "details": {
                    "platform": "xhs",
                    "source_page": 3,
                    "source_has_more": False,
                    "stop_reason": "source_exhausted",
                    "stop_detail": "has_more_false",
                    "discovery_phase": "full_scan",
                    "source_visit_id": visit_id,
                },
            }
        ],
    )

    evidence = mediacrawler_crawl.load_pagination_evidence(state_path)

    assert evidence["stop_event"]["source_visit_id"] == visit_id

"""可重试的候选失败不写入跨轮 seen（小红书装配 persist_retryable_skips=False）；通用平台默认行为不变。"""

from __future__ import annotations

import pytest

from trippostcollect.application.candidates import AdaptiveAccumulator


def _skip(accumulator: AdaptiveAccumulator, identity: str, **kwargs) -> None:
    accumulator.skip_candidate_failure(
        identity, failure_scope="post", detail="note_detail_not_observed", error_code="note_detail_not_observed",
        attempts=2, **kwargs,
    )


def test_retryable_failure_is_run_only_when_not_persisted():
    events = []
    accumulator = AdaptiveAccumulator.for_platform("xhs", existing_identities=set(), persist_retryable_skips=False)
    accumulator.event_sink = lambda kind, details: events.append((kind, details))
    accumulator.begin_batch()

    _skip(accumulator, "retry-me", retryable=True)
    _skip(accumulator, "final", retryable=False)

    assert accumulator.is_known("retry-me") and accumulator.is_known("final")
    assert accumulator.run_only_skipped_identities == {"retry-me"}
    assert accumulator.seen_candidate_identities == {"final"}
    assert accumulator.skipped_candidate_identities == {"final"}
    assert [details["identity"] for kind, details in events if kind == "candidate_skipped"] == ["retry-me", "final"]
    summary = accumulator.summary()
    assert summary["candidate_identities"] == ["final"]
    assert [item["identity"] for item in summary["skipped_candidate_failures"]] == ["retry-me", "final"]
    accumulator.finish_batch(batch_complete=True, discovery_phase="full_scan")
    (batch,) = [details for kind, details in events if kind == "adaptive_batch_completed"]
    assert batch["batch_candidate_identity_count"] == 1
    assert batch["candidate_identities"] == ["final"]


def test_image_retryable_default_follows_error_code_when_not_persisted():
    accumulator = AdaptiveAccumulator.for_platform("xhs", existing_identities=set(), persist_retryable_skips=False)

    accumulator.skip_candidate_failure(
        "image-temporary", failure_scope="image", detail="image_download_failed",
        error_code="image_download_retryable", attempts=3,
    )

    assert accumulator.run_only_skipped_identities == {"image-temporary"}
    assert "image-temporary" not in accumulator.seen_candidate_identities


@pytest.mark.parametrize("platform", ["bilibili", "weibo", "douyin", "zhihu"])
def test_general_platforms_keep_persisting_retryable_failures(platform):
    accumulator = AdaptiveAccumulator.for_platform(platform, existing_identities=set())

    _skip(accumulator, "retry-me", retryable=True)

    assert accumulator.persist_retryable_skips is True
    assert accumulator.run_only_skipped_identities == set()
    assert accumulator.seen_candidate_identities == {"retry-me"}
    assert accumulator.summary()["candidate_identities"] == ["retry-me"]


def test_exhaustion_stop_event_carries_source_visit_only_when_provided():
    accumulator = AdaptiveAccumulator.for_platform("bilibili", existing_identities=set())
    accumulator.mark_source_exhausted("has_more_false", source_page=3)
    assert "source_visit_id" not in accumulator.summary()

    gated = AdaptiveAccumulator.for_platform("xhs", existing_identities=set(), persist_retryable_skips=False)
    gated.mark_source_exhausted(
        "has_more_false", source_page=3, discovery_phase="full_scan", source_visit_id="ab" * 16 + ":v000042",
    )
    assert gated.summary()["source_visit_id"] == "ab" * 16 + ":v000042"


def _capped(prior: dict[str, int]) -> AdaptiveAccumulator:
    return AdaptiveAccumulator.for_platform(
        "xhs", existing_identities=set(), persist_retryable_skips=False,
        prior_retryable_failures=prior, retryable_retry_limit=2,
    )


def test_retryable_failure_below_the_cross_run_limit_stays_run_only_and_is_handed_to_the_root():
    """#257：此前已计 0、1 次的 ID 本轮仍只算已决定，事件带出交给根 runner 计次的 ID。"""
    events = []
    accumulator = _capped({"second-try": 1})
    accumulator.event_sink = lambda kind, details: events.append((kind, details))
    accumulator.begin_batch()

    _skip(accumulator, "first-try", retryable=True)
    _skip(accumulator, "second-try", retryable=True)

    assert accumulator.run_only_skipped_identities == {"first-try", "second-try"}
    assert accumulator.seen_candidate_identities == set()
    skipped = {details["identity"]: details for kind, details in events if kind == "candidate_skipped"}
    assert skipped["first-try"]["retryable_failure_runs"] == 1
    assert skipped["second-try"]["retryable_failure_runs"] == 2
    assert all(item["retryable"] is True and item["retry_cap_exhausted"] is False for item in skipped.values())
    accumulator.finish_batch(batch_complete=True, discovery_phase="full_scan")
    (batch,) = [details for kind, details in events if kind == "adaptive_batch_completed"]
    assert batch["retryable_candidate_identities"] == ["first-try", "second-try"]
    assert batch["retry_cap_exhausted_count"] == 0
    assert batch["batch_candidate_identity_count"] == 0


def test_third_retryable_failure_is_marked_cap_exhausted_and_left_to_the_root():
    """此前两轮都可重试失败（已计 2 次）的 ID 第 3 次仍可重试失败：记为达到上限、本轮已决定，但不进
    candidate_identities（批次提交不写 seen），交给根 runner 在终态确认本轮没有运行级失败后写入。"""
    events = []
    accumulator = _capped({"third-try": 2, "beyond": 5})
    accumulator.event_sink = lambda kind, details: events.append((kind, details))
    accumulator.begin_batch()

    _skip(accumulator, "third-try", retryable=True)
    _skip(accumulator, "beyond", retryable=True)

    assert accumulator.is_known("third-try") and accumulator.is_known("beyond")
    assert accumulator.run_only_skipped_identities == set()
    assert accumulator.seen_candidate_identities == set()
    (third, beyond) = [details for kind, details in events if kind == "candidate_skipped"]
    assert third["retryable"] is True and third["retry_cap_exhausted"] is True
    assert third["retryable_failure_runs"] == 3
    assert third["error_code"] == "note_detail_not_observed"
    assert beyond["retry_cap_exhausted"] is True
    accumulator.finish_batch(batch_complete=True, discovery_phase="full_scan")
    (batch,) = [details for kind, details in events if kind == "adaptive_batch_completed"]
    assert batch["candidate_identities"] == []
    assert batch["batch_candidate_identity_count"] == 0
    assert batch["retryable_candidate_identities"] == []
    assert batch["retry_cap_exhausted_identities"] == ["beyond", "third-try"]
    summary = accumulator.summary()
    assert summary["retry_cap_exhausted_count"] == 2
    assert summary["retry_cap_exhausted_identities"] == ["beyond", "third-try"]


def test_final_failure_and_success_do_not_use_the_retry_counter():
    accumulator = _capped({"final": 2, "fine": 2})

    _skip(accumulator, "final", retryable=False)
    accumulator.consider("fine", valid=True)

    (failure,) = accumulator.skipped_candidate_failures
    assert "retryable_failure_runs" not in failure and "retry_cap_exhausted" not in failure
    assert accumulator.seen_candidate_identities == {"final", "fine"}
    assert accumulator.summary()["retry_cap_exhausted_count"] == 0


def test_runtime_failure_on_the_current_candidate_adds_nothing_to_the_counter():
    """运行级失败不是候选失败：正在处理的 ID 不进 retryable_candidate_identities，也不进记忆。"""
    accumulator = _capped({"blocked": 2})
    _skip(accumulator, "earlier", retryable=True)

    accumulator.mark_runtime_failed("platform_security_limit_300011", discovery_phase="full_scan")

    summary = accumulator.summary()
    assert summary["retryable_candidate_identities"] == ["earlier"]
    assert summary["candidate_identities"] == []
    assert summary["retry_cap_exhausted_count"] == 0


@pytest.mark.parametrize("platform", ["bilibili", "weibo", "douyin", "zhihu"])
def test_general_platform_events_carry_no_retry_counter_fields(platform):
    events = []
    accumulator = AdaptiveAccumulator.for_platform(platform, existing_identities=set())
    accumulator.event_sink = lambda kind, details: events.append((kind, details))
    accumulator.begin_batch()
    _skip(accumulator, "retry-me", retryable=True)
    accumulator.finish_batch(batch_complete=True)

    for _kind, details in events:
        assert not {"retryable_candidate_identities", "retry_cap_exhausted_identities", "retry_cap_exhausted_count",
                    "retryable_failure_runs", "retry_cap_exhausted"} & set(details)
    assert "retry_cap_exhausted_count" not in accumulator.summary()

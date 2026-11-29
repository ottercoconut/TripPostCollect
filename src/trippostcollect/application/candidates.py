"""候选集合、计数与来源耗尽决策；T04 前由 fork 适配注入原事件容错出口。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


def _discard_event(event_type: str, details: dict[str, Any]) -> None:
    """默认不持久化事件；T04 前由 fork 适配注入原事件容错出口。"""


@dataclass
class AdaptiveAccumulator:
    platform: str
    stagnation_basis: str = "valid_new"
    candidate_count: int = 0
    existing_identities: set[str] = field(default_factory=set)
    seen_candidate_identities: set[str] = field(default_factory=set)
    new_valid_identities: set[str] = field(default_factory=set)
    existing_valid_identities: set[str] = field(default_factory=set)
    stagnant_batches: int = 0
    batch_no: int = 0
    stop_reason: str = ""
    last_source_page: int | str | None = None
    last_source_offset: int | None = None
    last_source_cursor: int | str | None = None
    last_next_cursor: int | str | None = None
    last_source_has_more: bool | int | None = None
    last_raw_batch_count: int | None = None
    last_resume_page: int | str | None = None
    last_resume_offset: int | None = None
    last_resume_cursor: int | str | None = None
    last_batch_complete: bool = False
    last_discovery_phase: str = "frontier"
    stop_detail: str = ""
    skipped_candidate_failures: list[dict[str, Any]] = field(default_factory=list)
    skipped_candidate_identities: set[str] = field(default_factory=set)
    # 正式链里明确不算候选失败的跳过（视频、无记录）以及已有失败码的计数。空时不写入摘要。
    skipped_reason_counts: dict[str, int] = field(default_factory=dict)
    # 为 False 时，可重试的候选失败只算本轮已决定，不进入跨轮记忆，下一轮全量扫描时就地重试。
    persist_retryable_skips: bool = True
    run_only_skipped_identities: set[str] = field(default_factory=set)
    # #257：persist_retryable_skips=False 时的跨轮上限。prior_retryable_failures 为此前各轮已计的可重试失败
    # 次数；已计次数达到 retryable_retry_limit 的 ID 本轮再次可重试失败时记为达到上限：本轮只算已决定，
    # 不进 candidate_identities（批次提交不写 seen），由根 runner 在终态确认本轮没有运行级失败后写入 seen。
    prior_retryable_failures: dict[str, int] = field(default_factory=dict)
    retryable_retry_limit: int | None = None
    retry_cap_exhausted_identities: set[str] = field(default_factory=set)
    # 来源耗尽停止事件指向的访问账本行（仅受访问门禁约束的平台提供）。
    last_source_visit_id: str | None = None
    # 微博搜索页结束标记附带的分页原文、最大页和是否停在平台 50 页上限。
    page_audit: dict[str, Any] | None = None
    # #217：时间窗 job 的原始起止、规范化起止与 timescope。默认模式不写。
    time_window: dict[str, Any] | None = None
    _batch_new_before: int = 0
    _batch_candidate_before: int = 0
    event_sink: Callable[[str, dict[str, Any]], None] = field(
        default=_discard_event, repr=False, compare=False,
    )

    @classmethod
    def for_platform(
        cls,
        platform: str,
        *,
        existing_identities: set[str],
        persist_retryable_skips: bool = True,
        prior_retryable_failures: dict[str, int] | None = None,
        retryable_retry_limit: int | None = None,
    ) -> "AdaptiveAccumulator":
        return cls(
            platform=platform,
            stagnation_basis=(
                "candidate_identity" if platform == "weibo" else "valid_new"
            ),
            existing_identities=existing_identities,
            persist_retryable_skips=persist_retryable_skips,
            prior_retryable_failures=dict(prior_retryable_failures or {}),
            retryable_retry_limit=retryable_retry_limit,
        )

    @property
    def can_continue(self) -> bool:
        return not self.stop_reason

    def begin_batch(self) -> None:
        self.batch_no += 1
        self._batch_new_before = len(self.new_valid_identities)
        self._batch_candidate_before = len(self.seen_candidate_identities)

    def is_known(self, identity: str) -> bool:
        return bool(
            identity
            and (
                identity in self.existing_identities
                or identity in self.seen_candidate_identities
                or identity in self.skipped_candidate_identities
                or identity in self.run_only_skipped_identities
                or identity in self.retry_cap_exhausted_identities
            )
        )

    def note_skip_reason(self, reason: str) -> None:
        """记一次跳过原因。不改变 valid、seen 或候选失败。"""

        key = str(reason or "").strip()
        if not key:
            return
        self.skipped_reason_counts[key] = self.skipped_reason_counts.get(key, 0) + 1

    def consider(self, identity: str, *, valid: bool) -> bool:
        self.candidate_count += 1
        if identity:
            self.seen_candidate_identities.add(identity)
        if valid and identity:
            if identity in self.existing_identities:
                self.existing_valid_identities.add(identity)
            else:
                self.new_valid_identities.add(identity)
        return False

    def skip_candidate_failure(
        self,
        identity: str,
        *,
        failure_scope: str,
        detail: str,
        error_code: str,
        attempts: int,
        retryable: bool | None = None,
        source_index: int | None = None,
        source_page: int | str | None = None,
        source_offset: int | None = None,
        source_cursor: int | str | None = None,
        discovery_phase: str = "frontier",
    ) -> bool:
        """Record a failed candidate as processed and continue past it."""

        self.candidate_count += 1
        failure = {
            "platform": self.platform,
            "identity": identity,
            "failure_scope": failure_scope,
            "detail": detail,
            "error_code": error_code,
            "attempts": max(1, int(attempts)),
            "source_index": source_index,
            "source_page": source_page,
            "source_offset": source_offset,
            "source_cursor": source_cursor,
            "discovery_phase": discovery_phase,
        }
        failure["retryable"] = (
            error_code == "image_download_retryable"
            if retryable is None
            else bool(retryable)
        )
        if identity and failure["retryable"] and not self.persist_retryable_skips:
            prior = int(self.prior_retryable_failures.get(identity, 0))
            failure["retryable_failure_runs"] = prior + 1
            failure["retry_cap_exhausted"] = bool(
                self.retryable_retry_limit is not None and prior >= self.retryable_retry_limit
            )
        self.skipped_candidate_failures.append(failure)
        if failure.get("retry_cap_exhausted"):
            self.retry_cap_exhausted_identities.add(identity)
        elif identity and failure["retryable"] and not self.persist_retryable_skips:
            self.run_only_skipped_identities.add(identity)
        elif identity:
            self.skipped_candidate_identities.add(identity)
            self.seen_candidate_identities.add(identity)
        self.event_sink("candidate_skipped", failure)
        return False

    def _record_source(
        self,
        *,
        source_page: int | str | None = None,
        source_offset: int | None = None,
        source_cursor: int | str | None = None,
        next_cursor: int | str | None = None,
        source_has_more: bool | int | None = None,
        raw_batch_count: int | None = None,
        resume_page: int | str | None = None,
        resume_offset: int | None = None,
        resume_cursor: int | str | None = None,
        batch_complete: bool = False,
        discovery_phase: str = "frontier",
    ) -> None:
        self.last_source_page = source_page
        self.last_source_offset = source_offset
        self.last_source_cursor = source_cursor
        self.last_next_cursor = next_cursor
        self.last_source_has_more = source_has_more
        self.last_raw_batch_count = raw_batch_count
        self.last_resume_page = resume_page
        self.last_resume_offset = resume_offset
        self.last_resume_cursor = resume_cursor
        self.last_batch_complete = batch_complete
        self.last_discovery_phase = discovery_phase

    def finish_batch(
        self,
        *,
        source_page: int | str | None = None,
        source_offset: int | None = None,
        source_cursor: int | str | None = None,
        next_cursor: int | str | None = None,
        source_has_more: bool | int | None = None,
        raw_batch_count: int | None = None,
        resume_page: int | str | None = None,
        resume_offset: int | None = None,
        resume_cursor: int | str | None = None,
        batch_complete: bool = False,
        discovery_phase: str = "frontier",
        count_stagnation: bool = True,
    ) -> bool:
        if self.stop_reason == "runtime_failed":
            # #133：运行级失败后调用方仍会收尾本批，但本批并未处理完；恢复位置沿用
            # mark_runtime_failed 记下的失败页，不得按调用方传入的下一页越过失败页。
            resume_page = self.last_resume_page
            resume_offset = self.last_resume_offset
            resume_cursor = self.last_resume_cursor
            batch_complete = False
        self._record_source(
            source_page=source_page,
            source_offset=source_offset,
            source_cursor=source_cursor,
            next_cursor=next_cursor,
            source_has_more=source_has_more,
            raw_batch_count=raw_batch_count,
            resume_page=resume_page,
            resume_offset=resume_offset,
            resume_cursor=resume_cursor,
            batch_complete=batch_complete,
            discovery_phase=discovery_phase,
        )
        added = len(self.new_valid_identities) - self._batch_new_before
        candidate_identities_added = len(self.seen_candidate_identities) - self._batch_candidate_before
        stagnation_progress = (
            candidate_identities_added
            if self.stagnation_basis == "candidate_identity"
            else added
        )
        if count_stagnation:
            self.stagnant_batches = (
                self.stagnant_batches + 1 if stagnation_progress == 0 else 0
            )
        details = {
            "platform": self.platform,
            "batch_no": self.batch_no,
            "candidate_count": self.candidate_count,
            "valid_new_count": len(self.new_valid_identities),
            "valid_existing_count": len(self.existing_valid_identities),
            "batch_new_count": added,
            "batch_candidate_identity_count": candidate_identities_added,
            "stagnant_batches": self.stagnant_batches,
            "stagnation_basis": self.stagnation_basis,
            "stop_reason": self.stop_reason or "continue",
            "source_page": source_page,
            "source_offset": source_offset,
            "source_cursor": source_cursor,
            "next_cursor": next_cursor,
            "source_has_more": source_has_more,
            "raw_batch_count": raw_batch_count,
            "resume_page": resume_page,
            "resume_offset": resume_offset,
            "resume_cursor": resume_cursor,
            "batch_complete": batch_complete,
            "discovery_phase": discovery_phase,
            "candidate_identities": sorted(self.seen_candidate_identities),
        }
        details.update(self._retryable_fields())
        details.update(self._time_window_fields())
        self.event_sink("adaptive_batch_completed", details)
        if self.stop_reason:
            self.event_sink("adaptive_search_stopped", self.summary())
            return True
        return False

    def mark_source_exhausted(
        self,
        detail: str,
        *,
        source_page: int | str | None = None,
        source_offset: int | None = None,
        source_cursor: int | str | None = None,
        next_cursor: int | str | None = None,
        source_has_more: bool | int | None = None,
        raw_batch_count: int | None = None,
        resume_page: int | str | None = None,
        resume_offset: int | None = None,
        resume_cursor: int | str | None = None,
        batch_complete: bool = True,
        discovery_phase: str = "frontier",
        source_visit_id: str | None = None,
        source_page_info: str | None = None,
        source_max_page: int | None = None,
        page_cap_reached: bool | None = None,
    ) -> None:
        self.last_source_visit_id = source_visit_id
        if page_cap_reached is not None:
            self.page_audit = {
                "source_page_info": "" if source_page_info is None else str(source_page_info),
                "source_max_page": source_max_page,
                "page_cap_reached": bool(page_cap_reached),
            }
        self._record_source(
            source_page=source_page,
            source_offset=source_offset,
            source_cursor=source_cursor,
            next_cursor=next_cursor,
            source_has_more=source_has_more,
            raw_batch_count=raw_batch_count,
            resume_page=resume_page,
            resume_offset=resume_offset,
            resume_cursor=resume_cursor,
            batch_complete=batch_complete,
            discovery_phase=discovery_phase,
        )
        if not self.stop_reason:
            self.stop_reason = "source_exhausted"
        self.stop_detail = detail
        self.event_sink("adaptive_search_stopped", self.summary())

    def mark_runtime_failed(
        self,
        detail: str,
        *,
        source_page: int | str | None = None,
        source_offset: int | None = None,
        source_cursor: int | str | None = None,
        resume_page: int | str | None = None,
        resume_offset: int | None = None,
        resume_cursor: int | str | None = None,
        discovery_phase: str = "frontier",
    ) -> None:
        self._record_source(
            source_page=source_page,
            source_offset=source_offset,
            source_cursor=source_cursor,
            resume_page=resume_page,
            resume_offset=resume_offset,
            resume_cursor=resume_cursor,
            batch_complete=False,
            discovery_phase=discovery_phase,
        )
        if not self.stop_reason:
            self.stop_reason = "runtime_failed"
        self.stop_detail = detail
        self.event_sink("adaptive_search_stopped", self.summary())

    def summary(self) -> dict[str, Any]:
        result = {
            "platform": self.platform,
            "candidate_count": self.candidate_count,
            "valid_new_count": len(self.new_valid_identities),
            "valid_existing_count": len(self.existing_valid_identities),
            "stagnant_batches": self.stagnant_batches,
            "stagnation_basis": self.stagnation_basis,
            "stop_reason": self.stop_reason or "running",
            "pages_fetched": self.batch_no,
            "source_page": self.last_source_page,
            "source_offset": self.last_source_offset,
            "source_cursor": self.last_source_cursor,
            "next_cursor": self.last_next_cursor,
            "source_has_more": self.last_source_has_more,
            "raw_batch_count": self.last_raw_batch_count,
            "resume_page": self.last_resume_page,
            "resume_offset": self.last_resume_offset,
            "resume_cursor": self.last_resume_cursor,
            "batch_complete": self.last_batch_complete,
            "discovery_phase": self.last_discovery_phase,
            "stop_detail": self.stop_detail,
        }
        result["skipped_candidate_count"] = len(
            self.skipped_candidate_failures
        )
        result["skipped_candidate_failures"] = list(
            self.skipped_candidate_failures
        )
        if self.skipped_reason_counts:
            result["skipped_reason_counts"] = dict(self.skipped_reason_counts)
        result["candidate_identities"] = sorted(self.seen_candidate_identities)
        result.update(self._retryable_fields())
        if self.last_source_visit_id:
            result["source_visit_id"] = self.last_source_visit_id
        if self.page_audit:
            result.update(self.page_audit)
        result.update(self._time_window_fields())
        return result

    def _retryable_fields(self) -> dict[str, Any]:
        """#257：交给根 runner 的可重试 ID（计次）与达到上限的 ID（终态确认后写 seen）。通用平台不带这些键。"""
        if self.persist_retryable_skips:
            return {}
        return {
            "retryable_candidate_identities": sorted(self.run_only_skipped_identities),
            "retry_cap_exhausted_identities": sorted(self.retry_cap_exhausted_identities),
            "retry_cap_exhausted_count": len(self.retry_cap_exhausted_identities),
        }

    def _time_window_fields(self) -> dict[str, Any]:
        if self.time_window is None:
            return {}
        return {"time_window": dict(self.time_window)}

"""Shared SQLite bootstrap for crawl schemas, platform registry, and config jobs."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trippostcollect.core.paths import (
    CRAWL_SCHEDULER_SCHEMA,
    CTF_CAPTURES_SCHEMA,
    DEFAULT_CONFIG,
    DEFAULT_DB,
    SOURCE_PLATFORMS_SCHEMA,
    WEB_POSTS_SCHEMA,
    XHS_CONTROL_SCHEMA,
    XHS_LEGACY_ACCOUNT_ROOT,
    ensure_parent,
)
from trippostcollect.core import resources
from trippostcollect.db.avatar_migration import migrate_remove_author_avatars
from trippostcollect.db.creator_hash_migration import migrate_remove_author_json_creator_hash
from trippostcollect.db.topic_relevance_migration import migrate_topic_relevance
from trippostcollect.db.unused_metric_columns_migration import migrate_remove_unused_metric_columns
from trippostcollect.platforms.registry import SITES


# 入口可按运行手册分进程并行启动（#151）：另一进程的 bootstrap 或入库事务持有写锁时等待，
# 不用 sqlite3 默认的 5 秒；与正式入库的 busy timeout 一致。
BOOTSTRAP_SQLITE_BUSY_TIMEOUT_MS = 60_000
CURRENT_JOB_KINDS = {"mediacrawler_search", "ctf_resource_crawl"}
JOB_KIND_CHECK_RE = re.compile(r"CHECK\s*\(\s*job_kind\s+IN\s*\(([^)]*)\)", re.IGNORECASE | re.DOTALL)
CRAWL_ATTEMPT_COLUMNS = (
    "id",
    "job_id",
    "run_id",
    "attempt_no",
    "status",
    "failure_type",
    "retryable",
    "wait_seconds",
    "command_json",
    "started_at",
    "finished_at",
    "exit_code",
    "artifact_dir",
    "capture_meta_paths_json",
    "import_result_json",
    "stdout_tail",
    "stderr_tail",
    "classification_json",
    "created_at",
)
XHS_EXACT_LEASE_COLUMNS = {
    "lease_id",
    "owner_token",
    "lease_kind",
    "owner_host_id",
    "owner_boot_id",
    "owner_pid",
    "owner_process_started_at",
    "owner_process_start_token",
    "owner_pgid",
    "execution_state_path",
    "runtime_profile_dir",
    "heartbeat_at",
    "lease_duration_seconds",
    "child_shutdown_budget_seconds",
    "root_finalize_budget_seconds",
    "identity_version",
}
XHS_OBSOLETE_LEASE_AUDIT_COLUMNS = (
    "account_id",
    "run_id",
    "acquired_at",
    "expires_at",
)
XHS_SCHEMA_MIGRATIONS = (
    (10, "xhs_manual_account_selection"),
    (12, "xhs_discovery_checkpoints"),
    (21, "xhs_exact_lease_identity"),
    (22, "xhs_run_scoped_login_state"),
    (23, "xhs_discovery_full_scan"),
    (26, "xhs_discovery_retryable_failures"),
)
# 迁移 23：小红书每轮全量扫描，checkpoint 不再保存深层前沿。
# 迁移 26（#257）：新增可重试候选失败的跨轮计数表（建表即迁移，无数据改写）。
XHS_RETIRED_CHECKPOINT_COLUMNS = ("resume_page", "resume_search_id")


class XhsLeaseCutoverBlocked(RuntimeError):
    """Raised before schema mutation when legacy runtime death is unproven."""

    def __init__(self, reason: str, details: dict[str, Any] | None = None):
        self.reason = reason
        self.details = details or {}
        super().__init__(reason)


def _schema_sql(schema: Path) -> str:
    """表结构经包资源入口读取：安装态来自 wheel 内生成副本，源码 checkout 来自仓库 db/ 真源。

    与原 read_text(encoding="utf-8") 相同地做通用换行转换；路径常量只用于确定文件名。
    """
    text = resources.read_bytes(f"sql/{schema.name}").decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def qmarks(values: set[str] | list[str]) -> str:
    return ",".join("?" for _ in values)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="seconds")


def load_json(path: str | Path) -> Any:
    return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))


def json_dump(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, separators=(",", ":"))


def table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return bool(row)


def obsolete_xhs_lease_snapshots(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    if not table_exists(conn, "xhs_account_leases"):
        return []
    columns = table_columns(conn, "xhs_account_leases")
    selected = [name for name in XHS_OBSOLETE_LEASE_AUDIT_COLUMNS if name in columns]
    if not selected:
        return []
    rows = conn.execute(
        f"SELECT {', '.join(selected)} FROM xhs_account_leases ORDER BY rowid"
    ).fetchall()
    return [dict(zip(selected, row, strict=True)) for row in rows]


def record_xhs_lease_schema_cutover(
    conn: sqlite3.Connection,
    snapshots: list[dict[str, Any]],
) -> None:
    if not snapshots or not table_exists(conn, "xhs_account_events"):
        return
    created_at = iso()
    for snapshot in snapshots:
        details = {
            "reason": "unsupported_lease_schema",
            "migration_version": 22,
            "legacy_acquired_at": snapshot.get("acquired_at"),
            "legacy_expires_at": snapshot.get("expires_at"),
        }
        conn.execute(
            """
            INSERT INTO xhs_account_events(
                account_id, run_id, event_type, details_json, created_at
            ) VALUES (?, ?, 'lease_schema_cutover_discarded', ?, ?)
            """,
            (
                snapshot.get("account_id"),
                snapshot.get("run_id"),
                json_dump(details),
                created_at,
            ),
        )


def _sqlite_script_statements(script: str) -> tuple[str, ...]:
    """Split a SQLite script without executing sqlite3's implicit COMMIT."""

    statements: list[str] = []
    pending: list[str] = []
    for character in script:
        pending.append(character)
        if character != ";":
            continue
        candidate = "".join(pending)
        if sqlite3.complete_statement(candidate):
            statements.append(candidate)
            pending.clear()
    remainder = "".join(pending).strip()
    if remainder:
        raise RuntimeError("SQLite schema script has an incomplete trailing statement")
    return tuple(statements)


def _execute_sqlite_statements(
    conn: sqlite3.Connection,
    statements: tuple[str, ...],
) -> None:
    for statement in statements:
        conn.execute(statement)


def _assert_xhs_foreign_keys(conn: sqlite3.Connection) -> None:
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(
            f"XHS schema cutover foreign-key check failed: {violations[:3]!r}"
        )


def _xhs_checkpoint_has_retired_columns(conn: sqlite3.Connection) -> bool:
    return table_exists(conn, "xhs_discovery_checkpoints") and bool(
        set(XHS_RETIRED_CHECKPOINT_COLUMNS) & table_columns(conn, "xhs_discovery_checkpoints")
    )


def _rebuild_xhs_discovery_checkpoints(
    conn: sqlite3.Connection,
    schema_statements: tuple[str, ...],
) -> None:
    """迁移 23 的重建体：按现行定义建新表，逐列复制其余全部列，替换旧表并重建索引。

    调用方持有写事务并已关闭外键检查；行、其余列与 seen/租约表都不改动。
    """
    table_statement = next(
        statement
        for statement in schema_statements
        if statement.lstrip().startswith("CREATE TABLE IF NOT EXISTS xhs_discovery_checkpoints (")
    )
    index_statements = [
        statement
        for statement in schema_statements
        if statement.lstrip().startswith("CREATE INDEX IF NOT EXISTS idx_xhs_discovery_checkpoints_")
    ]
    conn.execute(
        table_statement.replace(
            "CREATE TABLE IF NOT EXISTS xhs_discovery_checkpoints (",
            "CREATE TABLE xhs_discovery_checkpoints_new (",
            1,
        )
    )
    old_columns = table_columns(conn, "xhs_discovery_checkpoints")
    columns = [
        column
        for column in _ordered_columns(conn, "xhs_discovery_checkpoints_new")
        if column in old_columns
    ]
    column_list = ", ".join(columns)
    conn.execute(
        f"INSERT INTO xhs_discovery_checkpoints_new ({column_list}) "
        f"SELECT {column_list} FROM xhs_discovery_checkpoints"
    )
    conn.execute("DROP TABLE xhs_discovery_checkpoints")
    conn.execute("ALTER TABLE xhs_discovery_checkpoints_new RENAME TO xhs_discovery_checkpoints")
    for statement in index_statements:
        conn.execute(statement)


def _ordered_columns(conn: sqlite3.Connection, table_name: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()]


def _migrate_xhs_discovery_full_scan(
    conn: sqlite3.Connection,
    schema_statements: tuple[str, ...],
) -> None:
    """迁移 23 在单一 BEGIN IMMEDIATE 事务中完成并登记；新库或已迁移的库不改动。幂等。"""
    if not _xhs_checkpoint_has_retired_columns(conn):
        return  # 新库按现行定义建表，由调用方登记 23；已迁移的库不再改动
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _xhs_checkpoint_has_retired_columns(conn):
                _rebuild_xhs_discovery_checkpoints(conn, schema_statements)
            _record_xhs_schema_migrations(conn)
            _assert_xhs_foreign_keys(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def _record_xhs_schema_migrations(conn: sqlite3.Connection) -> None:
    for version, name in XHS_SCHEMA_MIGRATIONS:
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
            (version, name),
        )


def _xhs_legacy_account_dir(account_id: str) -> Path:
    """Historical account directory used only while cutting over an old schema."""

    from trippostcollect.xhs.accounts import validate_account_id

    return XHS_LEGACY_ACCOUNT_ROOT / validate_account_id(account_id)


def _xhs_cutover_accounts(conn: sqlite3.Connection) -> dict[str, Path]:

    profiles: dict[str, Path] = {}
    if table_exists(conn, "xhs_accounts"):
        columns = table_columns(conn, "xhs_accounts")
        selected = (
            "account_id, profile_dir" if "profile_dir" in columns else "account_id"
        )
        cursor = conn.execute(
            f"SELECT {selected} FROM xhs_accounts ORDER BY account_id"
        )
        names = [str(item[0]) for item in cursor.description or ()]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        for row in rows:
            account_id = str(row["account_id"])
            profile_value = str(row.get("profile_dir") or "")
            profiles[account_id] = (
                Path(profile_value).expanduser().absolute()
                if profile_value
                else _xhs_legacy_account_dir(account_id) / "profile"
            )
    if table_exists(conn, "xhs_account_leases"):
        lease_columns = table_columns(conn, "xhs_account_leases")
        if "account_id" in lease_columns:
            for row in conn.execute(
                "SELECT DISTINCT account_id FROM xhs_account_leases ORDER BY account_id"
            ):
                account_id = str(row[0])
                profiles.setdefault(
                    account_id,
                    _xhs_legacy_account_dir(account_id) / "profile",
                )
    return profiles


@contextmanager
def _guard_xhs_legacy_cutover(
    conn: sqlite3.Connection,
    *,
    inspector: Any | None,
):
    """Hold both generations of locks while proving legacy runtimes are dead."""

    from trippostcollect.xhs.accounts import (
        XhsAccountUnavailable,
        account_lock_path,
    )
    from trippostcollect.xhs.leases import (
        AccountLeaseFileLock,
        assess_legacy_lease_cutover,
    )

    profiles = _xhs_cutover_accounts(conn)
    lock_paths: list[Path] = []
    for account_id, profile_dir in profiles.items():
        lock_paths.extend(
            (
                _xhs_legacy_account_dir(account_id) / "lease.lock",
                profile_dir.parent / "lease.lock",
                account_lock_path(account_id),
            )
        )
    lock = AccountLeaseFileLock(lock_paths) if lock_paths else None
    try:
        if lock is not None:
            try:
                lock.acquire()
            except (OSError, XhsAccountUnavailable) as exc:
                raise XhsLeaseCutoverBlocked(
                    (
                        "xhs_legacy_cutover_lock_busy"
                        if isinstance(exc, XhsAccountUnavailable)
                        else "xhs_legacy_cutover_lock_unavailable"
                    ),
                    {
                        "account_ids": sorted(profiles),
                        "error_type": type(exc).__name__,
                    },
                ) from exc
        assessment = assess_legacy_lease_cutover(
            conn,
            account_profiles=profiles,
            inspector=inspector,
        )
        if not assessment["safe_to_cutover"]:
            reason = str(
                (assessment.get("blocking") or [{}])[0].get("reason")
                or "xhs_legacy_runtime_unverifiable"
            )
            raise XhsLeaseCutoverBlocked(reason, assessment)
        yield profiles
    finally:
        if lock is not None:
            lock.release()


def ensure_column(conn: sqlite3.Connection, table_name: str, column_name: str, definition: str) -> bool:
    if column_name in table_columns(conn, table_name):
        return False
    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")
    return True


def migration_applied(conn: sqlite3.Connection, version: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE version=?",
        (version,),
    ).fetchone()
    return bool(row)


def migrate_remove_city_name(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, 13):
        return
    web_post_columns = table_columns(conn, "web_posts")
    if "city_name" in web_post_columns:
        conn.execute(
            "DELETE FROM web_posts WHERE city_name IS NULL OR city_name NOT IN ('青岛', '青岛市')"
        )
        conn.execute("DROP INDEX IF EXISTS idx_web_posts_city")
        conn.execute("ALTER TABLE web_posts DROP COLUMN city_name")
    conn.execute("DROP TABLE IF EXISTS cities")
    conn.execute(
        "INSERT INTO schema_migrations(version, name) VALUES (?, ?)",
        (13, "remove_city_name"),
    )


def migrate_configured_scheduler_scope(
    conn: sqlite3.Connection,
    active_keys: set[str],
) -> None:
    if migration_applied(conn, 14):
        return
    if not active_keys:
        return
    placeholders = qmarks(active_keys)
    conn.execute(
        f"DELETE FROM crawl_jobs WHERE job_key NOT IN ({placeholders})",
        sorted(active_keys),
    )
    conn.execute(
        "INSERT INTO schema_migrations(version, name) VALUES (?, ?)",
        (14, "configured_scheduler_scope"),
    )


def ensure_source_platforms(conn: sqlite3.Connection) -> int:
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_schema_sql(SOURCE_PLATFORMS_SCHEMA))
    conn.execute("INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)", (3, "source_platforms"))
    platform_keys = set(SITES)
    for site in SITES.values():
        conn.execute(
            """
            INSERT INTO source_platforms (
                platform_key, display_name, status, default_url, login_url, requires_login,
                cookie_domains_json, recommended_scrapling_mode, browser_engine, mobile_context,
                default_wait_ms, min_delay_seconds, max_requests_per_session, daily_request_budget,
                cooldown_minutes, account_risk_level, content_focus, browser_profile_dir,
                storage_state_path, login_state_exists, crawl_policy_json, notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(platform_key) DO UPDATE SET
                display_name=excluded.display_name,
                status=excluded.status,
                default_url=excluded.default_url,
                login_url=excluded.login_url,
                requires_login=excluded.requires_login,
                cookie_domains_json=excluded.cookie_domains_json,
                recommended_scrapling_mode=excluded.recommended_scrapling_mode,
                browser_engine=excluded.browser_engine,
                mobile_context=excluded.mobile_context,
                default_wait_ms=excluded.default_wait_ms,
                min_delay_seconds=excluded.min_delay_seconds,
                max_requests_per_session=excluded.max_requests_per_session,
                daily_request_budget=excluded.daily_request_budget,
                cooldown_minutes=excluded.cooldown_minutes,
                account_risk_level=excluded.account_risk_level,
                content_focus=excluded.content_focus,
                browser_profile_dir=excluded.browser_profile_dir,
                crawl_policy_json=excluded.crawl_policy_json,
                notes=excluded.notes,
                updated_at=datetime('now')
            """,
            (
                site.key,
                site.name,
                "active" if site.active else "inactive",
                site.default_url,
                site.login_url,
                1 if site.login_required else 0,
                json_dump(list(site.cookie_domains)),
                site.recommended_mode,
                site.preferred_engine,
                1 if site.mobile_context else 0,
                site.default_wait_ms,
                site.min_delay_seconds,
                site.max_requests_per_session,
                site.daily_request_budget,
                site.cooldown_minutes,
                site.account_risk_level,
                site.content_focus,
                str(site.profile_dir_override) if site.profile_dir_override else None,
                None,
                json_dump(
                    {
                        "jitter_ratio": site.jitter_ratio,
                        "min_jitter_seconds": site.min_jitter_seconds,
                        "max_jitter_seconds": site.max_jitter_seconds,
                    }
                ),
                site.notes,
            ),
        )
    if platform_keys and table_exists(conn, "web_posts") and table_exists(conn, "ctf_captures"):
        placeholders = qmarks(platform_keys)
        conn.execute(
            f"""
            DELETE FROM source_platforms
            WHERE platform_key NOT IN ({placeholders})
              AND platform_key NOT IN (SELECT platform_key FROM web_posts)
              AND platform_key NOT IN (SELECT site_key FROM ctf_captures)
            """,
            sorted(platform_keys),
        )
    return len(SITES)


def ensure_content_schema(
    conn: sqlite3.Connection,
) -> tuple[int, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    platform_count = ensure_source_platforms(conn)
    conn.executescript(_schema_sql(WEB_POSTS_SCHEMA))
    conn.execute("INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)", (4, "web_posts"))
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
        (19, "post_detail_repair_waivers"),
    )
    # #258：web_posts.sql 里的 CREATE TABLE IF NOT EXISTS 已建表，这里只登记版本。
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
        (26, "content_unavailable_targets"),
    )
    ensure_column(conn, "web_posts", "published_at", "TEXT")
    ensure_column(conn, "web_posts", "source_capture_id", "INTEGER REFERENCES ctf_captures(id) ON DELETE SET NULL")
    conn.executescript(_schema_sql(CTF_CAPTURES_SCHEMA))
    conn.execute("INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)", (5, "ctf_captures"))
    ensure_column(conn, "ctf_captures", "published_at", "TEXT")
    migrate_remove_city_name(conn)
    conn.execute("INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)", (7, "published_at_fields"))
    conn.execute("INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)", (8, "capture_to_posts"))
    avatar_migration = migrate_remove_author_avatars(conn)
    topic_relevance_migration = migrate_topic_relevance(conn)
    unused_metric_columns_migration = migrate_remove_unused_metric_columns(conn)
    creator_hash_migration = migrate_remove_author_json_creator_hash(conn)
    return (
        platform_count,
        avatar_migration,
        topic_relevance_migration,
        unused_metric_columns_migration,
        creator_hash_migration,
    )


def ensure_scheduler_schema(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='crawl_jobs'").fetchone()
    table_sql = str(row[0]) if row else ""
    match = JOB_KIND_CHECK_RE.search(table_sql)
    configured_job_kinds = {
        value.strip().strip("'\"")
        for value in (match.group(1).split(",") if match else [])
        if value.strip()
    }
    attempt_fk_targets = {
        str(item[2])
        for item in conn.execute("PRAGMA foreign_key_list(crawl_attempts)").fetchall()
    } if table_exists(conn, "crawl_attempts") else set()
    needs_rebuild = row and (
        configured_job_kinds != CURRENT_JOB_KINDS or attempt_fk_targets != {"crawl_jobs"}
    )
    if needs_rebuild:
        conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            has_attempts = table_exists(conn, "crawl_attempts")
            has_checkpoints = table_exists(conn, "crawl_discovery_checkpoints")
            has_seen_candidates = table_exists(
                conn,
                "crawl_discovery_seen_candidates",
            )
            has_candidate_exclusions = table_exists(
                conn,
                "crawl_discovery_candidate_exclusions",
            )
            if has_attempts:
                conn.execute("ALTER TABLE crawl_attempts RENAME TO crawl_attempts_old")
            if has_checkpoints:
                conn.execute(
                    "ALTER TABLE crawl_discovery_checkpoints RENAME TO crawl_discovery_checkpoints_old"
                )
            if has_seen_candidates:
                conn.execute(
                    "ALTER TABLE crawl_discovery_seen_candidates "
                    "RENAME TO crawl_discovery_seen_candidates_old"
                )
            if has_candidate_exclusions:
                conn.execute(
                    "ALTER TABLE crawl_discovery_candidate_exclusions "
                    "RENAME TO crawl_discovery_candidate_exclusions_old"
                )
            conn.execute("ALTER TABLE crawl_jobs RENAME TO crawl_jobs_old")
            conn.executescript(_schema_sql(CRAWL_SCHEDULER_SCHEMA))
            conn.execute(
                """
                INSERT INTO crawl_jobs (
                    id, job_key, site_key, target_url, job_kind, enabled, status, priority,
                    schedule_seconds, next_run_at, max_attempts, consecutive_failures,
                    last_attempt_id, last_status, last_failure_type, params_json,
                    behavior_profile_json, created_at, updated_at
                )
                SELECT
                    id, job_key, site_key, target_url, job_kind, enabled, status, priority,
                    schedule_seconds, next_run_at, max_attempts, consecutive_failures,
                    last_attempt_id, last_status, last_failure_type, params_json,
                    behavior_profile_json, created_at, updated_at
                FROM crawl_jobs_old
                WHERE job_kind IN ('mediacrawler_search', 'ctf_resource_crawl')
                """
            )
            if has_attempts:
                columns = ", ".join(CRAWL_ATTEMPT_COLUMNS)
                conn.execute(
                    f"INSERT INTO crawl_attempts ({columns}) SELECT {columns} FROM crawl_attempts_old"
                )
                conn.execute("DROP TABLE crawl_attempts_old")
            if has_checkpoints:
                conn.execute(
                    """
                    INSERT INTO crawl_discovery_checkpoints (
                        id, job_id, platform_key, keyword, query_fingerprint, resume_page,
                        resume_offset, resume_cursor, source_has_more, status,
                        last_batch_complete, last_stop_reason, last_run_id, last_summary_path,
                        campaign_candidate_count, created_at, updated_at
                    )
                    SELECT
                        id, job_id, platform_key, keyword, query_fingerprint, resume_page,
                        resume_offset, resume_cursor, source_has_more, status,
                        last_batch_complete, last_stop_reason, last_run_id, last_summary_path,
                        campaign_candidate_count, created_at, updated_at
                    FROM crawl_discovery_checkpoints_old
                    """
                )
                conn.execute("DROP TABLE crawl_discovery_checkpoints_old")
            if has_seen_candidates:
                conn.execute(
                    """
                    INSERT INTO crawl_discovery_seen_candidates (
                        job_id, platform_key, query_fingerprint, platform_post_id,
                        first_run_id, last_run_id, first_seen_at, last_seen_at
                    )
                    SELECT
                        seen.job_id, seen.platform_key, seen.query_fingerprint,
                        seen.platform_post_id, seen.first_run_id, seen.last_run_id,
                        seen.first_seen_at, seen.last_seen_at
                    FROM crawl_discovery_seen_candidates_old AS seen
                    JOIN crawl_jobs AS jobs ON jobs.id=seen.job_id
                    """
                )
                conn.execute("DROP TABLE crawl_discovery_seen_candidates_old")
            if has_candidate_exclusions:
                conn.execute(
                    """
                    INSERT INTO crawl_discovery_candidate_exclusions (
                        job_id, platform_key, query_fingerprint, platform_post_id,
                        reason, evidence_json, authorized_run_id, authorized_at, updated_at
                    )
                    SELECT
                        exclusion.job_id, exclusion.platform_key,
                        exclusion.query_fingerprint, exclusion.platform_post_id,
                        exclusion.reason, exclusion.evidence_json,
                        exclusion.authorized_run_id, exclusion.authorized_at,
                        exclusion.updated_at
                    FROM crawl_discovery_candidate_exclusions_old AS exclusion
                    JOIN crawl_jobs AS jobs ON jobs.id=exclusion.job_id
                    """
                )
                conn.execute("DROP TABLE crawl_discovery_candidate_exclusions_old")
            conn.execute("DROP TABLE crawl_jobs_old")
            conn.executescript(_schema_sql(CRAWL_SCHEDULER_SCHEMA))
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"crawl scheduler foreign-key repair failed: {violations[:3]!r}")
    conn.executescript(_schema_sql(CRAWL_SCHEDULER_SCHEMA))
    ensure_column(
        conn,
        "crawl_discovery_checkpoints",
        "last_stop_detail",
        "TEXT NOT NULL DEFAULT ''",
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
        (6, "crawl_scheduler"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
        (11, "crawl_discovery_checkpoints"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
        (12, "crawl_discovery_seen_candidates"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
        (15, "crawl_discovery_stop_detail"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (?, ?)",
        (16, "crawl_discovery_candidate_exclusions"),
    )


def _xhs_rebuild_state(
    conn: sqlite3.Connection,
) -> tuple[set[str], bool, bool]:
    account_columns = (
        table_columns(conn, "xhs_accounts")
        if table_exists(conn, "xhs_accounts")
        else set()
    )
    runtime_only_account_columns = {
        "account_id",
        "status",
        "last_used_at",
        "created_at",
        "updated_at",
    }
    rebuild_accounts = bool(
        account_columns and account_columns != runtime_only_account_columns
    )
    lease_columns = (
        table_columns(conn, "xhs_account_leases")
        if table_exists(conn, "xhs_account_leases")
        else set()
    )
    rebuild_leases = bool(
        lease_columns and not XHS_EXACT_LEASE_COLUMNS.issubset(lease_columns)
    )
    return account_columns, rebuild_accounts, rebuild_leases


def ensure_xhs_control_schema(
    conn: sqlite3.Connection,
    *,
    cutover_inspector: Any | None = None,
) -> None:
    schema_statements = _sqlite_script_statements(
        _schema_sql(XHS_CONTROL_SCHEMA)
    )
    _, rebuild_accounts, rebuild_leases = _xhs_rebuild_state(conn)
    if not (rebuild_accounts or rebuild_leases):
        conn.execute("DROP TABLE IF EXISTS xhs_platform_state")
        _execute_sqlite_statements(conn, schema_statements)
        _migrate_xhs_discovery_full_scan(conn, schema_statements)
        _record_xhs_schema_migrations(conn)
        return
    # End any caller transaction before taking filesystem locks.  Every cutover
    # path then follows the same lock order: flocks first, SQLite write lock next.
    conn.commit()
    cutover_retries = 0
    while True:
        account_columns, rebuild_accounts, rebuild_leases = _xhs_rebuild_state(conn)
        if not (rebuild_accounts or rebuild_leases):
            conn.execute("DROP TABLE IF EXISTS xhs_platform_state")
            _execute_sqlite_statements(conn, schema_statements)
            _migrate_xhs_discovery_full_scan(conn, schema_statements)
            _record_xhs_schema_migrations(conn)
            return
        with _guard_xhs_legacy_cutover(
            conn,
            inspector=cutover_inspector,
        ) as locked_profiles:
            try:
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute("BEGIN IMMEDIATE")
                current_profiles = _xhs_cutover_accounts(conn)
                (
                    current_account_columns,
                    current_rebuild_accounts,
                    current_rebuild_leases,
                ) = _xhs_rebuild_state(conn)
                if not (current_rebuild_accounts or current_rebuild_leases):
                    conn.rollback()
                    cutover_retries += 1
                    continue
                if current_profiles != locked_profiles:
                    conn.rollback()
                    cutover_retries += 1
                    if cutover_retries >= 4:
                        raise XhsLeaseCutoverBlocked(
                            "xhs_legacy_cutover_changed_during_lock",
                            {"attempts": cutover_retries},
                        )
                    continue
                last_used = (
                    "last_used_at"
                    if "last_used_at" in current_account_columns
                    else "NULL"
                )
                created = (
                    "created_at"
                    if "created_at" in current_account_columns
                    else "datetime('now')"
                )
                updated = (
                    "updated_at"
                    if "updated_at" in current_account_columns
                    else "datetime('now')"
                )
                obsolete_leases = obsolete_xhs_lease_snapshots(conn)
                if current_rebuild_accounts:
                    conn.execute(
                        f"""
                        CREATE TEMP TABLE xhs_accounts_runtime_backup AS
                        SELECT
                            account_id,
                            CASE
                                WHEN status='retired' THEN 'retired'
                                WHEN status='quarantined' THEN 'quarantined'
                                ELSE 'active'
                            END AS status,
                            {last_used} AS last_used_at,
                            {created} AS created_at,
                            {updated} AS updated_at
                        FROM xhs_accounts
                        """
                    )
                conn.execute("DROP TABLE IF EXISTS xhs_lease_processes")
                conn.execute("DROP TABLE IF EXISTS xhs_account_leases")
                if current_rebuild_accounts:
                    conn.execute("DROP INDEX IF EXISTS idx_xhs_accounts_eligible")
                    conn.execute("DROP TABLE xhs_accounts")
                _execute_sqlite_statements(conn, schema_statements)
                if current_rebuild_accounts:
                    conn.execute(
                        """
                        INSERT INTO xhs_accounts(
                            account_id, status, last_used_at, created_at, updated_at
                        )
                        SELECT account_id, status, last_used_at, created_at, updated_at
                        FROM xhs_accounts_runtime_backup
                        """
                    )
                    conn.execute("DROP TABLE xhs_accounts_runtime_backup")
                conn.execute("DROP TABLE IF EXISTS xhs_platform_state")
                if _xhs_checkpoint_has_retired_columns(conn):
                    _rebuild_xhs_discovery_checkpoints(conn, schema_statements)
                record_xhs_lease_schema_cutover(conn, obsolete_leases)
                _record_xhs_schema_migrations(conn)
                _assert_xhs_foreign_keys(conn)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.execute("PRAGMA foreign_keys = ON")
        return


def sync_config_jobs(conn: sqlite3.Connection, config: dict[str, Any]) -> int:
    jobs = config.get("jobs") or []
    active_keys = {item["job_key"] for item in jobs}
    count = 0
    for item in jobs:
        job_params = item.get("params") or {}
        next_run_at = item.get("next_run_at") or iso()
        row = {
            "job_key": item["job_key"],
            "site_key": item["site_key"],
            "target_url": item["target_url"],
            "job_kind": item["job_kind"],
            "enabled": 1 if item.get("enabled", True) else 0,
            "priority": int(item.get("priority", 100)),
            "schedule_seconds": int(item.get("schedule_seconds", 86400)),
            "next_run_at": next_run_at,
            "max_attempts": int(item.get("max_attempts", 2)),
            "params_json": json_dump(job_params),
            "behavior_profile_json": json_dump(item.get("behavior_profile") or {}),
        }
        conn.execute(
            """
            INSERT INTO crawl_jobs (
                job_key, site_key, target_url, job_kind, enabled, priority, schedule_seconds,
                next_run_at, max_attempts, params_json, behavior_profile_json
            )
            VALUES (
                :job_key, :site_key, :target_url, :job_kind, :enabled, :priority, :schedule_seconds,
                :next_run_at, :max_attempts, :params_json, :behavior_profile_json
            )
            ON CONFLICT(job_key) DO UPDATE SET
                site_key=excluded.site_key,
                target_url=excluded.target_url,
                job_kind=excluded.job_kind,
                enabled=excluded.enabled,
                priority=excluded.priority,
                schedule_seconds=excluded.schedule_seconds,
                max_attempts=excluded.max_attempts,
                params_json=excluded.params_json,
                behavior_profile_json=excluded.behavior_profile_json,
                status=CASE WHEN excluded.enabled=0 THEN 'disabled' WHEN crawl_jobs.status='disabled' THEN 'pending' ELSE crawl_jobs.status END,
                updated_at=datetime('now')
            """,
            row,
        )
        count += 1
    migrate_configured_scheduler_scope(conn, active_keys)
    if active_keys:
        placeholders = qmarks(active_keys)
        conn.execute(
            f"""
            DELETE FROM crawl_jobs
            WHERE job_key NOT IN ({placeholders})
              AND id NOT IN (SELECT DISTINCT job_id FROM crawl_attempts)
            """,
            sorted(active_keys),
        )
        conn.execute(
            f"UPDATE crawl_jobs SET enabled=0, status='disabled', updated_at=datetime('now') WHERE job_key NOT IN ({placeholders})",
            sorted(active_keys),
        )
    return count


def bootstrap_connection(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any] | None = None,
    config_path: str | Path = DEFAULT_CONFIG,
    sync_content: bool = True,
    sync_scheduler: bool = True,
    sync_jobs: bool = True,
) -> dict[str, Any]:
    conn.execute("PRAGMA foreign_keys = ON")
    platform_count = 0
    avatar_migration: dict[str, Any] | None = None
    topic_relevance_migration: dict[str, Any] | None = None
    unused_metric_columns_migration: dict[str, Any] | None = None
    creator_hash_migration: dict[str, Any] | None = None
    if sync_content:
        (
            platform_count,
            avatar_migration,
            topic_relevance_migration,
            unused_metric_columns_migration,
            creator_hash_migration,
        ) = ensure_content_schema(conn)
    if sync_scheduler:
        ensure_scheduler_schema(conn)
        ensure_xhs_control_schema(conn)
    synced_jobs = 0
    if sync_jobs:
        loaded_config = config if config is not None else load_json(config_path)
        synced_jobs = sync_config_jobs(conn, loaded_config)
    conn.commit()
    return {
        "source_platforms": platform_count,
        "avatar_migration": avatar_migration,
        "topic_relevance_migration": topic_relevance_migration,
        "unused_metric_columns_migration": unused_metric_columns_migration,
        "creator_hash_migration": creator_hash_migration,
        "scheduler_schema": bool(sync_scheduler),
        "synced_jobs": synced_jobs,
    }


def bootstrap_database(
    db_path: str | Path = DEFAULT_DB,
    *,
    config: dict[str, Any] | None = None,
    config_path: str | Path = DEFAULT_CONFIG,
    sync_content: bool = True,
    sync_scheduler: bool = True,
    sync_jobs: bool = True,
) -> dict[str, Any]:
    resolved = ensure_parent(Path(db_path).expanduser())
    with sqlite3.connect(resolved, timeout=BOOTSTRAP_SQLITE_BUSY_TIMEOUT_MS / 1000) as conn:
        result = bootstrap_connection(
            conn,
            config=config,
            config_path=config_path,
            sync_content=sync_content,
            sync_scheduler=sync_scheduler,
            sync_jobs=sync_jobs,
        )
    return {"db": str(resolved), **result}

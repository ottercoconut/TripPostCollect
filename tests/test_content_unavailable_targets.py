"""#258：不可得表的迁移、写入、UPSERT、四种模式排除与手工登记。临时 SQLite，不访问平台。"""

from __future__ import annotations

import json
import signal
import sqlite3
import sys
from importlib import import_module
from pathlib import Path

import pytest

from trippostcollect.application.repair import (
    CONTENT_UNAVAILABLE_CODES_BY_PLATFORM,
    FILL_UNAVAILABLE_CODES,
    post_repair_pagination_evidence,
    record_content_unavailable_targets,
)
from trippostcollect.db.bootstrap import bootstrap_database


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

repair = import_module("repair_post_details")

WEIBO_CODE = "detail_show_unavailable"


def _redirect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(repair, "POST_DETAIL_REPAIR_OUTPUT", tmp_path / "out")
    monkeypatch.setattr(repair, "POST_DETAIL_REPAIR_RUNTIME_ROOT", tmp_path / "rt")
    monkeypatch.setattr(repair, "POST_DETAIL_REPAIR_BACKUP_ROOT", tmp_path / "bk")
    monkeypatch.setattr(repair, "POST_DETAIL_REPAIR_PAUSE_ROOT", tmp_path / "rt" / "pause")


def _open(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _insert(
    conn: sqlite3.Connection,
    platform: str,
    post_id: str,
    *,
    raw: dict | None = None,
    topic_relevant: int = 1,
    profile: str | None = "https://example.invalid/user",
    verified: int | None = 0,
) -> int:
    if platform == "weibo":
        url = f"https://weibo.com/88/{post_id}"
    elif platform == "zhihu":
        url = f"https://www.zhihu.com/question/1/answer/{post_id}"
    else:
        url = f"https://www.douyin.com/note/{post_id}"
    cursor = conn.execute(
        """
        INSERT INTO web_posts(
            platform_key, platform_post_id, author_platform_id, source_type, source_url,
            canonical_url, keyword, captured_at, topic_relevant,
            author_profile_url, author_verified, raw_sample_json
        ) VALUES (?, ?, '88', 'search', ?, ?, '青岛', '2026-01-01T00:00:00+08:00', ?, ?, ?, ?)
        """,
        (
            platform,
            post_id,
            url,
            url,
            topic_relevant,
            profile,
            verified,
            json.dumps(raw if raw is not None else {}, ensure_ascii=False),
        ),
    )
    return int(cursor.lastrowid)


def _mark(conn: sqlite3.Connection, platform: str, post_id: str, code: str, *, run_id: str = "seed") -> None:
    record_content_unavailable_targets(
        conn,
        platform=platform,
        entries=[{"platform_post_id": post_id, "reason_code": code}],
        source="repair:default",
        run_id=run_id,
        confirmed_at="2026-11-01T00:00:00+00:00",
    )


def _rows(db_path: Path) -> list[dict]:
    with _open(db_path) as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM content_unavailable_targets ORDER BY platform_key, platform_post_id"
            )
        ]


def _summary(tmp_path: Path, pattern: str = "*/run_summary.json") -> dict:
    found = sorted((tmp_path / "out").glob(pattern))
    assert len(found) == 1, found
    return json.loads(found[0].read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 迁移


def test_bootstrap_creates_table_and_registers_migration_26(tmp_path: Path) -> None:
    db_path = tmp_path / "m.sqlite"
    bootstrap_database(db_path, sync_jobs=False)
    bootstrap_database(db_path, sync_jobs=False)
    with _open(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(content_unavailable_targets)")}
        migrations = conn.execute(
            "SELECT name FROM schema_migrations WHERE version=26"
        ).fetchall()
        max_version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert {
        "platform_key",
        "platform_post_id",
        "web_post_id",
        "reason_code",
        "source",
        "evidence_json",
        "run_id",
        "first_confirmed_at",
        "last_confirmed_at",
        "authorized_by",
    } <= columns
    assert [row[0] for row in migrations] == ["content_unavailable_targets"]
    # 内容与小红书控制面共用 schema_migrations；后续迁移（如 #257 的 27）只会更大。
    assert max_version >= 26


def test_constraints_unique_manual_authorizer_and_set_null(tmp_path: Path) -> None:
    db_path = tmp_path / "c.sqlite"
    bootstrap_database(db_path, sync_jobs=False)
    with _open(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        post_row = _insert(conn, "weibo", "101")
        _mark(conn, "weibo", "101", WEIBO_CODE)
        conn.commit()
        insert = """
            INSERT INTO content_unavailable_targets(
                platform_key, platform_post_id, reason_code, source,
                first_confirmed_at, last_confirmed_at, authorized_by
            ) VALUES (?, ?, ?, ?, 't', 't', ?)
        """
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("weibo", "101", WEIBO_CODE, "repair:default", None))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("weibo", "102", WEIBO_CODE, "manual", None))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("weibo", "103", WEIBO_CODE, "manual", "  "))
        conn.execute(insert, ("weibo", "104", WEIBO_CODE, "manual", "operator"))
        assert conn.execute(
            "SELECT web_post_id FROM content_unavailable_targets WHERE platform_post_id='101'"
        ).fetchone()[0] == post_row
        conn.execute("DELETE FROM web_posts WHERE id=?", (post_row,))
        assert conn.execute(
            "SELECT web_post_id FROM content_unavailable_targets WHERE platform_post_id='101'"
        ).fetchone()[0] is None


# ---------------------------------------------------------------- 写入与 UPSERT


def test_upsert_keeps_first_confirmed_and_updates_latest(tmp_path: Path) -> None:
    db_path = tmp_path / "u.sqlite"
    bootstrap_database(db_path, sync_jobs=False)
    with _open(db_path) as conn:
        first = record_content_unavailable_targets(
            conn,
            platform="zhihu",
            entries=[{"platform_post_id": "900", "reason_code": "admit_not_found", "evidence": {"a": 1}}],
            source="repair:admit_seen",
            run_id="run-1",
            confirmed_at="2026-11-01T00:00:00+00:00",
        )
        conn.commit()
        _insert(conn, "zhihu", "900")
        second = record_content_unavailable_targets(
            conn,
            platform="zhihu",
            entries=[{"platform_post_id": "900", "reason_code": "admit_redirect_home", "evidence": {"b": 2}}],
            source="repair:admit_seen",
            run_id="run-2",
            confirmed_at="2026-11-02T00:00:00+00:00",
        )
        conn.commit()
    assert first == {"inserted": ["900"], "updated": []}
    assert second == {"inserted": [], "updated": ["900"]}
    [row] = _rows(db_path)
    assert row["first_confirmed_at"] == "2026-11-01T00:00:00+00:00"
    assert row["last_confirmed_at"] == "2026-11-02T00:00:00+00:00"
    assert row["run_id"] == "run-2"
    assert row["reason_code"] == "admit_redirect_home"
    assert json.loads(row["evidence_json"]) == {"b": 2}
    assert row["web_post_id"] is not None
    assert row["authorized_by"] is None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"entries": [{"platform_post_id": "1", "reason_code": "admit_not_found"}]}, "not registered"),
        ({"entries": [{"platform_post_id": "1", "reason_code": WEIBO_CODE, "evidence": {"url": "x"}}]}, "key"),
        (
            {"entries": [{"platform_post_id": "1", "reason_code": WEIBO_CODE, "evidence": {"x": "https://a"}}]},
            "value",
        ),
        ({"source": "manual"}, "authorized_by"),
        ({"source": "elsewhere"}, "source"),
    ],
)
def test_record_rejects_bad_input(tmp_path: Path, kwargs: dict, message: str) -> None:
    db_path = tmp_path / "bad.sqlite"
    bootstrap_database(db_path, sync_jobs=False)
    params = {
        "platform": "weibo",
        "entries": [{"platform_post_id": "1", "reason_code": WEIBO_CODE}],
        "source": "repair:default",
        "run_id": "r",
        "confirmed_at": "2026-11-01T00:00:00+00:00",
    }
    params.update(kwargs)
    with _open(db_path) as conn, pytest.raises(ValueError, match=message):
        record_content_unavailable_targets(conn, **params)
    assert _rows(db_path) == []


def test_pagination_evidence_carries_codes_without_urls() -> None:
    evidence = post_repair_pagination_evidence(
        [{"platform_post_id": "101"}, {"platform_post_id": "102"}],
        platform="weibo",
        successful_identities={"weibo:id:101"},
        target_outcomes=[{
            "platform_post_id": "102",
            "error_code": WEIBO_CODE,
            "evidence_source": "weibo_detail",
            "attempts": 1,
            "retryable": False,
        }],
    )
    assert evidence["unavailable_candidates"] == [{
        "platform_post_id": "102",
        "error_code": WEIBO_CODE,
        "evidence_source": "weibo_detail",
        "attempts": 1,
    }]
    assert "://" not in json.dumps(evidence["unavailable_candidates"])


def test_code_registry_matches_platform_sets() -> None:
    assert CONTENT_UNAVAILABLE_CODES_BY_PLATFORM["douyin"] == FILL_UNAVAILABLE_CODES
    assert CONTENT_UNAVAILABLE_CODES_BY_PLATFORM["weibo"] == {WEIBO_CODE, "detail_not_found"}
    assert {"admit_not_found", "detail_not_found", "detail_redirect_home"} <= CONTENT_UNAVAILABLE_CODES_BY_PLATFORM["zhihu"]


# ---------------------------------------------------------------- 四种模式排除


def _seed_modes(db_path: Path) -> None:
    bootstrap_database(db_path, sync_jobs=False)
    with _open(db_path) as conn:
        for post_id in ("101", "102"):
            _insert(conn, "weibo", post_id, raw={"content_detail_status": "search_payload"})
        for post_id in ("201", "202"):
            _insert(conn, "douyin", post_id, profile=None)
        conn.execute(
            """
            INSERT INTO crawl_jobs(id, job_key, site_key, target_url, job_kind, next_run_at, params_json)
            VALUES (25, 'zhihu-25', 'zhihu', '', 'mediacrawler_search', '2026-01-01T00:00:00', ?)
            """,
            (json.dumps({"keyword": "青岛老城"}, ensure_ascii=False),),
        )
        for post_id in ("301", "302"):
            conn.execute(
                """
                INSERT INTO crawl_discovery_seen_candidates(
                    job_id, platform_key, query_fingerprint, platform_post_id,
                    first_run_id, last_run_id, first_seen_at, last_seen_at
                ) VALUES (25, 'zhihu', 'fp', ?, 'run', 'run', '2020-01-01', '2020-01-01')
                """,
                (post_id,),
            )
        _mark(conn, "weibo", "102", WEIBO_CODE)
        _mark(conn, "douyin", "202", "fill_target_redirected")
        _mark(conn, "zhihu", "302", "admit_not_found")
        # 别的平台同 ID 不影响微博。
        _mark(conn, "zhihu", "101", "admit_not_found")
        conn.commit()


def test_default_and_refresh_all_exclude_unavailable(tmp_path: Path) -> None:
    db_path = tmp_path / "modes.sqlite"
    _seed_modes(db_path)
    for refresh_all in (False, True):
        stats: dict[str, int] = {}
        with _open(db_path) as conn:
            targets, rejected, pending = repair.select_targets(
                conn, platform="weibo", post_ids=[], max_items=0, refresh_all=refresh_all, stats=stats,
            )
            assert [item["platform_post_id"] for item in targets] == ["101"]
            assert rejected == []
            assert pending == 1
            assert stats == {"excluded_unavailable_count": 1}
            assert repair.pending_count(conn, "weibo", refresh_all=refresh_all) == 1
            assert repair.unavailable_pending_count(conn, "weibo", refresh_all=refresh_all) == 1
            assert repair.waived_pending_count(conn, "weibo", refresh_all=refresh_all) == 0


def test_explicit_post_id_is_rejected_as_content_unavailable(tmp_path: Path) -> None:
    db_path = tmp_path / "explicit.sqlite"
    _seed_modes(db_path)
    with _open(db_path) as conn:
        targets, rejected, _pending = repair.select_targets(
            conn, platform="weibo", post_ids=["102"], max_items=0,
        )
        fill_targets, fill_rejected, _ = repair.select_fill_missing_targets(
            conn, post_ids=["202"], max_items=0,
        )
        admit_targets, admit_rejected, _ = repair.select_admit_seen_targets(
            conn, job_ids=[25], post_ids=["302"], max_items=0, exclude_ids=set(),
        )
    for found, refused in ((targets, rejected), (fill_targets, fill_rejected), (admit_targets, admit_rejected)):
        assert found == []
        assert [item["reason"] for item in refused] == ["content_unavailable"]
        assert refused[0]["content_unavailable"]["reason_code"]
        assert refused[0]["content_unavailable"]["first_confirmed_at"] == "2026-11-01T00:00:00+00:00"
    assert repair.all_rejected_targets_excluded(rejected) is True
    assert repair.all_rejected_targets_excluded([{"reason": "missing_original_keyword"}]) is False


def test_fill_missing_and_admit_seen_exclude_unavailable(tmp_path: Path) -> None:
    db_path = tmp_path / "modes2.sqlite"
    _seed_modes(db_path)
    fill_stats: dict[str, int] = {}
    admit_stats: dict[str, int] = {}
    with _open(db_path) as conn:
        fill_targets, fill_rejected, fill_pending = repair.select_fill_missing_targets(
            conn, post_ids=[], max_items=0, stats=fill_stats,
        )
        admit_targets, admit_rejected, admit_pending = repair.select_admit_seen_targets(
            conn, job_ids=[25], post_ids=[], max_items=0, exclude_ids=set(), stats=admit_stats,
        )
        assert repair.pending_count(conn, "douyin", fill_missing=True) == 1
        assert repair.unavailable_pending_count(conn, "douyin", fill_missing=True) == 1
    assert [item["platform_post_id"] for item in fill_targets] == ["201"]
    assert fill_rejected == [] and fill_pending == 1
    assert fill_stats == {"excluded_unavailable_count": 1}
    assert [item["platform_post_id"] for item in admit_targets] == ["301"]
    assert admit_rejected == [] and admit_pending == 1
    assert admit_stats == {"excluded_unavailable_count": 1}


def test_selection_without_table_still_works(tmp_path: Path) -> None:
    db_path = tmp_path / "bare.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE web_posts(
                id INTEGER PRIMARY KEY, platform_key TEXT, platform_post_id TEXT,
                canonical_url TEXT, keyword TEXT, artifact_dir TEXT, published_at TEXT,
                author_followers_count INTEGER, author_display_name TEXT,
                author_platform_id TEXT, author_profile_url TEXT, author_description TEXT,
                raw_sample_json TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO web_posts(platform_key, platform_post_id, canonical_url, keyword, "
            "author_platform_id, raw_sample_json) VALUES ('weibo', '1', '', '青岛', '88', '{}')"
        )
    stats: dict[str, int] = {}
    with _open(db_path) as conn:
        targets, _rejected, pending = repair.select_targets(
            conn, platform="weibo", post_ids=[], max_items=0, stats=stats,
        )
        assert repair.pending_count(conn, "weibo") == 1
        assert repair.unavailable_pending_count(conn, "weibo") == 0
    assert len(targets) == 1 and pending == 1
    assert stats == {"excluded_unavailable_count": 0}


# ---------------------------------------------------------------- main()：dry-run、写入、中断


def _weibo_argv(db_path: Path, *extra: str) -> list[str]:
    return [
        "repair_post_details.py", "--platform", "weibo", "--db", str(db_path),
        "--keyword", "青岛旅游", "--headless", *extra,
    ]


def _weibo_child(path: Path, unavailable: list[str]) -> dict:
    path.write_text(json.dumps({
        "import_completion_met": False,
        "formal_validation": {
            "stop_reason": "repair_no_valid_detail",
            "valid_total_count": 0,
            "skipped_candidate_failures": [],
        },
        "pagination_evidence": {
            "unavailable_candidate_ids": unavailable,
            "unavailable_candidate_count": len(unavailable),
            "unavailable_candidates": [
                {
                    "platform_post_id": post_id,
                    "error_code": WEIBO_CODE,
                    "evidence_source": "weibo_detail",
                    "attempts": 1,
                    "evidence": {"navigation_status": 200, "show_request_failures": 0},
                }
                for post_id in unavailable
            ],
        },
    }), encoding="utf-8")
    return {
        "returncode": 2,
        "stdout": json.dumps({"summary": str(path)}),
        "stderr": "",
        "interrupt_signum": None,
    }


def _seed_weibo(db_path: Path, post_ids: tuple[str, ...]) -> None:
    bootstrap_database(db_path, sync_jobs=False)
    with _open(db_path) as conn:
        for post_id in post_ids:
            _insert(conn, "weibo", post_id, raw={"content_detail_status": "search_payload"})
        conn.commit()


def test_dry_run_plans_exclusion_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "dry.sqlite"
    _seed_weibo(db_path, ("101", "102"))
    with _open(db_path) as conn:
        _mark(conn, "weibo", "102", WEIBO_CODE)
        conn.commit()
    before = _rows(db_path)
    _redirect(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", _weibo_argv(db_path, "--dry-run"))
    monkeypatch.setattr(repair, "run_repair_child", lambda *_a, **_k: pytest.fail("dry-run ran a child"))
    assert repair.main() == 0
    summary = _summary(tmp_path)
    assert summary["status"] == "planned"
    assert summary["excluded_unavailable_count"] == 1
    assert summary["plan"]["excluded_unavailable_count"] == 1
    assert summary["plan"]["unavailable_source"] == "repair:default"
    assert summary["plan"]["target_count"] == 1
    assert summary["plan"]["initial_pending_count"] == 1
    assert _rows(db_path) == before


def test_weibo_run_records_unavailable_then_next_run_excludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "run.sqlite"
    _seed_weibo(db_path, ("101", "102"))
    _redirect(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", _weibo_argv(db_path))
    monkeypatch.setattr(
        repair, "run_repair_child", lambda *_a, **_k: _weibo_child(tmp_path / "child.json", ["101", "102"]),
    )
    assert repair.main() == 0
    summary = _summary(tmp_path)
    assert summary["status"] == "completed"
    assert summary["unavailable_record"]["recorded_count"] == 2
    assert summary["unavailable_record"]["source"] == "repair:default"
    assert summary["remaining_pending_count"] == 0
    assert summary["remaining_excluded_unavailable_count"] == 2
    rows = _rows(db_path)
    assert [(row["platform_post_id"], row["reason_code"], row["source"]) for row in rows] == [
        ("101", WEIBO_CODE, "repair:default"),
        ("102", WEIBO_CODE, "repair:default"),
    ]
    assert all(row["run_id"] == summary["run_id"] and row["web_post_id"] for row in rows)
    evidence = json.loads(rows[0]["evidence_json"])
    assert evidence["error_code"] == WEIBO_CODE
    assert evidence["detail"]["navigation_status"] == 200
    assert "://" not in rows[0]["evidence_json"]
    state = json.loads(Path(summary["execution_state"]).read_text(encoding="utf-8"))
    assert "post_detail_repair_unavailable_recorded" in json.dumps(state)

    # 下一轮：显式指定也只得到 content_unavailable 的 rejected，按空操作完成。
    for path in (tmp_path / "out").glob("*/run_summary.json"):
        path.unlink()
    monkeypatch.setattr(sys, "argv", _weibo_argv(db_path, "--post-id", "101"))
    monkeypatch.setattr(repair, "run_repair_child", lambda *_a, **_k: pytest.fail("excluded target was visited"))
    assert repair.main() == 0
    again = _summary(tmp_path)
    assert again["status"] == "completed"
    assert again["no_op_reason"] == "no_actionable_repair_targets_all_excluded"
    assert again["rejected_sample"][0]["reason"] == "content_unavailable"
    assert again["excluded_unavailable_count"] == 1


def test_interrupt_keeps_confirmations_from_finished_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "intr.sqlite"
    _seed_weibo(db_path, ("101", "102"))
    _redirect(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", _weibo_argv(db_path, "--batch-size", "1"))
    calls = {"n": 0}

    def fake_child(*_args: object, **_kwargs: object) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            return _weibo_child(tmp_path / "child-1.json", ["101"])
        return {
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "interrupt_signum": signal.SIGTERM,
            "forced_termination": False,
            "launched": True,
            "killed_groups": [],
            "logs": {},
        }

    monkeypatch.setattr(repair, "run_repair_child", fake_child)
    assert repair.main() == 2
    summary = _summary(tmp_path)
    assert summary["status"] == "failed"
    assert summary["error"].startswith("runtime_failed:operator_interrupt")
    assert summary["unavailable_record"]["recorded_ids_sample"] == ["101"]
    assert [row["platform_post_id"] for row in _rows(db_path)] == ["101"]


def test_runtime_blocked_batch_is_not_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "blocked.sqlite"
    _seed_weibo(db_path, ("101",))
    _redirect(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", _weibo_argv(db_path))

    def fake_child(*_args: object, **_kwargs: object) -> dict:
        child = _weibo_child(tmp_path / "child.json", ["101"])
        payload = json.loads((tmp_path / "child.json").read_text(encoding="utf-8"))
        payload["formal_validation"]["stop_reason"] = "login_required"
        (tmp_path / "child.json").write_text(json.dumps(payload), encoding="utf-8")
        return child

    monkeypatch.setattr(repair, "run_repair_child", fake_child)
    assert repair.main() == 2
    summary = _summary(tmp_path)
    assert summary["unavailable_record"]["recorded_count"] == 0
    assert _rows(db_path) == []


def test_douyin_fill_records_unavailable_with_fill_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "fill.sqlite"
    bootstrap_database(db_path, sync_jobs=False)
    with _open(db_path) as conn:
        _insert(conn, "douyin", "201", profile=None)
        conn.commit()
    _redirect(monkeypatch, tmp_path)
    child_path = tmp_path / "child.json"
    child_path.write_text(json.dumps({
        "import_completion_met": False,
        "formal_validation": {"stop_reason": "repair_no_valid_detail", "skipped_candidate_failures": []},
        "records": [{
            "platform": "douyin",
            "fill_observations": [{
                "platform_post_id": "201",
                "kind": "unavailable",
                "error_code": "fill_target_redirected",
                "landing_shape": "www.douyin.com/",
            }],
            "output": {"content_visit_paths": []},
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(repair, "run_repair_child", lambda *_a, **_k: {
        "returncode": 0, "stdout": json.dumps({"summary": str(child_path)}), "stderr": "", "interrupt_signum": None,
    })
    monkeypatch.setattr(
        sys, "argv", ["repair_post_details.py", "--platform", "douyin", "--fill-missing", "--db", str(db_path)],
    )
    assert repair.main() == 0
    [row] = _rows(db_path)
    assert (row["platform_post_id"], row["reason_code"], row["source"]) == (
        "201", "fill_target_redirected", "repair:fill_missing",
    )
    assert "landing" not in row["evidence_json"]


def test_zhihu_admit_records_unavailable_without_web_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "admit.sqlite"
    _seed_modes(db_path)
    _redirect(monkeypatch, tmp_path)
    child_path = tmp_path / "child.json"
    child_path.write_text(json.dumps({
        "import_completion_met": False,
        "formal_validation": {"stop_reason": "repair_no_valid_detail", "valid_total_count": 0,
                              "skipped_candidate_failures": []},
        "pagination_evidence": {
            "unavailable_candidate_ids": ["301"],
            "unavailable_candidates": [{
                "platform_post_id": "301", "error_code": "admit_redirect_home",
                "evidence_source": "zhihu_admit", "attempts": 1,
            }],
        },
    }), encoding="utf-8")
    monkeypatch.setattr(repair, "run_repair_child", lambda *_a, **_k: {
        "returncode": 2, "stdout": json.dumps({"summary": str(child_path)}), "stderr": "", "interrupt_signum": None,
    })
    monkeypatch.setattr(sys, "argv", [
        "repair_post_details.py", "--platform", "zhihu", "--db", str(db_path), "--admit-seen",
        "--admit-seen-job", "25", "--headless",
    ])
    assert repair.main() == 0
    summary = _summary(tmp_path)
    assert summary["excluded_unavailable_count"] == 1
    row = next(item for item in _rows(db_path) if item["platform_post_id"] == "301")
    assert (row["platform_key"], row["source"], row["web_post_id"]) == ("zhihu", "repair:admit_seen", None)


# ---------------------------------------------------------------- 手工登记


def _ids_file(tmp_path: Path, ids: list[str]) -> Path:
    path = tmp_path / "ids.json"
    path.write_text(json.dumps(ids), encoding="utf-8")
    return path


def test_manual_record_dry_run_then_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "manual.sqlite"
    _seed_weibo(db_path, ("101",))
    with _open(db_path) as conn:
        _mark(conn, "weibo", "101", WEIBO_CODE, run_id="earlier")
        conn.commit()
    _redirect(monkeypatch, tmp_path)
    ids_path = _ids_file(tmp_path, ["101", "555"])
    argv = [
        "repair_post_details.py", "--platform", "weibo", "--db", str(db_path),
        "--record-unavailable-ids-file", str(ids_path),
        "--unavailable-code", WEIBO_CODE, "--authorized-by", "operator",
    ]
    monkeypatch.setattr(repair, "run_repair_child", lambda *_a, **_k: pytest.fail("manual entry ran a child"))

    monkeypatch.setattr(sys, "argv", [*argv, "--dry-run"])
    assert repair.main() == 0
    planned = _summary(tmp_path)
    assert planned["status"] == "planned"
    assert (planned["planned_insert_count"], planned["planned_update_count"]) == (1, 1)
    assert planned["without_web_post_count"] == 1
    assert [row["source"] for row in _rows(db_path)] == ["repair:default"]

    for path in (tmp_path / "out").glob("*/run_summary.json"):
        path.unlink()
    monkeypatch.setattr(sys, "argv", argv)
    assert repair.main() == 0
    done = _summary(tmp_path)
    assert done["status"] == "completed"
    assert done["platform_access"] is False
    assert (done["inserted_count"], done["updated_count"]) == (1, 1)
    assert Path(done["backup"]["path"]).is_file()
    rows = {row["platform_post_id"]: row for row in _rows(db_path)}
    assert rows["101"]["first_confirmed_at"] == "2026-11-01T00:00:00+00:00"
    assert rows["101"]["source"] == "manual"
    assert rows["101"]["authorized_by"] == "operator"
    assert rows["101"]["web_post_id"] is not None
    assert rows["555"]["web_post_id"] is None
    assert rows["555"]["run_id"] == done["run_id"]
    assert json.loads(rows["555"]["evidence_json"])["id_count"] == 2


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--unavailable-code", "admit_not_found", "--authorized-by", "op"], "not registered"),
        (["--unavailable-code", WEIBO_CODE], "--authorized-by"),
        (["--authorized-by", "op"], "--unavailable-code"),
        (["--unavailable-code", WEIBO_CODE, "--authorized-by", "op", "--refresh-all"], "--refresh-all"),
        (["--unavailable-code", WEIBO_CODE, "--authorized-by", "op", "--post-id", "1"], "--post-id"),
    ],
)
def test_manual_record_argument_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str], message: str,
) -> None:
    db_path = tmp_path / "args.sqlite"
    _seed_weibo(db_path, ())
    _redirect(monkeypatch, tmp_path)
    ids_path = _ids_file(tmp_path, ["1"])
    monkeypatch.setattr(sys, "argv", [
        "repair_post_details.py", "--platform", "weibo", "--db", str(db_path),
        "--record-unavailable-ids-file", str(ids_path), *extra,
    ])
    with pytest.raises(SystemExit, match=message):
        repair.main()
    assert _rows(db_path) == []


def test_unavailable_flags_require_ids_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", [
        "repair_post_details.py", "--platform", "weibo", "--db", str(tmp_path / "x.sqlite"),
        "--unavailable-code", WEIBO_CODE,
    ])
    with pytest.raises(SystemExit, match="require --record-unavailable-ids-file"):
        repair.main()


def test_manual_record_douyin_does_not_need_fill_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "dy.sqlite"
    bootstrap_database(db_path, sync_jobs=False)
    _redirect(monkeypatch, tmp_path)
    ids_path = _ids_file(tmp_path, ["7000"])
    monkeypatch.setattr(sys, "argv", [
        "repair_post_details.py", "--platform", "douyin", "--db", str(db_path),
        "--record-unavailable-ids-file", str(ids_path),
        "--unavailable-code", "fill_target_not_in_post_list", "--authorized-by", "op",
    ])
    assert repair.main() == 0
    [row] = _rows(db_path)
    assert (row["platform_key"], row["source"]) == ("douyin", "manual")

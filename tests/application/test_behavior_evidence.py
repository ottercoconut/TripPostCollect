"""结构化抓取的行为证据与校验。"""

from __future__ import annotations

from trippostcollect.application import collection as t11_collection
from trippostcollect.artifacts.evidence import write_evidence

import asyncio
import json
import sys
from contextlib import contextmanager
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest



ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

mediacrawler_crawl = import_module("mediacrawler_crawl")
xhs_behavior = import_module("trippostcollect.platforms.xhs.behavior")
runtime_behavior = import_module("trippostcollect.runtime.behavior")
human_flow = import_module("trippostcollect.runtime.human_flow")
human_pointer = import_module("trippostcollect.runtime.human_pointer")
SHORT_TEXT_BLOCKS_MARKER = import_module("trippostcollect.runtime.visible_text").SHORT_TEXT_BLOCKS_MARKER


def _fork_behavior_adapter():
    spec = spec_from_file_location(
        "t04_behavior_adapter", ROOT / "tools/MediaCrawler/tools/trippostcollect_behavior.py",
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def valid_fingerprint(*, webdriver=False) -> dict:
    return {
        "webdriver": webdriver,
        "languages": ["zh-CN", "zh"],
        "platform": "MacIntel",
        "user_agent": "test-agent",
        "hardware_concurrency": 8,
        "device_memory": 8,
        "max_touch_points": 0,
        "viewport": {"width": 1440, "height": 900, "device_pixel_ratio": 2},
        "window_size": {"outer_width": 1450, "outer_height": 863},
        "screen": {"width": 1470, "height": 956, "avail_width": 1470, "avail_height": 863},
        "visibility_state": "visible",
    }


def valid_xhs_events() -> list[dict]:
    return [
        {"event": "pause"},
        {"event": "mouse_moves"},
        {"event": "wheel_scroll", "effect_observed": True},
        {
            "event": "human_scroll_complete",
            "intent": "list",
            "passes": 1,
            "effective_passes": 1,
        },
    ]


def valid_xhs_evidence() -> dict:
    return {
        "status": "completed",
        "profile": "xhs_guarded",
        "events": valid_xhs_events(),
        "runtime_fingerprint": valid_fingerprint(),
        "page_readiness": {"ready": True},
        "initial_visible_markers": {},
        "visible_markers": {},
    }


def test_latest_platform_result_counts_ignore_prior_failed_resume_record() -> None:
    counts = mediacrawler_crawl.latest_platform_result_counts(
        [
            {"platform": "bilibili", "status": "failed", "ok": False},
            {"platform": "bilibili", "status": "completed", "ok": True},
            {"platform": "weibo", "status": "skipped_video_only", "ok": True},
        ],
        ["bilibili", "weibo"],
    )

    assert counts == {
        "ok_count": 2,
        "skipped_video_only_count": 1,
        "failed_count": 0,
    }


def test_failed_process_cannot_be_classified_as_success_when_output_exists(
) -> None:
    exit_code = mediacrawler_crawl.effective_attempt_exit_code(
        {
            "status": "completed",
            "ok": True,
            "run": {"returncode": 1},
        }
    )

    assert exit_code == 1


def test_xhs_sms_terminal_failure_runs_one_platform_session_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    @contextmanager
    def fake_guard(*args, **kwargs):
        yield {}

    def fake_run(
        platform_key,
        args,
        batch_dir,
        *,
        runtime_reporter=None,
        ports,
    ):
        nonlocal calls
        assert runtime_reporter is None
        calls += 1
        return {
            "platform": platform_key,
            "label": "小红书",
            "status": "failed",
            "ok": False,
            "behavior_evidence": {
                "visible_markers": {"sms_verification_terminal": True}
            },
            "run": {
                "returncode": 1,
                "stdout_tail": "",
                "stderr_tail": "Navigation timeout",
            },
            "output": {},
        }

    monkeypatch.setattr(t11_collection, "site_request_guard", fake_guard)
    monkeypatch.setattr(
        t11_collection,
        "clear_site_policy_state",
        lambda site_key: {},
    )
    monkeypatch.setattr(t11_collection, "_run_platform_without_policy", fake_run)

    record = mediacrawler_crawl.run_platform(
        "xhs",
        SimpleNamespace(keyword="青岛旅行"),
        tmp_path,
    )

    assert calls == 1
    assert record["failure_classification"] == {
        "status": "blocked",
        "failure_type": "sms_verification_terminal",
        "retryable": False,
        "wait_seconds": 0,
        "reason": "xhs_sms_verification_terminal",
    }
    assert "cooldown_event" not in record


class FakeLocator:
    def __init__(self, text: str) -> None:
        self.text = text

    async def inner_text(self, timeout: int) -> str:
        return self.text


class FakeFrame:
    def __init__(self, text: str) -> None:
        self.text = text

    def locator(self, selector: str) -> FakeLocator:
        assert selector == "body"
        return FakeLocator(self.text)


class FakePage:
    def __init__(
        self,
        text: str = "正常搜索内容",
        *,
        card_count: int = 1,
        profile_count: int = 1,
        url: str = "https://example.test/search",
        login_control_visible: bool = False,
    ) -> None:
        self.url = url
        self.text = text
        self.card_count = card_count
        self.profile_count = profile_count
        self.login_control_visible = login_control_visible
        self.brought_to_front = 0
        self.goto_calls: list[str] = []
        self.main_frame = FakeFrame(text)
        self.frames = [self.main_frame]
        self.text_blocks: list[dict] | None = None

    def locator(self, selector: str) -> FakeLocator:
        assert selector == "body"
        return FakeLocator(self.text)

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if SHORT_TEXT_BLOCKS_MARKER in script:
            # 默认把每个词当成页面上一个独立的短元素；需要卡片或长段落时由测试给出 text_blocks。
            if self.text_blocks is not None:
                return list(self.text_blocks)
            return [{"text": word, "user_content": False} for word in self.text.split()]
        if 'querySelectorAll("a, button' in script:
            return self.login_control_visible
        if "card_count:" in script:
            return {
                "card_count": self.card_count,
                "profile_count": self.profile_count,
            }
        return valid_fingerprint()

    async def screenshot(self, path: str, full_page: bool, timeout: int, animations: str) -> None:
        Path(path).write_bytes(b"png")

    async def bring_to_front(self) -> None:
        self.brought_to_front += 1

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.goto_calls.append(url)
        self.url = url


@pytest.mark.asyncio
async def test_xhs_bare_visible_login_control_blocks_search_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(xhs_behavior, "XHS_CONTINUITY_VERIFY_POLL_SECONDS", 0.001)
    monkeypatch.setattr(xhs_behavior, "XHS_CONTINUITY_VERIFY_WAIT_SECONDS", 0.01)
    page = FakePage(
        "创作中心 发现 通知 消息 登录 热门内容",
        card_count=90,
        profile_count=30,
        url="https://www.xiaohongshu.com/search_result?keyword=test",
        login_control_visible=True,
    )

    visible_text, markers = await runtime_behavior.visible_page_state(page)
    readiness = await xhs_behavior.wait_for_xhs_search_ready(page, [])

    assert "登录" in visible_text
    assert markers["login_required"] is True
    assert readiness["ready"] is False
    assert readiness["reason"] == "login_required"


async def fake_dwell_on_list(page, profile, log, *, list_area=None) -> None:
    log.extend(
        [
            {"event": "pause", "reason": "list_dwell_initial", "seconds": 1.0},
            {"event": "mouse_moves", "count": 3},
            {"event": "wheel_scroll", "delta_y": 500, "effect_observed": True},
            {
                "event": "human_scroll_complete",
                "intent": "list",
                "passes": 1,
                "effective_passes": 1,
            },
        ]
    )


@pytest.mark.asyncio
async def test_behavior_stage_writes_complete_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_behavior, "dwell_on_list", fake_dwell_on_list)
    evidence_path = tmp_path / "behavior.json"

    evidence = await runtime_behavior.run_page_behavior(
        FakePage(),
        platform_key="weibo",
        evidence_path=evidence_path,
        write_evidence=write_evidence,
    )

    assert runtime_behavior.behavior_evidence_valid(evidence) is True
    assert evidence["runtime_fingerprint"] == valid_fingerprint()
    assert json.loads(evidence_path.read_text())["status"] == "completed"
    assert evidence_path.with_suffix(".png").is_file()


@pytest.mark.asyncio
async def test_xhs_search_verification_wait_keeps_page_open_until_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = iter(
        [
            (
                "Scan with logged-in REDnote App",
                {
                    "platform_security_limit": False,
                    "captcha_or_verify": True,
                    "rate_limited": False,
                    "blocked": False,
                    "login_required": False,
                },
            ),
            (
                "正常搜索内容",
                {
                    "platform_security_limit": False,
                    "captcha_or_verify": False,
                    "rate_limited": False,
                    "blocked": False,
                    "login_required": False,
                },
            ),
        ]
    )

    async def changing_page_state(page):
        return next(states)

    monkeypatch.setattr(xhs_behavior, "visible_page_state", changing_page_state)
    monkeypatch.setattr(xhs_behavior, "XHS_CONTINUITY_VERIFY_POLL_SECONDS", 0.001)
    page = FakePage(card_count=1, profile_count=1)
    events: list[dict] = []

    readiness = await xhs_behavior.wait_for_xhs_search_ready(page, events)

    assert readiness["ready"] is True
    assert page.brought_to_front == 1
    assert readiness["operator_verification_events"][0]["status"] == "completed"
    assert readiness["operator_verification_events"][0]["initial_challenge"] == "captcha_or_verify"


@pytest.mark.asyncio
async def test_xhs_search_login_wait_stops_on_sms_terminal_without_reopening_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = iter(
        [
            (
                "手机号登录 获取验证码",
                {
                    "sms_verification_terminal": False,
                    "captcha_or_verify": False,
                    "rate_limited": False,
                    "blocked": False,
                    "login_required": True,
                },
            ),
            (
                "SMS Verification Parameter error",
                {
                    "sms_verification_terminal": True,
                    "captcha_or_verify": False,
                    "rate_limited": False,
                    "blocked": False,
                    "login_required": False,
                },
            ),
        ]
    )

    async def changing_page_state(page):
        return next(states)

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(xhs_behavior, "visible_page_state", changing_page_state)
    monkeypatch.setattr(xhs_behavior.asyncio, "sleep", no_sleep)
    page = FakePage(url="https://www.xiaohongshu.com/login")

    readiness = await xhs_behavior.wait_for_xhs_search_ready(page, [])

    verification = readiness["operator_verification_events"][0]
    assert readiness["ready"] is False
    assert readiness["reason"] == "sms_verification_terminal"
    assert verification["status"] == "failed"
    assert verification["error"] == (
        "sms_verification_terminal_during_operator_verification"
    )
    assert page.brought_to_front == 1
    assert page.goto_calls == []


@pytest.mark.asyncio
async def test_visible_challenge_fails_behavior_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_behavior, "dwell_on_list", fake_dwell_on_list)
    monkeypatch.setattr(xhs_behavior, "XHS_CONTINUITY_VERIFY_POLL_SECONDS", 0.001)
    monkeypatch.setattr(xhs_behavior, "XHS_CONTINUITY_VERIFY_WAIT_SECONDS", 0.1)
    evidence_path = tmp_path / "behavior.json"

    with pytest.raises(RuntimeError, match="captcha_or_verify_detected"):
        await runtime_behavior.run_page_behavior(
            FakePage("请完成安全验证"),
            platform_key="xhs",
            evidence_path=evidence_path,
            profile_name="xhs_guarded",
            write_evidence=write_evidence,
            xhs_search_ready=xhs_behavior.wait_for_xhs_search_ready,
            xhs_list_area=xhs_behavior.xhs_list_area,
        )

    evidence = json.loads(evidence_path.read_text())
    assert evidence["status"] == "failed"
    assert any(event["event"] == "page_readiness_check" for event in evidence["events"])
    assert evidence["initial_visible_markers"]["captcha_or_verify"] is True
    assert evidence["visible_markers"]["captcha_or_verify"] is True
    assert evidence["operator_verification_events"][0]["status"] == "failed"
    assert runtime_behavior.behavior_evidence_valid(evidence) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "url"),
    [
        ("安全限制 Account exception, please retry later 300011", "https://www.xiaohongshu.com/explore"),
        ("", "https://www.xiaohongshu.com/website-login/error?redirectPath=%2Fuser%2Fprofile%2Fabc"),
    ],
)
async def test_xhs_platform_security_limit_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    url: str,
) -> None:
    monkeypatch.setattr(runtime_behavior, "dwell_on_list", fake_dwell_on_list)
    evidence_path = tmp_path / "behavior.json"
    page = FakePage(text)
    page.url = url

    with pytest.raises(RuntimeError, match="platform_security_limit_detected"):
        await runtime_behavior.run_page_behavior(
            page,
            platform_key="xhs",
            evidence_path=evidence_path,
            profile_name="xhs_guarded",
            write_evidence=write_evidence,
            xhs_search_ready=xhs_behavior.wait_for_xhs_search_ready,
            xhs_list_area=xhs_behavior.xhs_list_area,
        )

    evidence = json.loads(evidence_path.read_text())
    assert evidence["status"] == "failed"
    assert evidence["challenge"] == "platform_security_limit"
    assert evidence["visible_markers"]["platform_security_limit"] is True
    assert runtime_behavior.behavior_evidence_valid(evidence) is False


@pytest.mark.asyncio
async def test_non_xhs_retry_text_does_not_set_xhs_security_limit() -> None:
    page = FakePage("Account exception, please retry later")
    page.url = "https://example.test/search"

    _, markers = await runtime_behavior.visible_page_state(page)

    assert markers["platform_security_limit"] is False


@pytest.mark.asyncio
async def test_xhs_captcha_url_is_a_visible_verification_challenge() -> None:
    page = FakePage("Scan with logged-in REDnote App", card_count=0, profile_count=0)
    page.url = "https://www.xiaohongshu.com/website-login/captcha?verifyUuid=test"

    _, markers = await runtime_behavior.visible_page_state(page)

    assert markers["captcha_or_verify"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("main_text", "frame_text"),
    [
        ("SMS Verification Parameter error Refresh", ""),
        ("短信验证：参数错误，请刷新", ""),
        ("今日短信验证码次数已达上限", ""),
        ("Daily SMS quota exhausted", ""),
        ("正常搜索内容", "SMS verification requests are too frequent"),
    ],
)
async def test_xhs_sms_terminal_challenge_is_detected_in_page_or_frame(
    main_text: str,
    frame_text: str,
) -> None:
    page = FakePage(main_text, url="https://www.xiaohongshu.com/explore")
    if frame_text:
        page.frames.append(FakeFrame(frame_text))

    text, markers = await runtime_behavior.visible_page_state(page)

    assert "SMS" in text or "短信" in text
    assert markers["sms_verification_terminal"] is True
    assert (
        runtime_behavior.visible_challenge(markers)
        == "sms_verification_terminal"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "SMS Verification Enter verification code",
        "Parameter error while parsing an unrelated query",
        "今天可以获取验证码",
        "频繁旅行不代表请求验证码受限",
    ],
)
async def test_similar_xhs_sms_text_is_not_a_terminal_challenge(text: str) -> None:
    page = FakePage(text, url="https://www.xiaohongshu.com/explore")

    _, markers = await runtime_behavior.visible_page_state(page)

    assert markers["sms_verification_terminal"] is False


@pytest.mark.asyncio
async def test_xhs_nested_security_frame_prioritizes_rate_limit() -> None:
    page = FakePage("正常搜索内容")
    page.url = "https://www.xiaohongshu.com/search_result?keyword=青岛八大关"
    page.frames.append(
        FakeFrame("Security Verification Requests too frequent. Try again after 1 minute.")
    )

    text, markers = await runtime_behavior.visible_page_state(page)

    assert "Requests too frequent" in text
    assert markers["captcha_or_verify"] is True
    assert markers["rate_limited"] is True
    assert runtime_behavior.visible_challenge(markers) == "rate_limited"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://www.xiaohongshu.com/search_result?keyword=青岛",
        "https://s.weibo.com/weibo?q=青岛&nodup=1",
        "https://www.douyin.com/search/青岛",
    ],
)
async def test_card_titles_and_long_text_with_blocking_words_are_not_challenges(url: str) -> None:
    # #253：卡片标题与正文长段落里的“安全限制”“访问频繁”“验证码”“请先登录”不触发阻断。
    page = FakePage("", url=url)
    page.text_blocks = [
        {"text": "发现", "user_content": False},
        {"text": "账号异常怎么申诉？安全限制解除经验", "user_content": True},
        {"text": "景区访问频繁排队，请先登录小程序预约", "user_content": True},
        {"text": "人机验证 captcha 一直过不去", "user_content": True},
        {
            "text": "青岛八大关攻略：门口拒绝访问的黄牛很多，有人让你提供图形验证码就是诈骗，访问过于频繁会被限流。",
            "user_content": False,
        },
    ]

    text, markers = await runtime_behavior.visible_page_state(page)

    assert "安全限制" not in text and "验证码" not in text
    assert runtime_behavior.visible_challenge(markers) == ""
    assert not any(markers.values())


@pytest.mark.asyncio
async def test_short_standalone_verification_code_line_is_not_a_challenge() -> None:
    # 「需要验证码」不含行为阶段的验证/登录/频控短语，单独成行也不判阻断。
    page = FakePage("", url="https://www.zhihu.com/question/1/answer/2")
    page.text_blocks = [{"text": "需要验证码", "user_content": False}]

    _, markers = await runtime_behavior.visible_page_state(page)

    assert runtime_behavior.visible_challenge(markers) == ""
    assert not any(markers.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blocks", "challenge"),
    [
        (["安全限制", "账号异常，请稍后重试"], "platform_security_limit"),
        (["请完成安全验证"], "captcha_or_verify"),
        (["访问过于频繁，请稍后再试"], "rate_limited"),
        (["请先登录"], "login_required"),
    ],
)
async def test_short_prompt_outside_cards_is_still_a_challenge(blocks: list[str], challenge: str) -> None:
    page = FakePage("", url="https://www.xiaohongshu.com/search_result?keyword=青岛")
    page.text_blocks = [
        {"text": "账号异常怎么申诉？", "user_content": True},
        *({"text": text, "user_content": False} for text in blocks),
    ]

    _, markers = await runtime_behavior.visible_page_state(page)

    assert runtime_behavior.visible_challenge(markers) == challenge


@pytest.mark.asyncio
async def test_child_frame_text_is_still_read_whole() -> None:
    # 子 frame 不受短块阈值限制：461/471 验证页的英文长提示照常命中。
    page = FakePage("", url="https://www.xiaohongshu.com/search_result?keyword=青岛")
    page.text_blocks = [{"text": "账号异常怎么申诉？", "user_content": True}]
    page.frames.append(FakeFrame("Security Verification Requests too frequent. Try again after 1 minute."))

    _, markers = await runtime_behavior.visible_page_state(page)

    assert markers["rate_limited"] is True
    assert markers["platform_security_limit"] is False


@pytest.mark.asyncio
async def test_xhs_login_url_is_a_visible_login_challenge() -> None:
    page = FakePage("", card_count=0, profile_count=0)
    page.url = "https://www.xiaohongshu.com/login?redirectPath=%2Fuser%2Fprofile%2Fauthor"

    _, markers = await runtime_behavior.visible_page_state(page)

    assert markers["login_required"] is True


@pytest.mark.asyncio
async def test_xhs_retry_later_without_account_exception_is_not_security_limit() -> None:
    page = FakePage("Please retry later")
    page.url = "https://www.xiaohongshu.com/explore"

    _, markers = await runtime_behavior.visible_page_state(page)

    assert markers["platform_security_limit"] is False


@pytest.mark.asyncio
async def test_xhs_platform_security_limit_writer_preserves_page_evidence(tmp_path: Path) -> None:
    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    page = FakePage("安全限制 Account exception, please retry later 300011")
    page.url = "https://www.xiaohongshu.com/website-login/error?redirectPath=%2Fuser%2Fprofile%2Fabc"
    markers = {
        "platform_security_limit": True,
        "captcha_or_verify": False,
        "rate_limited": False,
        "blocked": False,
        "login_required": False,
    }

    event = await xhs_behavior.record_xhs_platform_security_limit(
        page,
        evidence_path=evidence_path,
        stage="creator_profile:abc:arrival",
        visible_text_sample=page.text,
        visible_markers=markers,
        write_evidence=write_evidence,
    )

    evidence = json.loads(evidence_path.read_text())
    assert evidence["status"] == "failed"
    assert evidence["challenge"] == "platform_security_limit"
    assert evidence["platform_security_limit_events"] == [event]
    assert event["classification"] == "platform_security_limit"
    assert event["observed_error_code"] == "300011"
    assert event["url"] == page.url
    assert Path(event["screenshot"]).is_file()


@pytest.mark.asyncio
async def test_xhs_url_only_security_limit_does_not_invent_error_code(tmp_path: Path) -> None:
    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    page = FakePage("")
    page.url = "https://www.xiaohongshu.com/website-login/error?redirectPath=%2Fuser%2Fprofile%2Fabc"
    markers = {
        "platform_security_limit": True,
        "captcha_or_verify": False,
        "rate_limited": False,
        "blocked": False,
        "login_required": False,
    }

    event = await xhs_behavior.record_xhs_platform_security_limit(
        page,
        evidence_path=evidence_path,
        stage="creator_profile:abc:arrival",
        visible_text_sample="",
        visible_markers=markers,
        write_evidence=write_evidence,
    )

    assert event["classification"] == "platform_security_limit"
    assert event["observed_error_code"] == ""


@pytest.mark.asyncio
async def test_xhs_dwell_stops_when_rate_limit_appears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = 0

    async def changing_page_state(page):
        nonlocal checks
        checks += 1
        if checks <= 2:
            return "正常搜索内容", {
                "captcha_or_verify": False,
                "rate_limited": False,
                "blocked": False,
                "login_required": False,
            }
        return "请求过于频繁", {
            "captcha_or_verify": False,
            "rate_limited": True,
            "blocked": False,
            "login_required": False,
        }

    async def blocking_dwell(page, profile, log, *, list_area) -> None:
        log.append({"event": "pause", "reason": "list_dwell_initial", "seconds": 60.0})
        await asyncio.Event().wait()

    monkeypatch.setattr(xhs_behavior, "visible_page_state", changing_page_state)
    monkeypatch.setattr(runtime_behavior, "visible_page_state", changing_page_state)
    monkeypatch.setattr(runtime_behavior, "dwell_on_list", blocking_dwell)
    monkeypatch.setattr(runtime_behavior, "XHS_VISIBLE_CHECK_INTERVAL_SECONDS", 0.001)
    evidence_path = tmp_path / "behavior.json"

    with pytest.raises(RuntimeError, match="rate_limited_detected"):
        await runtime_behavior.run_page_behavior(
            FakePage(),
            platform_key="xhs",
            evidence_path=evidence_path,
            profile_name="xhs_guarded",
            write_evidence=write_evidence,
            xhs_search_ready=xhs_behavior.wait_for_xhs_search_ready,
            xhs_list_area=xhs_behavior.xhs_list_area,
        )

    evidence = json.loads(evidence_path.read_text())
    assert evidence["visible_markers"]["rate_limited"] is True
    assert evidence["challenge"] == "rate_limited"
    assert any(event["event"] == "visible_state_check" for event in evidence["events"])


@pytest.mark.asyncio
async def test_sms_login_code_text_is_not_a_security_challenge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_behavior, "dwell_on_list", fake_dwell_on_list)
    evidence = await runtime_behavior.run_page_behavior(
        FakePage("手机号登录 获取验证码"),
        platform_key="xhs",
        evidence_path=tmp_path / "behavior.json",
        write_evidence=write_evidence,
    )

    assert evidence["visible_markers"]["captcha_or_verify"] is False
    assert runtime_behavior.behavior_evidence_valid(evidence) is True


@pytest.mark.asyncio
async def test_xhs_login_required_never_runs_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def not_ready(page, events):
        return {
            "ready": False,
            "reason": "login_required",
            "markers": {
                "captcha_or_verify": False,
                "rate_limited": False,
                "blocked": False,
                "login_required": True,
            },
            "visible_text_sample": "登录后查看",
            "url": page.url,
        }

    monkeypatch.setattr(xhs_behavior, "wait_for_xhs_search_ready", not_ready)
    monkeypatch.setattr(runtime_behavior, "dwell_on_list", fake_dwell_on_list)
    evidence_path = tmp_path / "behavior.json"

    with pytest.raises(RuntimeError, match="login_required_detected"):
        await runtime_behavior.run_page_behavior(
            FakePage("登录后查看", card_count=0, profile_count=0),
            platform_key="xhs",
            evidence_path=evidence_path,
            profile_name="xhs_guarded",
            write_evidence=write_evidence,
            xhs_search_ready=xhs_behavior.wait_for_xhs_search_ready,
            xhs_list_area=xhs_behavior.xhs_list_area,
        )

    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["status"] == "failed"
    assert evidence["events"] == []
    assert evidence["visible_markers"]["login_required"] is True


def test_xhs_behavior_rejects_exposed_webdriver_and_ineffective_scroll() -> None:
    exposed = valid_xhs_evidence()
    exposed["runtime_fingerprint"] = valid_fingerprint(webdriver=True)
    ineffective = valid_xhs_evidence()
    ineffective["events"][-1]["effective_passes"] = 0

    assert runtime_behavior.behavior_evidence_valid(valid_xhs_evidence()) is True
    assert runtime_behavior.behavior_evidence_valid(exposed) is False
    assert runtime_behavior.behavior_evidence_valid(ineffective) is False


@pytest.mark.parametrize("webdriver", [None, "missing", True, 0, "false"])
def test_xhs_behavior_accepts_only_the_native_false_webdriver(webdriver) -> None:
    """#83：正式轮不再注入脚本，原生 navigator.webdriver 为 false；undefined（被改写）或缺失都不通过。"""
    evidence = valid_xhs_evidence()
    if webdriver == "missing":
        evidence["runtime_fingerprint"].pop("webdriver")
    else:
        evidence["runtime_fingerprint"]["webdriver"] = webdriver

    assert runtime_behavior.runtime_fingerprint_valid(evidence["runtime_fingerprint"]) is False
    assert runtime_behavior.behavior_evidence_valid(evidence) is False


@pytest.mark.asyncio
async def test_window_and_screen_sizes_are_recorded_but_not_gated() -> None:
    """固定窗口 1450×900 高于 Mac 屏幕可用区域 863：采集外窗、屏幕与可用区域尺寸供实测核对，不参与门禁。"""

    class Page:
        async def evaluate(self, script: str) -> dict:
            for name in ("outerWidth", "outerHeight", "screen.width", "screen.height", "availWidth", "availHeight",
                         "devicePixelRatio"):
                assert name in script, name
            return valid_fingerprint()

    fingerprint = await runtime_behavior.runtime_fingerprint(Page())
    assert fingerprint["window_size"] == {"outer_width": 1450, "outer_height": 863}
    for drop in ("window_size", "screen"):
        reduced = {key: value for key, value in fingerprint.items() if key != drop}
        assert runtime_behavior.runtime_fingerprint_valid(reduced) is True
    taller = {**fingerprint, "window_size": {"outer_width": 1450, "outer_height": 900}}
    assert runtime_behavior.runtime_fingerprint_valid(taller) is True


@pytest.mark.asyncio
async def test_xhs_guarded_request_pause_is_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedRandom:
        @staticmethod
        def uniform(low: float, high: float) -> float:
            assert (low, high) == (4.0, 10.0)
            return 6.5

    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    monkeypatch.setattr(runtime_behavior, "REQUEST_RANDOM", FixedRandom())
    monkeypatch.setattr(runtime_behavior.asyncio, "sleep", fake_sleep)

    event = await runtime_behavior.run_guarded_request_pause(
        evidence_path=evidence_path,
        profile_name="xhs_guarded",
        stage="note_detail",
        minimum=4.0,
        maximum=10.0,
        write_evidence=write_evidence,
    )

    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert slept == [6.5]
    assert event["seconds"] == 6.5
    assert persisted["request_pacing_events"][0]["stage"] == "note_detail"


@pytest.mark.asyncio
async def test_xhs_continuity_behavior_is_persisted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_pause(page, seconds_range, *, reason, log):
        log.append({"event": "pause", "reason": reason, "seconds": 2.0})

    async def fake_mouse_moves(page, profile, log, *, list_area):
        assert list_area is xhs_behavior.xhs_list_area
        log.append({"event": "mouse_moves", "count": 1})

    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    monkeypatch.setattr(xhs_behavior, "human_pause", fake_pause)
    monkeypatch.setattr(xhs_behavior, "random_mouse_moves", fake_mouse_moves)

    continuity = await xhs_behavior.run_xhs_continuity_behavior(
        FakePage(),
        evidence_path=evidence_path,
        stage="search_results",
        write_evidence=write_evidence,
    )

    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert continuity["status"] == "completed"
    assert persisted["continuity_events"][0]["stage"] == "search_results"
    assert [item["event"] for item in continuity["events"]] == ["pause", "mouse_moves"]


@pytest.mark.asyncio
async def test_xhs_continuity_waits_for_operator_login_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal_markers = {
        "captcha_or_verify": False,
        "rate_limited": False,
        "blocked": False,
        "login_required": False,
    }
    login_markers = {**normal_markers, "login_required": True}
    states = iter(
        [
            ("登录后查看", login_markers),
            ("正常搜索内容", normal_markers),
            ("正常搜索内容", normal_markers),
        ]
    )

    async def changing_page_state(page):
        return next(states)

    async def no_sleep(seconds):
        return None

    async def fake_pause(page, seconds_range, *, reason, log):
        log.append({"event": "pause", "reason": reason, "seconds": 2.0})

    async def fake_mouse_moves(page, profile, log, *, list_area):
        assert list_area is xhs_behavior.xhs_list_area
        log.append({"event": "mouse_moves", "count": 1})

    page = FakePage()
    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    monkeypatch.setattr(xhs_behavior, "visible_page_state", changing_page_state)
    monkeypatch.setattr(xhs_behavior.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(xhs_behavior, "human_pause", fake_pause)
    monkeypatch.setattr(xhs_behavior, "random_mouse_moves", fake_mouse_moves)

    continuity = await xhs_behavior.run_xhs_continuity_behavior(
        page,
        evidence_path=evidence_path,
        stage="search_results",
        write_evidence=write_evidence,
    )

    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    verification = persisted["operator_verification_events"][0]
    assert page.brought_to_front == 1
    assert verification["initial_challenge"] == "login_required"
    assert verification["status"] == "completed"
    assert continuity["status"] == "completed"
    assert persisted["status"] == "completed"


@pytest.mark.asyncio
async def test_xhs_manual_login_stops_on_sms_terminal_without_page_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal_markers = {
        "platform_security_limit": False,
        "sms_verification_terminal": False,
        "captcha_or_verify": False,
        "rate_limited": False,
        "blocked": False,
        "login_required": False,
    }
    states = iter(
        [
            (
                "手机号登录 获取验证码",
                {**normal_markers, "login_required": True},
            ),
            (
                "SMS Verification Parameter error",
                {**normal_markers, "sms_verification_terminal": True},
            ),
        ]
    )

    async def changing_page_state(page):
        return next(states)

    async def no_sleep(seconds):
        return None

    page = FakePage(url="https://www.xiaohongshu.com/login")
    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    monkeypatch.setattr(xhs_behavior, "visible_page_state", changing_page_state)
    monkeypatch.setattr(xhs_behavior.asyncio, "sleep", no_sleep)

    with pytest.raises(RuntimeError, match="sms_verification_terminal_detected"):
        await xhs_behavior.run_xhs_continuity_behavior(
            page,
            evidence_path=evidence_path,
            stage="search_results",
            write_evidence=write_evidence,
        )

    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    verification = persisted["operator_verification_events"][0]
    assert page.brought_to_front == 1
    assert page.goto_calls == []
    assert verification["status"] == "failed"
    assert verification["challenge"] == "sms_verification_terminal"
    assert verification["error"] == (
        "sms_verification_terminal_during_operator_verification"
    )
    assert persisted["status"] == "failed"
    assert persisted["challenge"] == "sms_verification_terminal"


@pytest.mark.asyncio
async def test_xhs_continuity_verification_timeout_is_persisted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    monkeypatch.setattr(xhs_behavior, "XHS_CONTINUITY_VERIFY_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(xhs_behavior, "XHS_CONTINUITY_VERIFY_POLL_SECONDS", 0.01)

    with pytest.raises(RuntimeError, match="xhs_continuity_verification_timeout"):
        await xhs_behavior.run_xhs_continuity_behavior(
            FakePage("登录后查看"),
            evidence_path=evidence_path,
            stage="search_results",
            write_evidence=write_evidence,
        )

    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    verification = persisted["operator_verification_events"][0]
    assert verification["status"] == "failed"
    assert verification["error"] == "operator_verification_timeout"
    assert persisted["status"] == "failed"
    assert persisted["challenge"] == "login_required"


@pytest.mark.asyncio
async def test_xhs_continuity_rate_limit_fails_and_is_persisted(tmp_path: Path) -> None:
    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")

    with pytest.raises(RuntimeError, match="rate_limited_detected"):
        await xhs_behavior.run_xhs_continuity_behavior(
            FakePage("请求过于频繁"),
            evidence_path=evidence_path,
            stage="search_results",
            write_evidence=write_evidence,
        )

    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "failed"
    assert persisted["challenge"] == "rate_limited"
    assert persisted["continuity_events"][0]["status"] == "failed"


@pytest.mark.asyncio
async def test_xhs_requested_comment_scroll_is_recorded_without_changing_base_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_pause(page, seconds_range, *, reason, log):
        log.append({"event": "pause", "reason": reason, "seconds": 1.0})

    async def fake_comment_scroll(page, profile, events):
        events.append({"event": "human_scroll_complete", "intent": "comments", "passes": 2})
        return {"status": "completed", "action": "comment-scroll", "selector": "#comments"}

    evidence_path = tmp_path / "behavior.json"
    evidence_path.write_text(json.dumps(valid_xhs_evidence()), encoding="utf-8")
    monkeypatch.setattr(xhs_behavior, "human_pause", fake_pause)
    monkeypatch.setattr(xhs_behavior, "_run_xhs_comment_scroll", fake_comment_scroll)

    interaction = await xhs_behavior.run_xhs_post_interaction(
        FakePage(),
        evidence_path=evidence_path,
        requested_mode="comment-scroll",
        note_id="note-1",
        write_evidence=write_evidence,
    )

    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert interaction["status"] == "completed"
    assert persisted["status"] == "completed"
    assert persisted["post_interactions"][0]["selected_mode"] == "comment-scroll"


@pytest.mark.asyncio
async def test_xhs_like_does_not_click_an_already_liked_control(monkeypatch: pytest.MonkeyPatch) -> None:
    class LikeLocator:
        clicked = False

        async def count(self) -> int:
            return 1

        def nth(self, index: int):
            assert index == 0
            return self

        async def is_visible(self, timeout: int) -> bool:
            return True

        async def evaluate(self, script: str) -> dict:
            return {
                "aria_pressed": "true",
                "aria_label": "取消点赞",
                "title": "",
                "data_state": "active",
                "class_name": "like-wrapper active",
                "text": "10",
                "icon_ref": "#liked",
                "active_descendant": True,
            }

        async def click(self, **kwargs) -> None:
            self.clicked = True

    class LikePage:
        def __init__(self) -> None:
            self.like = LikeLocator()

        def locator(self, selector: str) -> LikeLocator:
            return self.like

    async def no_mouse_moves(page, profile, log) -> None:
        return None

    page = LikePage()
    monkeypatch.setattr(xhs_behavior, "random_mouse_moves", no_mouse_moves)

    result = await xhs_behavior._run_xhs_like_once(page, object(), [])

    assert result["status"] == "skipped_already_liked"
    assert page.like.clicked is False


@pytest.mark.asyncio
async def test_xhs_like_clicks_once_and_verifies_state_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """点赞控件在视口下方：用滚轮手势滚进视口（没有程序滚动），按轨迹移上去后原地按下，只点一次。"""

    class LikeLocator:
        click_count = 0
        top = 1200.0  # 视口高 800：初始在下方

        async def count(self) -> int:
            return 1

        def nth(self, index: int):
            assert index == 0
            return self

        async def is_visible(self, timeout: int) -> bool:
            return True

        def box(self) -> dict:
            return {"x": 900.0, "y": self.top, "width": 40.0, "height": 24.0}

        async def bounding_box(self, timeout: int) -> dict:
            return self.box()

        async def evaluate(self, script: str) -> dict:
            if script == human_pointer.ELEMENT_VIEW_SCRIPT:
                return {"left": 900.0, "top": self.top, "width": 40.0, "height": 24.0,
                        "clip": {"left": 0.0, "top": 0.0, "right": 1280.0, "bottom": 800.0}}
            liked = self.click_count == 1
            return {
                "aria_pressed": "true" if liked else "false",
                "aria_label": "取消点赞" if liked else "点赞",
                "title": "",
                "data_state": "active" if liked else "inactive",
                "class_name": "like-wrapper active" if liked else "like-wrapper",
                "text": "11" if liked else "10",
                "icon_ref": "#liked" if liked else "#like",
                "active_descendant": liked,
            }

    class Mouse:
        def __init__(self, like: LikeLocator) -> None:
            self.like = like
            self.position = (0.0, 0.0)
            self.wheel_events: list[tuple[int, int]] = []

        async def move(self, x: float, y: float) -> None:
            self.position = (x, y)

        async def wheel(self, delta_x: int, delta_y: int) -> None:
            self.wheel_events.append((delta_x, delta_y))
            self.like.top -= delta_y

        async def down(self) -> None:
            return None

        async def up(self) -> None:
            box = self.like.box()
            x, y = self.position
            assert box["x"] <= x <= box["x"] + box["width"] and box["y"] <= y <= box["y"] + box["height"]
            self.like.click_count += 1

    class LikePage:
        viewport_size = {"width": 1280, "height": 800}

        def __init__(self) -> None:
            self.like = LikeLocator()
            self.mouse = Mouse(self.like)

        def locator(self, selector: str) -> LikeLocator:
            return self.like

        async def wait_for_timeout(self, milliseconds: float) -> None:
            return None

    async def no_mouse_moves(page, profile, log) -> None:
        return None

    async def no_pause(page, seconds_range, *, reason, log) -> None:
        return None

    page = LikePage()
    monkeypatch.setattr(xhs_behavior, "random_mouse_moves", no_mouse_moves)
    monkeypatch.setattr(xhs_behavior, "human_pause", no_pause)

    events: list[dict] = []
    result = await xhs_behavior._run_xhs_like_once(page, object(), events)

    assert result["status"] == "completed"
    assert page.like.click_count == 1
    assert 0 <= page.like.top and page.like.top + 24 <= 800
    (into_view,) = [event for event in events if event["event"] == "wheel_into_view"]
    assert into_view["gestures"] and all(gesture["events"] >= 8 for gesture in into_view["gestures"])
    assert sum(gesture["delta_y"] for gesture in into_view["gestures"]) == sum(dy for _, dy in page.mouse.wheel_events)
    (click,) = [event for event in events if event["event"] == "pointer_click"]
    assert click["target"] == "like" and 0 < click["x_ratio"] < 1 and 0 < click["y_ratio"] < 1


@pytest.mark.asyncio
async def test_human_scroll_records_observed_page_movement(monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedRandom:
        @staticmethod
        def randint(low: int, high: int) -> int:
            return low

        @staticmethod
        def random() -> float:
            return 1.0

    class Mouse:
        def __init__(self, page) -> None:
            self.page = page

        async def move(self, x: float, y: float) -> None:
            self.page.moves += 1

        async def wheel(self, delta_x: int, delta_y: int) -> None:
            self.page.wheels += 1
            self.page.scroll_top = max(0, self.page.scroll_top + delta_y)

    class ScrollPage:
        viewport_size = None  # 经 CDP 连接的页面没有视口模拟：光标从页面脚本读视口

        def __init__(self) -> None:
            self.moves = self.wheels = 0
            self.scroll_top = 0
            self.mouse = Mouse(self)

        async def evaluate(self, script: str) -> dict:
            if "window.innerWidth" in script:
                return {"width": 1280, "height": 900}
            return {
                "window_y": self.scroll_top,
                "scrollable_count": 1,
                "scroll_top_sum": self.scroll_top,
                "max_scroll_top": self.scroll_top,
            }

        async def wait_for_timeout(self, milliseconds: int) -> None:
            return None

    monkeypatch.setattr(human_flow, "RANDOM", FixedRandom())
    events: list[dict] = []
    page = ScrollPage()

    await human_flow.human_scroll(
        page,
        human_flow.load_behavior_profile("xhs_guarded", strict=True),
        intent="list",
        max_passes=1,
        log=events,
    )

    completion = next(item for item in events if item["event"] == "human_scroll_complete")
    assert completion["effective_passes"] == 1
    assert any(item.get("effect_observed") is True for item in events)
    # xhs_guarded：移动按轨迹逐个发出，滚动是手势序列，事件里记各手势的事件数与位移。
    (wheel,) = [item for item in events if item["event"] == "wheel_scroll"]
    assert sum(gesture["delta_y"] for gesture in wheel["gestures"]) == wheel["delta_y"] == page.scroll_top
    assert page.wheels == sum(gesture["events"] for gesture in wheel["gestures"]) and page.moves > 3


def test_all_selected_platforms_require_behavior_and_policy_evidence() -> None:
    events = [
        {"event": "pause"},
        {"event": "mouse_moves"},
        {"event": "human_scroll_complete"},
    ]
    records = [
        {
            "platform": platform,
            "behavior_evidence": {
                "status": "completed",
                "profile": "social_high_risk",
                "events": events,
                "visible_markers": {},
                "url": "https://example.test/search?keyword=青岛旅游",
            },
            "policy_events": [{"allowed": True, "disabled": False}],
        }
        for platform in ("bilibili", "weibo")
    ]

    weibo_visits = {"weibo": {"content_visit_ok": True, "request_pacing_ok": True, "continuity_ok": True}}
    complete = mediacrawler_crawl.collect_behavior_validation(
        records,
        ["bilibili", "weibo"],
        "青岛旅游",
        content_visits=weibo_visits,
    )
    missing = mediacrawler_crawl.collect_behavior_validation(
        records[:1],
        ["bilibili", "weibo"],
        "青岛旅游",
        content_visits=weibo_visits,
    )

    assert complete["ok"] is True
    assert missing["ok"] is False
    assert missing["platforms"]["weibo"]["behavior_status"] == "missing"


def test_behavior_validation_rejects_wrong_keyword_url() -> None:
    records = [
        {
            "platform": "zhihu",
            "behavior_evidence": {
                "status": "completed",
                "profile": "social_high_risk",
                "events": [
                    {"event": "pause"},
                    {"event": "mouse_moves"},
                    {"event": "human_scroll_complete"},
                ],
                "visible_markers": {},
                "url": "https://www.zhihu.com/search?q=python&type=content",
            },
            "policy_events": [{"allowed": True, "disabled": False}],
        }
    ]

    validation = mediacrawler_crawl.collect_behavior_validation(
        records,
        ["zhihu"],
        "青岛旅游",
    )

    assert validation["ok"] is False
    assert validation["platforms"]["zhihu"]["target_url_ok"] is False


def xhs_visit_gate(*, pacing: bool = True, continuity: bool = True) -> dict:
    """#71：xhs 纳入访问门禁后，节奏与连续性以账本判定结果为准。"""
    return {"xhs": {"content_visit_ok": True, "request_pacing_ok": pacing, "continuity_ok": continuity,
                    "problem_counts": {}}}


def test_xhs_behavior_validation_requires_guarded_request_pacing() -> None:
    evidence = valid_xhs_evidence()
    evidence.update(
        {
            "request_pacing_events": [
                {"stage": "search_results", "seconds": 9.0},
                {"stage": "note_detail", "seconds": 6.0},
                {"stage": "creator_profile", "seconds": 12.0},
            ],
            "continuity_events": [
                {"stage": "search_results", "status": "completed"},
            ],
            "url": "https://www.xiaohongshu.com/search_result?keyword=青岛旅游",
        }
    )
    record = {
        "platform": "xhs",
        "behavior_evidence": evidence,
        "policy_events": [{"allowed": True, "disabled": False}],
    }

    complete = mediacrawler_crawl.collect_behavior_validation(
        [record], ["xhs"], "青岛旅游", content_visits=xhs_visit_gate(),
    )
    missing = mediacrawler_crawl.collect_behavior_validation(
        [record], ["xhs"], "青岛旅游", content_visits=xhs_visit_gate(pacing=False),
    )

    assert complete["ok"] is True
    assert complete["platforms"]["xhs"]["request_pacing_ok"] is True
    assert missing["ok"] is False
    assert missing["platforms"]["xhs"]["request_pacing_ok"] is False


def test_xhs_behavior_validation_requires_continuity_behavior() -> None:
    evidence = valid_xhs_evidence()
    evidence.update(
        {
            "request_pacing_events": [
                {"stage": "search_results"},
                {"stage": "note_detail"},
                {"stage": "creator_profile"},
            ],
            "continuity_events": [],
            "url": "https://www.xiaohongshu.com/search_result?keyword=青岛旅游",
        }
    )
    record = {
        "platform": "xhs",
        "behavior_evidence": evidence,
        "policy_events": [{"allowed": True, "disabled": False}],
    }

    validation = mediacrawler_crawl.collect_behavior_validation(
        [record], ["xhs"], "青岛旅游", content_visits=xhs_visit_gate(continuity=False),
    )

    assert validation["ok"] is False
    assert validation["platforms"]["xhs"]["continuity_ok"] is False


def test_xhs_interaction_is_reported_but_does_not_invalidate_crawl() -> None:
    evidence = valid_xhs_evidence()
    evidence.update(
        {
            "request_pacing_events": [
                {"stage": "search_results"},
                {"stage": "note_detail"},
                {"stage": "creator_profile"},
            ],
            "continuity_events": [
                {"stage": "search_results", "status": "completed"},
            ],
            "post_interactions": [
                {"requested_mode": "like-one", "selected_mode": "like-one", "status": "failed"}
            ],
            "url": "https://www.xiaohongshu.com/search_result?keyword=青岛旅游",
        }
    )
    record = {
        "platform": "xhs",
        "behavior_evidence": evidence,
        "policy_events": [{"allowed": True, "disabled": False}],
    }

    validation = mediacrawler_crawl.collect_behavior_validation(
        [record],
        ["xhs"],
        "青岛旅游",
        "like-one",
        content_visits=xhs_visit_gate(),
    )

    assert validation["ok"] is True
    assert validation["platforms"]["xhs"]["post_interaction_requested"] is True
    assert validation["platforms"]["xhs"]["post_interaction_ok"] is False


GENERIC_BEHAVIOR_PLATFORMS = ("bilibili", "weibo", "douyin", "zhihu")


@pytest.mark.parametrize("missing_platform", GENERIC_BEHAVIOR_PLATFORMS)
def test_behavior_validation_requires_evidence_for_each_generic_platform(missing_platform: str) -> None:
    """T13：四个通用站逐站证明缺证据即失败、其余站不受影响。知乎已纳入访问门禁，这里补上通过的访问结果。"""
    events = [{"event": "pause"}, {"event": "mouse_moves"}, {"event": "human_scroll_complete"}]
    records = [
        {
            "platform": platform,
            "behavior_evidence": {
                "status": "completed",
                "profile": "social_high_risk",
                "events": events,
                "visible_markers": {},
                "url": "https://example.test/search?keyword=青岛旅游",
            },
            "policy_events": [{"allowed": True, "disabled": False}],
        }
        for platform in GENERIC_BEHAVIOR_PLATFORMS
    ]
    visits = {
        "zhihu": {"content_visit_ok": True, "request_pacing_ok": True, "continuity_ok": True},
        "weibo": {"content_visit_ok": True, "request_pacing_ok": True, "continuity_ok": True},
        "douyin": {"content_visit_ok": True, "request_pacing_ok": True, "continuity_ok": True},
    }

    complete = mediacrawler_crawl.collect_behavior_validation(
        records, list(GENERIC_BEHAVIOR_PLATFORMS), "青岛旅游", content_visits=visits,
    )
    partial = mediacrawler_crawl.collect_behavior_validation(
        [record for record in records if record["platform"] != missing_platform],
        list(GENERIC_BEHAVIOR_PLATFORMS),
        "青岛旅游",
        content_visits=visits,
    )

    assert complete["ok"] is True
    assert partial["ok"] is False
    assert partial["platforms"][missing_platform]["behavior_status"] == "missing"
    for platform in GENERIC_BEHAVIOR_PLATFORMS:
        if platform != missing_platform:
            assert partial["platforms"][platform]["behavior_status"] != "missing"

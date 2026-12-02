"""#185 知乎详情改为点击搜索卡片，在新标签读取页面状态。

每条未知候选都打开详情页，包括搜索结果里正文已经完整的候选。正文、图片、点赞、
评论、收藏、分享和发布时间以详情页 ``script#js-initialData`` 为准。不发浏览器外详情请求。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import random
import re
import time
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from trippostcollect.platforms.zhihu import models as constant
from trippostcollect.platforms.zhihu.models import ZhihuContent, ZhihuDetailFetchError
from trippostcollect.platforms.zhihu.parser import (
    ZhihuExtractor, apply_author_page, user_from_initial_data,
)
from trippostcollect.runtime.human_flow import human_scroll, load_behavior_profile
from trippostcollect.runtime.human_pointer import ElementNotInView, pointer_for
from trippostcollect.runtime.visible_text import (
    ZHIHU_USER_CONTENT_SELECTORS,
    phrase_hits,
    short_text_blocks,
)


logger = logging.getLogger("TripPostCollect")

DETAIL_ATTEMPTS = 3
DETAIL_RETRY_PAUSE_SECONDS = 1.0
DETAIL_DWELL_SECONDS = (2.0, 3.0)
# 相邻两次打开详情（含重试）的最短间隔。落到 404 等页面时不读页面也不停留，没有这个下限会在一两秒内
# 连开下一个（#209 实测 662 次相邻打开里 102 次不到 2 秒）。正常一条约 10–13 秒，与此相当。
DETAIL_OPEN_MIN_INTERVAL_SECONDS = (8.0, 12.0)
# 独立随机源：不与停留时长共用抽样序列。
_SPACING_RANDOM = random.Random()
DETAIL_TAB_TIMEOUT_MS = 8_000
DETAIL_LOAD_TIMEOUT_MS = 15_000

# 待实测核实。侦察时会话已登录，没有落到登录页或安全验证页；下面的 URL 与可见特征是假设。
# 登录页：www.zhihu.com/signin（以及 /login、/signup）。页面上另认侦察用过的 .signFlowModal
# 和登录框文案「密码登录」。
ZHIHU_LOGIN_URL_RE = re.compile(
    r"(?:^|zhihu\.com)/(?:signin|login|signup)(?:[/?#]|$)",
    re.I,
)
ZHIHU_LOGIN_LOCATORS = (".signFlowModal",)
# 可见文案只在短文本块里认，``.ContentItem`` 里的标题和正文不算（#253，见 runtime.visible_text）。
ZHIHU_LOGIN_TEXTS = ("密码登录",)
# 安全验证页：www.zhihu.com/account/unhuman。页面上另认「安全验证」「人机验证」
# 「请完成验证」「拖动滑块」。
ZHIHU_VERIFY_URL_RE = re.compile(
    r"(?:^|zhihu\.com)/(?:account/unhuman|challenge|captcha)(?:[/?#]|$)",
    re.I,
)
ZHIHU_VERIFY_TEXTS = (
    "安全验证",
    "人机验证",
    "请完成验证",
    "拖动滑块",
)

DETAIL_CARD_MISSING = "detail_card_missing"
DETAIL_TAB_NOT_OPENED = "detail_tab_not_opened"
DETAIL_ENTITY_MISSING = "detail_entity_missing"
DETAIL_CONTENT_MISSING = "detail_content_missing"
BROWSER_TARGET_CLOSED = "browser_target_closed"
# token 合法，但详情 DOM 上没有作者主页链接、滚不到或点不开。可能是瞬时问题，有限重试。
# 子页（/org/{token}/answers、/people/{token}/followers 等）不算作者主页。
AUTHOR_LINK_MISSING = "author_link_missing"
# 作者页页面状态里没有该 url_token 的用户。同样是候选级失败。
AUTHOR_PROFILE_MISSING = "author_profile_missing"
# 点作者之前的节奏停顿（门禁要求停在点击之前）。作者标签打开后的停留另计。
AUTHOR_CLICK_PAUSE_SECONDS = (1.0, 2.0)
AUTHOR_TAB_HOLD_SECONDS = (5.0, 9.0)
# 同一轮、同一 (profile_kind, url_token) 第二次起。首次成功访问仍用上面的 5–9 秒。
REPEAT_AUTHOR_TAB_HOLD_SECONDS = (2.0, 3.0)
# 路径正好是 /people/{token} 或 /org/{token}。查询串和片段在 path 之外，不构成子路径。
_AUTHOR_HOME_RE = re.compile(r"^/(people|org)/([^/?#]+)$")
_AUTHOR_HOME_KINDS = ("people", "org")
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9._-]+$")
# 解析器把 id 收成 author_platform_id。整数 0 在解析时被当成缺失，到不了这里。
_ANONYMOUS_PLATFORM_IDS = frozenset({"0", "anonymous"})
_ANONYMOUS_NICKNAME = "匿名用户"

# 侦察里能点开的标题链接，收窄到本条候选的 id。answer_heading、zhuanlan_anchor 在前。
ANSWER_TITLE_SELECTORS = (
    "h2 a[href*='/answer/{content_id}']",
    ".ContentItem-title a[href*='/answer/{content_id}']",
    "a[href*='/answer/{content_id}']",
)
ARTICLE_TITLE_SELECTORS = (
    "a[href*='zhuanlan.zhihu.com/p/{content_id}']",
    "a[href*='/p/{content_id}']",
)
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_BARE_ANSWER_RE = re.compile(r"^/answer/([0-9]+)/?$")
_FINAL_ANSWER_RE = re.compile(r"^/question/([0-9]+)/answer/([0-9]+)/?$")
_ARTICLE_PATH_RE = re.compile(r"^/p/[^/]+/?$")
_ZHIHU_HOSTS = frozenset({"zhihu.com", "www.zhihu.com"})


def bare_admit_answer_id(url: str) -> str:
    """``https://www.zhihu.com/answer/{数字}`` 的回答 ID。其他地址返回空串。"""

    parsed = urlsplit(str(url or "").split("#", 1)[0])
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in _ZHIHU_HOSTS:
        return ""
    match = _BARE_ANSWER_RE.fullmatch(parsed.path or "")
    return match.group(1) if match else ""


def admit_landing_shape(url: str) -> str:
    """落点的形状，只用于日志：主机加路径，四位及以上的数字段换成 ``{id}``，不含查询和片段。

    内容 ID 都很长；三位以内的数字（如错误页路径）原样保留，否则与 ID 无法区分。
    """

    parsed = urlsplit(str(url or "").split("#", 1)[0])
    host = (parsed.hostname or "").lower()[:80]
    path = re.sub(r"[0-9]{4,}", "{id}", parsed.path or "")[:120]
    return f"{parsed.scheme}://{host}{path}"


def _error_landing(final_url: str, status: int | None) -> str:
    """知乎 404 页或首页落点：``"not_found"``、``"home"``，其他为空串。

    HTTP 404 先判；只有直开才有导航状态码。404 页按 #209 实测是 ``www.zhihu.com/404``（状态码 200）。
    """

    if status == 404:
        return "not_found"
    parsed = urlsplit(str(final_url or "").split("#", 1)[0])
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host in _ZHIHU_HOSTS and path in {"", "/"}:
        return "home"
    if host in _ZHIHU_HOSTS and path == "/404":
        return "not_found"
    return ""


def classify_detail_landing(final_url: str, status: int | None) -> str:
    """准入以外的打开（搜索点击、修复直开）落到 404 页或首页时返回不可得码，其他落点返回空串（#254）。

    点击打开的新标签没有导航响应，``status`` 为 None，只看最终地址。
    """

    return {
        "not_found": constant.DETAIL_NOT_FOUND,
        "home": constant.DETAIL_REDIRECT_HOME,
    }.get(_error_landing(final_url, status), "")


def classify_admit_landing(
    final_url: str,
    target_id: str,
    status: int | None,
) -> tuple[str, str]:
    """核对直开 ``/answer/{id}`` 之后的最终地址。

    成功时返回 ``(question_id, "")``。问题 ID 只取自最终地址。
    首页、文章页、404、回答 ID 不符或其他落点返回 ``("", 不可得码)``，调用方不得改开别的 URL。
    """

    error_landing = _error_landing(final_url, status)
    if error_landing == "not_found":
        return "", constant.ADMIT_NOT_FOUND
    if error_landing == "home":
        return "", constant.ADMIT_REDIRECT_HOME
    parsed = urlsplit(str(final_url or "").split("#", 1)[0])
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host == "zhuanlan.zhihu.com" or (host in _ZHIHU_HOSTS and _ARTICLE_PATH_RE.fullmatch(path)):
        return "", constant.ADMIT_REDIRECT_ARTICLE
    match = _FINAL_ANSWER_RE.fullmatch(path)
    if parsed.scheme == "https" and host in _ZHIHU_HOSTS and match:
        question_id, answer_id = match.group(1), match.group(2)
        if answer_id != str(target_id):
            return "", constant.ADMIT_ID_MISMATCH
        return question_id, ""
    return "", constant.ADMIT_REDIRECT_UNEXPECTED


def author_state_is_anonymous(content: ZhihuContent) -> bool:
    """详情页状态里的作者已经不能打开主页。

    仓库没有匿名用户 fixture。解析器能留下的是 ``creator_url_token``（``url_token`` /
    ``urlToken``）、``author_platform_id``（``id``）和 ``user_nickname``（``name``）。
    常见匿名形状是 token 为空、``id`` 为 ``"0"`` 或 ``"anonymous"``、``name`` 为「匿名用户」。
    整数 ``id=0`` 会被 ``_extract_content_or_comment_author`` 当成缺失，平台 ID 和昵称都空，
    只剩空 token。空 token 无法点开作者页，视为确定性失败。非空但不合法、且 id/昵称也不是
    上述形状的，返回 False，调用方仍按可重试的链接缺失处理。
    """

    token = str(content.creator_url_token or "").strip()
    if token and _SAFE_TOKEN.fullmatch(token):
        return False
    if not token:
        return True
    platform_id = str(content.author_platform_id or "").strip()
    nickname = str(content.user_nickname or "").strip()
    return platform_id in _ANONYMOUS_PLATFORM_IDS or nickname == _ANONYMOUS_NICKNAME


def blocking_code_for_url(url: str) -> str | None:
    """URL 命中登录或安全验证时返回运行级阻断码。验证先于登录判断。"""

    text = str(url or "")
    path = urlsplit(text).path or ""
    for probe in (text, path):
        if ZHIHU_VERIFY_URL_RE.search(probe):
            return "captcha_detected"
        if ZHIHU_LOGIN_URL_RE.search(probe):
            return "login_required"
    return None


def _author_home(url: str) -> tuple[str, str]:
    """作者主页的 ``(people|org, token)``。不是主页本身时为 ``("", "")``。"""

    match = _AUTHOR_HOME_RE.fullmatch(urlsplit(str(url or "")).path or "")
    if not match:
        return "", ""
    return match.group(1), match.group(2)


def author_page_token(url: str) -> str:
    """作者主页 ``/people/{token}`` 或 ``/org/{token}`` 中的 token。

    路径必须正好是这两段。可以带查询串或片段。``/org/{token}/answers`` 这类子页返回空串。
    """

    return _author_home(url)[1]


def author_page_kind(url: str) -> str:
    """作者主页路径类型：``people`` 或 ``org``。不是主页本身时为空串。"""

    return _author_home(url)[0]


def _href_targets(href: str, content: ZhihuContent) -> bool:
    path = urlsplit(str(href or "")).path
    content_id = str(content.content_id or "")
    if content.content_type == constant.ANSWER_NAME:
        return re.search(rf"/answer/{re.escape(content_id)}(?:/|$)", path) is not None
    return re.search(rf"/p/{re.escape(content_id)}(?:/|$)", path) is not None


def _closed_error(exc: BaseException) -> bool:
    if isinstance(exc, PlaywrightError) and not isinstance(exc, PlaywrightTimeoutError):
        text = str(exc).lower()
        return "closed" in text or "target page" in text
    text = str(exc).lower()
    return "target closed" in text or "has been closed" in text or "browser has been closed" in text


def _page_closed(page: Any) -> bool:
    try:
        return bool(page.is_closed())
    except Exception:
        return True


@dataclass
class DetailOpenClock:
    """一轮共用的上次打开详情时刻（单调时钟）。每次详情都新建 ZhihuDetailPages，所以放在 crawler 上。"""

    last_open: float | None = None


class ZhihuDetailPages:
    """在搜索页点击标题打开详情，或按已知 URL 直接打开，然后读取页面状态。"""

    def __init__(
        self,
        capture: Any,
        extractor: ZhihuExtractor,
        search_page: Any,
        *,
        visited_authors: set[tuple[str, str]] | None = None,
        open_clock: DetailOpenClock | None = None,
    ) -> None:
        self.capture = capture
        self.extractor = extractor
        self.search_page = search_page
        self.channel = capture.channel
        self._opened: Any = None
        # 正式轮次每次详情都新建本类，集合由 ZhihuCrawler 传入，一轮共用。
        self._visited_authors = set() if visited_authors is None else visited_authors
        self._last_direct_status: int | None = None
        self._open_clock = open_clock if open_clock is not None else DetailOpenClock()

    async def open_from_search(self, content: ZhihuContent) -> ZhihuContent:
        return await self._attempts(content, direct_url="")

    async def open_direct(self, content: ZhihuContent, url: str) -> ZhihuContent:
        return await self._attempts(content, direct_url=url)

    async def _attempts(self, content: ZhihuContent, *, direct_url: str) -> ZhihuContent:
        last_code = DETAIL_ENTITY_MISSING
        for attempt in range(1, DETAIL_ATTEMPTS + 1):
            try:
                return await self._open_once(content, direct_url=direct_url)
            except ZhihuDetailFetchError as exc:
                if exc.runtime_blocking or exc.code in constant.DETAIL_NO_RETRY_CODES:
                    raise
                last_code = exc.code
                logger.warning(
                    "[ZhihuDetailPages] detail attempt failed "
                    f"content_id={content.content_id} type={content.content_type} "
                    f"attempt={attempt} code={exc.code}"
                )
                if attempt < DETAIL_ATTEMPTS and DETAIL_RETRY_PAUSE_SECONDS > 0:
                    await asyncio.sleep(DETAIL_RETRY_PAUSE_SECONDS)
        raise ZhihuDetailFetchError(str(content.content_id or ""), last_code, attempts=DETAIL_ATTEMPTS)

    async def _open_once(self, content: ZhihuContent, *, direct_url: str) -> ZhihuContent:
        self._raise_if_closed(self.search_page, "search page")
        await self._space_open(content)
        self._opened = None
        self._last_direct_status = None
        detail_page: Any = None
        bare_id = bare_admit_answer_id(direct_url) if direct_url else ""
        try:
            if direct_url:
                detail_page, trigger_id = await self._open_direct_tab(content, direct_url)
            else:
                detail_page, trigger_id = await self._click_open(content)
            detail_page = detail_page or self._opened
            await self._wait_loaded(detail_page)
            # 登录、安全验证与页面关闭先判；落点判定不得掩盖运行级阻断。
            await self._raise_if_blocking(detail_page)
            await self._raise_if_blocking(self.search_page)
            question_from_url = ""
            if not bare_id:
                # #254：搜索点击与非准入直开落到 404 页或首页，不读页面、不重开。
                landing_code = classify_detail_landing(
                    str(getattr(detail_page, "url", "") or ""),
                    self._last_direct_status,
                )
                if landing_code:
                    raise self._candidate(content, landing_code)
            else:
                question_from_url, landing_code = classify_admit_landing(
                    str(getattr(detail_page, "url", "") or ""),
                    bare_id,
                    self._last_direct_status,
                )
                if landing_code:
                    if landing_code == constant.ADMIT_REDIRECT_UNEXPECTED:
                        # #209：记下落点形状供取证，不记原始地址或 ID。
                        logger.warning(
                            "[ZhihuDetailPages] admit landing unexpected shape=%s status=%s",
                            admit_landing_shape(str(getattr(detail_page, "url", "") or "")),
                            self._last_direct_status,
                        )
                    raise self._candidate(content, landing_code)
                content.question_id = question_from_url
            state_text, visit_id = await self._read_initial_data(detail_page, content, trigger_id)
            parsed, code = self.extractor.content_from_initial_data(
                state_text, str(content.content_id or ""), content.content_type,
            )
            await self._dwell(detail_page, content)
            if _page_closed(detail_page) or _page_closed(self.search_page):
                raise self._runtime(content, BROWSER_TARGET_CLOSED)
            if parsed is None or not visit_id:
                raise self._candidate(content, code or DETAIL_ENTITY_MISSING)
            if bare_id:
                if str(parsed.content_id or "") != bare_id:
                    raise self._candidate(content, constant.ADMIT_ID_MISMATCH)
                parsed.question_id = question_from_url
                parsed.content_url = (
                    f"{constant.ZHIHU_URL}/question/{question_from_url}/answer/{bare_id}"
                )
            author_visit = await self._visit_author(detail_page, parsed, visit_id)
            refs = {
                "ledger_id": self.channel.ledger.ledger_id,
                "note_detail": visit_id,
                "creator_profile": author_visit,
                "images": [],
            }
            if not direct_url:
                search_visit = str(getattr(self.capture, "last_search_visit_id", "") or "")
                if search_visit:
                    refs["search_results"] = search_visit
            parsed.content_visit_refs = refs
            return parsed
        except ZhihuDetailFetchError:
            raise
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            if _closed_error(exc) or _page_closed(self.search_page) or (
                detail_page is not None and _page_closed(detail_page)
            ):
                raise self._runtime(content, BROWSER_TARGET_CLOSED) from exc
            raise self._candidate(content, DETAIL_TAB_NOT_OPENED) from exc
        finally:
            await self._best_effort_close(detail_page or self._opened, content)
            if _page_closed(self.search_page):
                raise self._runtime_bare(BROWSER_TARGET_CLOSED)
            await self._best_effort_restore()

    async def _click_open(self, content: ZhihuContent) -> tuple[Any, str]:
        link = await self._find_title_link(self.search_page, content)
        if link is None:
            await self._scroll_search()
            link = await self._find_title_link(self.search_page, content)
        if link is None:
            raise self._candidate(content, DETAIL_CARD_MISSING)
        if not await self._is_visible(link):
            try:
                await pointer_for(self.search_page).scroll_into_view(link)
            except ElementNotInView as exc:
                raise self._candidate(content, DETAIL_CARD_MISSING) from exc
        trigger_id = self.channel.action(
            "click_card",
            page_role="primary",
            target={"content_id": str(content.content_id or ""), "content_type": content.content_type},
        )
        context = self.channel.context
        try:
            async with context.expect_page(timeout=DETAIL_TAB_TIMEOUT_MS) as opened:
                await link.click(timeout=DETAIL_TAB_TIMEOUT_MS)
            detail_page = await opened.value
        except (PlaywrightTimeoutError, TimeoutError) as exc:
            raise self._candidate(content, DETAIL_TAB_NOT_OPENED) from exc
        self._opened = detail_page
        self.channel.attach(detail_page, "detail")
        return detail_page, trigger_id

    async def _open_direct_tab(self, content: ZhihuContent, url: str) -> tuple[Any, str]:
        context = self.channel.context
        detail_page = await context.new_page()
        self._opened = detail_page
        self.channel.attach(detail_page, "detail")
        trigger_id = self.channel.action(
            "navigate",
            page_role="detail",
            target={"content_id": str(content.content_id or ""), "content_type": content.content_type},
        )
        try:
            response = await detail_page.goto(
                url, wait_until="domcontentloaded", timeout=DETAIL_LOAD_TIMEOUT_MS,
            )
        except (PlaywrightTimeoutError, TimeoutError) as exc:
            raise self._candidate(content, DETAIL_TAB_NOT_OPENED) from exc
        raw_status = getattr(response, "status", None) if response is not None else None
        self._last_direct_status = (
            raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
        )
        return detail_page, trigger_id

    async def _find_title_link(self, page: Any, content: ZhihuContent) -> Any | None:
        content_id = str(content.content_id or "")
        if not _SAFE_ID.fullmatch(content_id):
            return None
        templates = (
            ANSWER_TITLE_SELECTORS
            if content.content_type == constant.ANSWER_NAME
            else ARTICLE_TITLE_SELECTORS
        )
        for template in templates:
            locator = page.locator(template.format(content_id=content_id))
            try:
                count = await locator.count()
            except (PlaywrightError, PlaywrightTimeoutError) as exc:
                if _closed_error(exc) or _page_closed(page):
                    raise self._runtime(content, BROWSER_TARGET_CLOSED) from exc
                continue
            for index in range(count):
                item = locator.nth(index)
                try:
                    href = await item.get_attribute("href")
                except (PlaywrightError, PlaywrightTimeoutError) as exc:
                    if _closed_error(exc) or _page_closed(page):
                        raise self._runtime(content, BROWSER_TARGET_CLOSED) from exc
                    continue
                if _href_targets(str(href or ""), content):
                    return item
        return None

    async def _read_initial_data(self, page: Any, content: ZhihuContent, trigger_id: str) -> tuple[Any, str | None]:
        return await self.channel.read_state(
            page,
            "zhihu.initial_data",
            stage="note_detail",
            subject_id=str(content.content_id or ""),
            trigger=trigger_id,
        )

    async def _visit_author(self, detail_page: Any, content: ZhihuContent, detail_visit_id: str) -> str:
        """在详情标签停留结束、关闭前点击作者名，读作者页状态，停留后关闭作者标签。"""

        token = str(content.creator_url_token or "").strip()
        if not _SAFE_TOKEN.fullmatch(token):
            # 详情状态已经读完。空 token / 匿名形状重开详情也不会出现可点的作者链接。
            if author_state_is_anonymous(content):
                raise self._candidate(content, constant.AUTHOR_ANONYMOUS)
            raise self._candidate(content, AUTHOR_LINK_MISSING)
        link = await self._find_author_link(detail_page, content, token)
        if link is None:
            raise self._candidate(content, AUTHOR_LINK_MISSING)
        if not await self._is_visible(link):
            try:
                await pointer_for(detail_page).scroll_into_view(link)
            except ElementNotInView as exc:
                raise self._candidate(content, AUTHOR_LINK_MISSING) from exc
        await self._pause(detail_page, "creator_profile", *AUTHOR_CLICK_PAUSE_SECONDS, page_role="detail")
        click_id = self.channel.action(
            "click_author",
            page_role="detail",
            target={"content_id": str(content.content_id or "")},
            from_visit=detail_visit_id,
        )
        try:
            async with self.channel.context.expect_page(timeout=DETAIL_TAB_TIMEOUT_MS) as opened:
                await link.click(timeout=DETAIL_TAB_TIMEOUT_MS)
            author_page = await opened.value
        except (PlaywrightTimeoutError, TimeoutError) as exc:
            raise self._candidate(content, AUTHOR_LINK_MISSING) from exc
        self.channel.attach(author_page, "author")
        try:
            await self._wait_loaded(author_page)
            await self._raise_if_blocking(author_page)
            if _page_closed(detail_page) or _page_closed(self.search_page):
                raise self._runtime(content, BROWSER_TARGET_CLOSED)
            author_url = getattr(author_page, "url", "") or ""
            url_token = author_page_token(author_url)
            profile_kind = author_page_kind(author_url)
            if not url_token or not profile_kind:
                raise self._candidate(content, AUTHOR_PROFILE_MISSING)
            state_text, visit_id = await self.channel.read_state(
                author_page,
                "zhihu.initial_data",
                stage="creator_profile",
                subject_id=url_token,
                trigger=click_id,
                url_user_id=url_token,
            )
            user = user_from_initial_data(state_text, url_token)
            if user is None or not visit_id:
                raise self._candidate(content, AUTHOR_PROFILE_MISSING)
            apply_author_page(content, user, url_token, profile_kind=profile_kind)
            await self._pause(
                author_page,
                "author_tab",
                *self._author_tab_hold((profile_kind, url_token)),
                page_role="author",
            )
            return visit_id
        finally:
            await self._close_author_tab(author_page, content)
            await self._bring_detail_forward(detail_page)

    async def _find_author_link(self, page: Any, content: ZhihuContent, token: str) -> Any | None:
        """个人主页与机构号主页都可以点。子页链接即使包含同一 token 也不选。"""

        for kind in _AUTHOR_HOME_KINDS:
            locator = page.locator(f"a[href*='/{kind}/{token}']")
            try:
                count = await locator.count()
            except (PlaywrightError, PlaywrightTimeoutError) as exc:
                if _closed_error(exc) or _page_closed(page):
                    raise self._runtime(content, BROWSER_TARGET_CLOSED) from exc
                continue
            for index in range(count):
                item = locator.nth(index)
                try:
                    href = await item.get_attribute("href")
                except (PlaywrightError, PlaywrightTimeoutError) as exc:
                    if _closed_error(exc) or _page_closed(page):
                        raise self._runtime(content, BROWSER_TARGET_CLOSED) from exc
                    continue
                if author_page_token(str(href or "")) == token:
                    return item
        return None

    def _author_tab_hold(self, key: tuple[str, str]) -> tuple[float, float]:
        """即将停留时调用。同一 (profile_kind, url_token) 已成功访问过则用短停留，并记下这次。"""

        repeat = bool(key[0] and key[1]) and key in self._visited_authors
        if key[0] and key[1]:
            self._visited_authors.add(key)
        if repeat:
            return REPEAT_AUTHOR_TAB_HOLD_SECONDS
        return AUTHOR_TAB_HOLD_SECONDS

    async def _space_open(self, content: ZhihuContent) -> None:
        last = self._open_clock.last_open
        if last is not None:
            target = _SPACING_RANDOM.uniform(*DETAIL_OPEN_MIN_INTERVAL_SECONDS)
            remaining = target - (time.monotonic() - last)
            if remaining > 0:
                logger.info(
                    "[ZhihuDetailPages] detail open spacing "
                    f"content_id={content.content_id} wait={remaining:.1f}"
                )
                await asyncio.sleep(remaining)
        self._open_clock.last_open = time.monotonic()

    async def _pause(
        self, page: Any, stage: str, low: float, high: float, *, page_role: str,
    ) -> float:
        seconds = random.uniform(low, high)
        start_seq = self.channel.pause_started()
        if seconds > 0:
            waiter = getattr(page, "wait_for_timeout", None)
            if waiter is None:
                await asyncio.sleep(seconds)
            else:
                await waiter(int(seconds * 1000))
        self.channel.pause_finished(stage, start_seq, seconds, "n/a", page_role=page_role)
        return seconds

    async def _close_author_tab(self, page: Any, content: ZhihuContent) -> None:
        if page is None or _page_closed(page):
            return
        try:
            self.channel.action(
                "close_tab",
                page_role="author",
                target={"content_id": str(content.content_id or "")},
            )
            await page.close()
        except Exception as exc:
            logger.info(
                "[ZhihuDetailPages] author tab close failed "
                f"content_id={content.content_id} error={type(exc).__name__}"
            )

    async def _bring_detail_forward(self, page: Any) -> None:
        bring = getattr(page, "bring_to_front", None)
        if bring is None or _page_closed(page):
            return
        try:
            await bring()
        except Exception as exc:
            logger.info(
                "[ZhihuDetailPages] could not bring the detail page forward "
                f"error={type(exc).__name__}"
            )

    async def _dwell(self, page: Any, content: ZhihuContent) -> None:
        seconds = random.uniform(*DETAIL_DWELL_SECONDS)
        start_seq = self.channel.pause_started()
        began = time.monotonic()
        await self._scroll_detail(page)
        remaining = seconds - (time.monotonic() - began)
        if remaining > 0:
            await asyncio.sleep(remaining)
        self.channel.pause_finished(
            "note_detail", start_seq, seconds, "n/a", page_role="detail",
        )
        logger.info(
            "[ZhihuDetailPages] detail dwell "
            f"content_id={content.content_id} seconds={seconds:.1f}"
        )

    async def _scroll_detail(self, page: Any) -> None:
        try:
            profile = load_behavior_profile("social_high_risk", strict=True)
            await human_scroll(page, profile, intent="detail_page", max_passes=1)
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            if _closed_error(exc) or _page_closed(page):
                raise
        except Exception as exc:
            logger.info(
                "[ZhihuDetailPages] detail scroll skipped "
                f"error={type(exc).__name__}"
            )

    async def _scroll_search(self) -> None:
        try:
            profile = load_behavior_profile("social_high_risk", strict=True)
            await human_scroll(self.search_page, profile, intent="find_detail_card", max_passes=1)
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            if _closed_error(exc) or _page_closed(self.search_page):
                raise self._runtime_bare(BROWSER_TARGET_CLOSED) from exc
        except Exception as exc:
            logger.info(
                "[ZhihuDetailPages] search scroll skipped "
                f"error={type(exc).__name__}"
            )

    async def _best_effort_close(self, page: Any, content: ZhihuContent) -> None:
        if page is None or _page_closed(page):
            return
        try:
            self.channel.action(
                "close_tab",
                page_role="detail",
                target={
                    "content_id": str(content.content_id or ""),
                    "content_type": content.content_type,
                },
            )
            await page.close()
        except Exception as exc:
            logger.info(
                "[ZhihuDetailPages] detail tab close failed "
                f"content_id={content.content_id} error={type(exc).__name__}"
            )

    async def _best_effort_restore(self) -> None:
        bring = getattr(self.search_page, "bring_to_front", None)
        if bring is None or _page_closed(self.search_page):
            return
        try:
            await bring()
        except Exception as exc:
            logger.info(
                "[ZhihuDetailPages] could not bring the search page forward "
                f"error={type(exc).__name__}"
            )

    async def _wait_loaded(self, page: Any) -> None:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=DETAIL_LOAD_TIMEOUT_MS)
        except (PlaywrightTimeoutError, TimeoutError):
            return
        except (PlaywrightError,) as exc:
            if _closed_error(exc) or _page_closed(page):
                raise

    async def _raise_if_blocking(self, page: Any) -> None:
        self._raise_if_closed(page, "detail page")
        code = blocking_code_for_url(getattr(page, "url", "") or "")
        texts: list[str] = []
        if code is None:
            texts = await self._blocking_texts(page)
        if code is None and phrase_hits(texts, ZHIHU_VERIFY_TEXTS):
            code = "captcha_detected"
        if code is None and (
            await self._markers_visible(page, ZHIHU_LOGIN_LOCATORS)
            or phrase_hits(texts, ZHIHU_LOGIN_TEXTS)
        ):
            code = "login_required"
        if code is not None:
            raise self._runtime_bare(code)

    async def _blocking_texts(self, page: Any) -> list[str]:
        """不在搜索结果标题里的短文本块（#253）。读不到时按没有可见文案处理。"""

        try:
            return await short_text_blocks(page, user_content=ZHIHU_USER_CONTENT_SELECTORS)
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            if _closed_error(exc) or _page_closed(page):
                raise self._runtime_bare(BROWSER_TARGET_CLOSED) from exc
            return []
        except Exception:
            return []

    async def _markers_visible(self, page: Any, selectors: tuple[str, ...]) -> bool:
        for selector in selectors:
            try:
                locator = page.locator(selector)
                if await locator.count() == 0:
                    continue
                if await locator.first.is_visible():
                    return True
            except (PlaywrightError, PlaywrightTimeoutError) as exc:
                if _closed_error(exc) or _page_closed(page):
                    raise self._runtime_bare(BROWSER_TARGET_CLOSED) from exc
            except Exception:
                continue
        return False

    async def _is_visible(self, locator: Any) -> bool:
        try:
            return bool(await locator.is_visible())
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            if _closed_error(exc):
                raise self._runtime_bare(BROWSER_TARGET_CLOSED) from exc
            return False

    def _raise_if_closed(self, page: Any, where: str) -> None:
        if _page_closed(page):
            logger.error(f"[ZhihuDetailPages] {where} is closed")
            raise self._runtime_bare(BROWSER_TARGET_CLOSED)

    def _candidate(self, content: ZhihuContent, code: str) -> ZhihuDetailFetchError:
        return ZhihuDetailFetchError(str(content.content_id or ""), code, attempts=1)

    def _runtime(self, content: ZhihuContent, code: str) -> ZhihuDetailFetchError:
        return ZhihuDetailFetchError(
            str(content.content_id or ""), code, attempts=1, runtime_blocking=True,
        )

    def _runtime_bare(self, code: str) -> ZhihuDetailFetchError:
        return ZhihuDetailFetchError("", code, attempts=1, runtime_blocking=True)

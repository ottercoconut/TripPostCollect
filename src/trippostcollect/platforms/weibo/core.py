# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/media_platform/weibo/core.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#

# 声明：本代码仅供学习和研究目的使用。使用者应遵守以下原则：
# 1. 不得用于任何商业用途。
# 2. 使用时应遵守目标平台的使用条款和robots.txt规则。
# 3. 不得进行大规模爬取或对平台造成运营干扰。
# 4. 应合理控制请求频率，避免给目标平台带来不必要的负担。
# 5. 不得用于任何非法或不当的用途。
#
# 详细许可条款请参阅项目根目录下的LICENSE文件。
# 使用本代码即表示您同意遵守上述原则和LICENSE中的所有条款。

# -*- coding: utf-8 -*-
# @Author  : relakkes@gmail.com
# @Time    : 2023/12/23 15:41
# @Desc    : Weibo crawler main workflow code


# TripPostCollect T05：迁自 MediaCrawler 5a68eb5098fcd17308c7fe0b9d53916ae839b303；仅拆分职责与注入依赖。
import logging
from hashlib import sha256
from typing import Any, Dict, List, Optional

from playwright.async_api import (
    BrowserContext,
    BrowserType,
    Error as PlaywrightError,
    Page,
    Playwright,
    async_playwright,
)

from trippostcollect.application.contracts import ImageStagingError, WeiboPorts
from trippostcollect.runtime.image_concurrency import ImageDownloadBatchError, download_images_bounded
from trippostcollect.core.paths import platform_profile_dir
from trippostcollect.records.topic_relevance import topic_relevant_for_web_post
from . import parser as weibo_store
from .client import WEIBO_CONTENT_IMAGE_RULE, WEIBO_STORED_IMAGE_RULE, WeiboClient
from .detail_page import WeiboDetailPages, WeiboOpened, _repair_identity, public_detail_evidence
from .models import (
    PlatformRuntimeError, WeiboDetailFetchError, WeiboImageDownloadError,
)
from .search_page import (
    HOME_URL,
    WeiboPageCapture,
    WeiboSearchPageInvalid,
    WeiboSearchSnapshot,
    search_url,
)
from .time_window import load_configured_time_window

logger = logging.getLogger("TripPostCollect")

class WeiboCrawler:
    context_page: Page
    wb_client: WeiboClient
    browser_context: BrowserContext

    def __init__(self, config, ports: WeiboPorts):
        self.config = config
        self.ports = ports
        self.source_keyword = ""
        self.index_url = HOME_URL
        self.cdp_manager = None
        self._capture: WeiboPageCapture | None = None
        self.detail_pages: WeiboDetailPages | None = None
        self._opened_keyword = ""
        self._time_window = None
        self._time_window_loaded = False
        self._stored_image_index: dict[tuple[str, str], dict] | None = None
        self._repair_outcomes: list[dict[str, Any]] = []

    def _stored_images(self) -> dict[tuple[str, str], dict]:
        if self._stored_image_index is not None:
            return self._stored_image_index
        loader = getattr(self.ports, "stored_images", None)
        index = loader() if self.config.CRAWLER_TYPE == "detail" and loader is not None else {}
        self._stored_image_index = index if isinstance(index, dict) else {}
        return self._stored_image_index

    async def start(self):
        playwright_proxy_format, httpx_proxy_format = None, None
        async with async_playwright() as playwright:
            # Select launch mode based on configuration
            if self.config.ENABLE_CDP_MODE:
                logger.info("[WeiboCrawler] Launching browser with CDP mode")
                # #127：不强制 UA，浏览器自报真实 UA；httpx 头从 navigator.userAgent 读取。
                self.browser_context = await self.launch_browser_with_cdp(
                    playwright,
                    playwright_proxy_format,
                    None,
                    headless=self.config.CDP_HEADLESS,
                )
            else:
                logger.info("[WeiboCrawler] Launching browser with standard mode")
                # Launch a browser context.
                chromium = playwright.chromium
                self.browser_context = await self.launch_browser(chromium, None, None, headless=self.config.HEADLESS)

            # #136：标准模式持久 context 复用自带的第一页，不另开空白页；没有页面时才新建。CDP 与非持久分支照旧新建。
            persistent = self.config.SAVE_LOGIN_STATE and not self.config.ENABLE_CDP_MODE
            pages = self.browser_context.pages if persistent else []
            self.context_page = pages[0] if pages else await self.browser_context.new_page()
            try:
                await self._run_after_browser_ready(httpx_proxy_format)
            finally:
                await self._close_capture()
            logger.info("[WeiboCrawler.start] Weibo Crawler finished ...")

    async def _close_capture(self) -> None:
        capture = getattr(self, "_capture", None)
        if capture is None:
            return
        self._capture = None
        await capture.aclose()

    def _stop_for_block(self, code: str) -> None:
        """登录、验证或频控：搜索模式记运行级停止后返回，不发起搜索，也不在本轮登录。"""

        logger.error(
            "[WeiboCrawler.start] Weibo session blocked code=%s; "
            "run scripts/login_warmup.py --targets weibo before the next formal run",
            code,
        )
        if self.config.CRAWLER_TYPE != "search":
            raise PlatformRuntimeError(f"weibo {code}", code=code)
        self._accumulator().mark_runtime_failed(
            code,
            source_page=1,
            resume_page=1,
            discovery_phase="frontier",
        )

    async def _run_after_browser_ready(self, httpx_proxy_format: Optional[str]) -> None:
        try:
            await self.context_page.goto(
                self.index_url, wait_until="domcontentloaded", timeout=30_000,
            )
        except PlaywrightError as exc:
            logger.warning(
                "[WeiboCrawler.start] Homepage navigation did not settle: %s",
                type(exc).__name__,
            )
        ledger_mode = "repair" if self.config.CRAWLER_TYPE == "detail" else "discovery"
        self._capture = WeiboPageCapture.open(self.browser_context, mode=ledger_mode)
        self._capture.install(self.context_page)
        self.detail_pages = WeiboDetailPages(self._capture, self.context_page)
        blocked = await self._capture.confirm_login(self.context_page)
        if blocked:
            self._stop_for_block(blocked)
            return
        self.wb_client = await self.create_weibo_client(httpx_proxy_format)
        keyword = self.config.KEYWORDS.split(",", maxsplit=1)[0].strip()
        await self._open_search_page(keyword)
        await self.ports.run_required_human_behavior(self.context_page, "weibo")
        if getattr(self.config, "CRAWLER_TYPE", "search") == "detail":
            self.source_keyword = keyword
            await self.repair_specified()
            return
        await self.search()

    async def _open_search_page(self, keyword: str) -> None:
        capture = self._capture
        if capture is None:
            raise RuntimeError("weibo_capture_channel_missing")
        self._apply_time_window(capture)
        capture.begin_navigation()
        await self.context_page.goto(
            search_url(keyword, self._time_window),
            wait_until="domcontentloaded",
            timeout=30_000,
        )
        self._opened_keyword = keyword

    async def search(self) -> None:
        """#211：每轮从搜索第一页点下一页翻到结束标记。不按保存页码恢复，也不做顶部刷新。"""

        logger.info("[WeiboCrawler.search] Begin search weibo keywords")
        discovery_phase = "frontier"
        capture = self._capture
        if capture is None:
            raise RuntimeError("weibo_capture_channel_missing")
        self._apply_time_window(capture)
        accumulator = self._accumulator()
        if self.detail_pages is None:
            self.detail_pages = WeiboDetailPages(capture, self.context_page)
        for raw_keyword in self.config.KEYWORDS.split(","):
            keyword = raw_keyword.strip()
            if not keyword or not accumulator.can_continue:
                continue
            self.source_keyword = keyword
            logger.info("[WeiboCrawler.search] Current search keyword: %s", keyword)
            if keyword != self._opened_keyword:
                await self._open_search_page(keyword)
            page = 1
            while accumulator.can_continue:
                requested_page = page
                logger.info(
                    "[WeiboCrawler.search] search weibo keyword page=%s",
                    requested_page,
                )
                try:
                    snapshot = await capture.read_search(requested_page)
                except WeiboSearchPageInvalid:
                    accumulator.mark_runtime_failed(
                        "search_page_invalid",
                        source_page=requested_page,
                        resume_page=requested_page,
                        discovery_phase=discovery_phase,
                    )
                    return
                except PlatformRuntimeError as exc:
                    accumulator.mark_runtime_failed(
                        exc.code,
                        source_page=requested_page,
                        resume_page=requested_page,
                        discovery_phase=discovery_phase,
                    )
                    return
                if snapshot.stop_detail and not snapshot.cards:
                    self._mark_search_exhausted(accumulator, snapshot, requested_page, discovery_phase)
                    return
                unknown = self._unknown_candidates(accumulator, snapshot)
                accumulator.begin_batch()
                processed_count = 0
                for candidate in unknown:
                    # #227：卡片已标明纯视频时不点开详情。语义与 opened.video 相同，原因键分开。
                    if candidate.video_only:
                        processed_count += 1
                        self._count_skip(accumulator, "video_card")
                        accumulator.consider(candidate.mid, valid=False)
                        continue
                    try:
                        opened = await self.detail_pages.open_from_search(candidate)
                    except WeiboDetailFetchError as exc:
                        if exc.runtime_blocking:
                            accumulator.mark_runtime_failed(
                                exc.code,
                                source_page=requested_page,
                                resume_page=requested_page,
                                discovery_phase=discovery_phase,
                            )
                            processed_count += 1
                            break
                        logger.error(
                            "[WeiboCrawler.search] Skip note after detail attempts failed "
                            "mid=%s code=%s attempts=%s",
                            candidate.mid,
                            exc.code,
                            exc.attempts,
                        )
                        processed_count += 1
                        if accumulator.skip_candidate_failure(
                            candidate.mid,
                            failure_scope="post",
                            detail="content_detail_failed",
                            error_code=exc.code,
                            attempts=exc.attempts,
                            retryable=exc.retryable,
                            source_page=requested_page,
                            discovery_phase=discovery_phase,
                        ):
                            break
                        continue
                    processed_count += 1
                    if not isinstance(opened, WeiboOpened):
                        self._count_skip(accumulator, "no_record")
                        continue
                    if opened.video:
                        self._count_skip(accumulator, "video")
                        accumulator.consider(candidate.mid, valid=False)
                        continue
                    record = opened.record
                    if record is None:
                        self._count_skip(accumulator, "no_record")
                        continue
                    record["source_keyword"] = self.source_keyword
                    record["last_modify_ts"] = self.ports.current_timestamp()
                    skip_code = weibo_store.structural_skip_code(record)
                    if skip_code:
                        self._count_skip(accumulator, f"structural:{skip_code}")
                        if accumulator.skip_candidate_failure(
                            candidate.mid,
                            failure_scope="post",
                            detail="content_detail_failed",
                            error_code=skip_code,
                            attempts=1,
                            retryable=False,
                            source_page=requested_page,
                            discovery_phase=discovery_phase,
                        ):
                            break
                        continue
                    try:
                        await self.get_note_images(record)
                    except WeiboImageDownloadError as exc:
                        if self.ports.is_runtime_blocking_image_error(exc.code):
                            accumulator.mark_runtime_failed(
                                exc.code,
                                source_page=requested_page,
                                resume_page=requested_page,
                                discovery_phase=discovery_phase,
                            )
                            break
                        self._count_skip(accumulator, f"image:{exc.code}")
                        if accumulator.skip_candidate_failure(
                            candidate.mid,
                            failure_scope="image",
                            detail="image_download_failed",
                            error_code=exc.code,
                            attempts=exc.attempts,
                            source_index=exc.source_index,
                            source_page=requested_page,
                            discovery_phase=discovery_phase,
                        ):
                            break
                        continue
                    await self.update_weibo_note(record)
                    if accumulator.consider(
                        candidate.mid,
                        valid=topic_relevant_for_web_post(
                            "weibo", record, fallback_keyword=keyword,
                        ),
                    ):
                        break
                batch_complete = processed_count >= len(unknown)
                resume_page = requested_page + 1 if batch_complete and snapshot.has_more else requested_page
                if accumulator.finish_batch(
                    source_page=requested_page,
                    source_has_more=snapshot.has_more,
                    raw_batch_count=len(snapshot.cards),
                    resume_page=resume_page,
                    batch_complete=batch_complete,
                    discovery_phase=discovery_phase,
                    count_stagnation=True,
                ):
                    return
                if snapshot.stop_detail:
                    self._mark_search_exhausted(
                        accumulator,
                        snapshot,
                        requested_page,
                        discovery_phase,
                        batch_complete=batch_complete,
                    )
                    return
                try:
                    await capture.turn_page()
                except WeiboSearchPageInvalid:
                    accumulator.mark_runtime_failed(
                        "search_page_invalid",
                        source_page=requested_page,
                        resume_page=requested_page,
                        discovery_phase=discovery_phase,
                    )
                    return
                page += 1

    def _count_skip(self, accumulator: Any, reason: str) -> None:
        note = getattr(accumulator, "note_skip_reason", None)
        if callable(note):
            note(reason)

    def _record_repair_outcome(
        self,
        post_id: str,
        *,
        error_code: str,
        evidence_source: str,
        attempts: int,
        retryable: bool,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        identity = str(post_id or "").strip()
        if not identity or "://" in identity:
            return
        item: dict[str, Any] = {
            "platform_post_id": identity,
            "error_code": str(error_code),
            "evidence_source": str(evidence_source),
            "attempts": max(1, int(attempts)),
            "retryable": bool(retryable),
        }
        public = public_detail_evidence(evidence)
        if public:
            item["evidence"] = public
        self._repair_outcomes.append(item)
        writer = getattr(self.ports, "write_repair_outcomes", None)
        if callable(writer):
            writer(list(self._repair_outcomes))

    async def repair_specified(self) -> None:
        """行为阶段已经在搜索页完成。逐条 navigate 打开清单里的桌面详情。"""

        pages = self.detail_pages
        if pages is None:
            raise RuntimeError("weibo_capture_channel_missing")
        self._repair_outcomes = []
        for raw in tuple(getattr(self.config, "WEIBO_SPECIFIED_ID_LIST", ()) or ()):
            url = str(raw or "").strip()
            post_id = _repair_post_id(url)
            try:
                opened = await pages.open_by_navigate(url)
            except WeiboDetailFetchError as exc:
                if exc.runtime_blocking:
                    raise PlatformRuntimeError(str(exc), code=exc.code) from exc
                logger.warning(
                    "[WeiboCrawler.repair_specified] skip unavailable detail url=%s code=%s",
                    url,
                    exc.code,
                )
                self._record_repair_outcome(
                    post_id,
                    error_code=exc.code,
                    evidence_source="weibo_detail",
                    attempts=exc.attempts,
                    retryable=exc.retryable,
                    evidence=exc.evidence,
                )
                continue
            if not isinstance(opened, WeiboOpened) or opened.video or opened.record is None:
                video = isinstance(opened, WeiboOpened) and opened.video
                self._record_repair_outcome(
                    post_id,
                    error_code="repair_target_video" if video else "repair_target_no_record",
                    evidence_source="weibo_video" if video else "weibo_no_record",
                    attempts=1,
                    retryable=False,
                )
                continue
            record = dict(opened.record)
            record["source_keyword"] = self.source_keyword
            record["last_modify_ts"] = self.ports.current_timestamp()
            skip_code = weibo_store.structural_skip_code(record)
            if skip_code:
                self._record_repair_outcome(
                    post_id,
                    error_code=skip_code,
                    evidence_source="weibo_structural",
                    attempts=1,
                    retryable=False,
                )
                continue
            try:
                await self.get_note_images(record)
            except WeiboImageDownloadError as exc:
                if self.ports.is_runtime_blocking_image_error(exc.code):
                    raise PlatformRuntimeError(str(exc), code=exc.code) from exc
                logger.warning(
                    "[WeiboCrawler.repair_specified] skip image failure note_id=%s code=%s",
                    record.get("note_id"),
                    exc.code,
                )
                self._record_repair_outcome(
                    post_id or str(record.get("note_id") or ""),
                    error_code=exc.code,
                    evidence_source="weibo_image",
                    attempts=exc.attempts,
                    retryable=exc.code == "image_download_retryable",
                )
                continue
            await self.update_weibo_note(record)

    def _ensure_time_window(self) -> None:
        if self._time_window_loaded:
            return
        self._time_window = load_configured_time_window()
        self._time_window_loaded = True

    def _apply_time_window(self, capture: WeiboPageCapture | None) -> None:
        self._ensure_time_window()
        if capture is not None:
            capture.time_window = self._time_window

    def _accumulator(self) -> Any:
        self._ensure_time_window()
        accumulator = self.ports.accumulator()
        if self._time_window is not None:
            accumulator.time_window = self._time_window.audit()
        return accumulator

    def _unknown_candidates(self, accumulator: Any, snapshot: WeiboSearchSnapshot) -> list:
        pending: set[str] = set()
        unknown = []
        for candidate in snapshot.cards:
            mid = candidate.mid
            if accumulator.is_known(mid) or mid in pending:
                continue
            pending.add(mid)
            unknown.append(candidate)
        return unknown

    def _mark_search_exhausted(
        self,
        accumulator: Any,
        snapshot: WeiboSearchSnapshot,
        source_page: int,
        discovery_phase: str,
        *,
        batch_complete: bool = True,
    ) -> None:
        accumulator.mark_source_exhausted(
            snapshot.stop_detail or "search_page_invalid",
            source_page=source_page,
            raw_batch_count=len(snapshot.cards),
            resume_page=source_page,
            source_has_more=False,
            batch_complete=batch_complete,
            discovery_phase=discovery_phase,
            source_visit_id=snapshot.visit_id or None,
            source_page_info=snapshot.page_info,
            source_max_page=snapshot.max_page,
            page_cap_reached=snapshot.page_cap_reached,
        )


    async def get_note_images(self, record: Dict):
        """下载本条 pic_infos 正文图，并按 cdn_direct 登记。"""

        if not self.config.ENABLE_GET_MEIDAS:
            logger.info("[WeiboCrawler.get_note_images] Crawling image mode is not enabled")
            return
        note_id = str(record.get("note_id") or "")
        image_assets = list(record.get("image_assets") or [])
        if not image_assets:
            return
        capture = self._capture
        recorded: list[tuple[int, str]] = []
        initial_images = list((record.get("content_visit_refs") or {}).get("images") or [])

        reused_paths: dict[int, str] = {}
        stored_index = self._stored_images()

        def reuse_asset(asset: Dict) -> tuple[bytes, str] | None:
            asset_key = weibo_store.weibo_source_asset_key(
                asset.get("pid"), str(asset.get("url") or "")
            )
            if not asset_key.startswith("weibo:pid:"):
                return None
            entry = stored_index.get((note_id, asset_key))
            if entry is None:
                return None
            opener = getattr(self.ports, "open_stored_image", None)
            opened = opener(entry) if opener is not None else "missing_file"
            if isinstance(opened, str):
                logger.warning(
                    "stored_image_unused note_id=%s source_index=%s reason=%s",
                    note_id,
                    asset.get("source_index"),
                    opened,
                )
                return None
            content, path = opened
            return content, str(path)

        async def fetch(asset: Dict) -> tuple[bytes | None, int]:
            source_index = int(asset["source_index"])
            reused = reuse_asset(asset)
            if reused is not None:
                content, stored_path = reused
                reused_paths[source_index] = stored_path
                return content, 0
            urls = list(asset.get("urls") or [asset.get("url")])
            return await self.ports.fetch_image_bytes_with_retry(
                lambda urls=urls: self.wb_client.get_note_image(urls),
                logger=logger,
                label=(
                    f"platform=weibo note_id={note_id} "
                    f"source_index={source_index}"
                ),
            )

        def on_success(asset: Dict, content: bytes, attempts: int) -> None:
            del attempts
            if capture is None:
                return
            digest = sha256(content).hexdigest()
            asset_key = weibo_store.weibo_source_asset_key(asset.get("pid"), str(asset.get("url") or ""))
            source_index = int(asset["source_index"])
            if source_index in reused_paths:
                visit_id = capture.channel.record_stored_image(
                    stage="note_image",
                    rule=WEIBO_STORED_IMAGE_RULE,
                    subject_id=note_id,
                    asset_key=asset_key,
                    sha256=digest,
                )
            else:
                visit_id = capture.channel.record_direct_visit(
                    source="cdn_direct",
                    stage="note_image",
                    rule=WEIBO_CONTENT_IMAGE_RULE,
                    subject_id=note_id,
                    trigger=None,
                    status=200,
                    asset_key=asset_key,
                    sha256=digest,
                )
            recorded.append((int(asset["source_index"]), visit_id))
            refs = dict(record.get("content_visit_refs") or {})
            refs["images"] = [
                *initial_images,
                *[item_id for _index, item_id in sorted(recorded)],
            ]
            record["content_visit_refs"] = refs

        try:
            downloaded = await download_images_bounded(
                image_assets, fetch=fetch, on_success=on_success,
            )
        except ImageDownloadBatchError as exc:
            failed_asset = next(
                asset for asset in image_assets if int(asset["source_index"]) == exc.source_index
            )
            await self.record_weibo_note_image_failure(
                note_id,
                {
                    **failed_asset,
                    "attempts": exc.attempts,
                    "http_status": exc.http_status,
                    "error_code": exc.code,
                },
            )
            raise WeiboImageDownloadError(
                note_id, exc.source_index, exc.code, exc.attempts
            ) from exc
        fetched_assets = []
        for asset, content, attempts in downloaded:
            source_index = int(asset["source_index"])
            stored_path = reused_paths.get(source_index)
            item = {
                **asset,
                "content": content,
                "attempts": 0 if stored_path else attempts,
                "http_status": None if stored_path else 200,
            }
            if stored_path:
                item["stored_source_path"] = stored_path
            fetched_assets.append(item)
        try:
            await self.update_weibo_note_images(note_id, fetched_assets)
        except ImageStagingError as exc:
            source_index = int(exc.source_index or 0)
            failed_asset = next(
                (
                    asset
                    for asset in fetched_assets
                    if int(asset["source_index"]) == source_index
                ),
                image_assets[0],
            )
            await self.record_weibo_note_image_failure(
                note_id,
                {
                    **failed_asset,
                    "attempts": int(failed_asset.get("attempts") or 1),
                    "http_status": 200,
                    "error_code": exc.code,
                },
            )
            raise WeiboImageDownloadError(
                note_id,
                source_index,
                exc.code,
                int(failed_asset.get("attempts") or 1),
            ) from exc

    async def create_weibo_client(self, httpx_proxy: Optional[str]) -> WeiboClient:
        """正文图只带浏览器 UA。代理参数保留调用签名，图片请求不使用它。"""

        logger.info("[WeiboCrawler.create_weibo_client] Begin create weibo image client")
        _ = httpx_proxy
        capture = self._capture
        if capture is None:
            raise RuntimeError("weibo_capture_channel_missing")
        user_agent, _visit = await capture.channel.read_state(
            self.context_page,
            "weibo.user_agent",
            stage="browser_ua",
            subject_id=None,
            trigger=None,
        )
        return WeiboClient(user_agent=str(user_agent or ""), ports=self.ports.client)

    async def launch_browser(
        self,
        chromium: BrowserType,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """Launch browser and create browser context"""
        logger.info("[WeiboCrawler.launch_browser] Begin create browser context ...")
        # #211：持久 profile 是唯一登录态。不再创建不带登录态的临时上下文。
        _ = (playwright_proxy, user_agent)
        return await self.ports.launch_profile_context(
            chromium, platform_profile_dir("weibo"), headless=headless,
        )

    async def launch_browser_with_cdp(
        self,
        playwright: Playwright,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """
        Launch browser with CDP mode
        """
        try:
            self.cdp_manager = self.ports.browser_manager()
            browser_context = await self.cdp_manager.launch_and_connect(
                playwright=playwright,
                playwright_proxy=playwright_proxy,
                user_agent=user_agent,
                headless=headless,
            )

            # Display browser information
            browser_info = await self.cdp_manager.get_browser_info()
            logger.info(f"[WeiboCrawler] CDP browser info: {browser_info}")

            return browser_context

        except Exception as e:
            logger.error(f"[WeiboCrawler] CDP mode startup failed, falling back to standard mode: {e}")
            # Fallback to standard mode
            chromium = playwright.chromium
            return await self.launch_browser(chromium, playwright_proxy, user_agent, headless)

    async def close(self):
        """Close browser context"""
        await self._close_capture()
        # Special handling if using CDP mode
        if self.cdp_manager:
            await self.cdp_manager.cleanup()
            self.cdp_manager = None
        else:
            await self.browser_context.close()
        logger.info("[WeiboCrawler.close] Browser context closed ...")

    async def update_weibo_note(self, note_item: Dict):
        """写出已经投影的记录，或把 show/side_user 包投影后再写出。"""

        if note_item.get("note_id") and note_item.get("content_detail_source") == "desktop_detail":
            record = dict(note_item)
        else:
            parsed = weibo_store.parse_weibo_detail(
                note_item.get("status") or note_item.get("mblog") or {},
                note_item.get("side_user") or {},
                mblogid=str(note_item.get("mblogid") or ""),
                source_keyword=self.source_keyword,
                current_timestamp=self.ports.current_timestamp,
                visit_refs=note_item.get("content_visit_refs") or {},
            )
            record = parsed.record
        if not record:
            return
        record["source_keyword"] = self.source_keyword or record.get("source_keyword") or ""
        record["last_modify_ts"] = self.ports.current_timestamp()
        logger.info(
            "[store.weibo.update_weibo_note] weibo note id:%s images:%s",
            record.get("note_id"),
            record.get("image_count"),
        )
        await self.ports.store_factory().store_content(content_item=record)

    async def update_weibo_note_images(self, note_id: str, image_content_items: List[Dict]):
        return await self.ports.image_stager().store_post_images(note_id, image_content_items)

    async def record_weibo_note_image_failure(self, note_id: str, image_content_item: Dict):
        return await self.ports.image_stager().record_failure(note_id, image_content_item)


def _repair_post_id(url: str) -> str:
    _author_id, mid = _repair_identity(url)
    return mid


def bind_weibo_crawler(config, ports_factory):
    """给 worker 的无参 crawler 类绑定装配；每个实例独立构造快照与端口。"""
    class ConfiguredWeiboCrawler(WeiboCrawler):
        def __init__(self):
            options, ports = ports_factory(config)
            super().__init__(options, ports)

    ConfiguredWeiboCrawler.__name__ = WeiboCrawler.__name__
    return ConfiguredWeiboCrawler

# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/media_platform/zhihu/core.py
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

# TripPostCollect：T07 迁入根平台；来源 MediaCrawler 5a68eb5098fcd17308c7fe0b9d53916ae839b303，许可见 resources/licenses/MediaCrawler-LICENSE。

import asyncio
from hashlib import sha256
import logging
from typing import Dict, List, Optional, cast, Any
from urllib.parse import quote
from playwright.async_api import BrowserContext, BrowserType, Page, Playwright
from trippostcollect.application.contracts import ImageStagingError, ZhihuSettings, ZhihuPorts
from trippostcollect.core.paths import PROFILE_VIEWPORT, platform_profile_dir
from trippostcollect.records.topic_relevance import topic_relevant_for_web_post
from trippostcollect.runtime.image_concurrency import ImageDownloadBatchError, download_images_bounded
from trippostcollect.runtime.image_retry import is_runtime_blocking_image_error
from . import models as constant
from .models import (
    ZhihuContent, ZhihuSearchPage, DataFetchError, PlatformRuntimeError,
    ZhihuImageDownloadError, ZhihuDetailFetchError,
)
from .client import ZHIHU_CONTENT_IMAGE_RULE, ZhiHuClient
from .detail_page import DetailOpenClock, ZhihuDetailPages, bare_admit_answer_id
from .parser import ZhihuExtractor, judge_zhihu_url, merge_search_content_detail
from .search_capture import ZhihuPageCapture
from . import parser as zhihu_store

logger = logging.getLogger("TripPostCollect")

class ZhihuCrawler:
    context_page: Page
    zhihu_client: ZhiHuClient
    browser_context: BrowserContext
    cdp_manager: Optional[Any]

    @classmethod
    def with_dependencies(cls, factory):
        """返回仍由本站定义的 worker 类；每次构造独立装配，避免全局配置。"""
        class ZhihuCrawler(cls):
            def __init__(self):
                super().__init__(*factory())

        return ZhihuCrawler

    def __init__(self, settings: ZhihuSettings, ports: ZhihuPorts) -> None:
        self.settings = settings
        self.ports = ports
        self.source_keyword = ""
        self.index_url = "https://www.zhihu.com"
        self._extractor = ZhihuExtractor()
        self.cdp_manager = None
        self.ip_proxy_pool = None  # Proxy IP pool for automatic proxy refresh
        self._page_capture: ZhihuPageCapture | None = None
        self._opened_search_keyword: str | None = None
        # 每次详情都新建 ZhihuDetailPages，作者停留记忆放在 crawler 上，一轮共用，不落盘。
        self._visited_author_keys: set[tuple[str, str]] = set()
        self._detail_open_clock = DetailOpenClock()
        self._repair_outcomes: list[dict[str, Any]] = []


    async def _activate_latest_zhihu_page(self) -> None:
        try:
            pages = [page for page in self.browser_context.pages if not page.is_closed()]
        except Exception:
            return
        for page in reversed(pages):
            if "zhihu.com" in (page.url or ""):
                self.context_page = page
                return

    async def _close_stale_pages(self, keep_page: Page) -> None:
        try:
            pages = [page for page in self.browser_context.pages if not page.is_closed()]
        except Exception:
            return

        closed_count = 0
        for page in pages:
            if page is keep_page:
                continue
            try:
                await page.close(run_before_unload=False)
                closed_count += 1
            except Exception as exc:
                logger.warning(
                    f"[ZhihuCrawler] Failed to close stale browser tab {page.url}: {exc}"
                )

        if closed_count:
            logger.info(f"[ZhihuCrawler] Closed {closed_count} stale browser tabs")

    async def _wait_for_initial_login_settle(self) -> None:
        settle_seconds = self.ports.initial_settle_seconds()
        await self._activate_latest_zhihu_page()
        try:
            await self.context_page.wait_for_load_state("domcontentloaded", timeout=30_000)
        except Exception:
            pass
        try:
            await self.context_page.wait_for_load_state("networkidle", timeout=30_000)
        except Exception:
            pass
        if settle_seconds > 0:
            logger.info(
                f"[ZhihuCrawler] Waiting {settle_seconds:.1f}s for Zhihu login state settle ..."
            )
            await asyncio.sleep(settle_seconds)
        await self._activate_latest_zhihu_page()

    def _detail_pages(self) -> ZhihuDetailPages:
        capture = self._page_capture
        if capture is None:
            raise RuntimeError("zhihu_capture_channel_missing")
        return ZhihuDetailPages(
            capture,
            self._extractor,
            self.context_page,
            visited_authors=self._visited_author_keys,
            open_clock=self._detail_open_clock,
        )

    async def enrich_search_content_detail(
        self,
        content: ZhihuContent,
    ) -> ZhihuContent:
        """每条回答/文章都点开详情页。正文、图片和互动以详情页页面状态为准。"""
        if content.content_type not in {
            constant.ANSWER_NAME,
            constant.ARTICLE_NAME,
        }:
            return content
        detail = await self._detail_pages().open_from_search(content)
        merge_search_content_detail(content, detail)
        return content

    async def start(self) -> None:
        """
        Start the crawler
        Returns:

        """
        self._visited_author_keys = set()
        playwright_proxy_format = None
        try:
            async with self.ports.async_playwright() as playwright:
                # Choose launch mode based on configuration
                if self.settings.ENABLE_CDP_MODE:
                    logger.info("[ZhihuCrawler] Launching browser in CDP mode")
                    # #127：不强制 UA，浏览器自报真实 UA；httpx 头从 navigator.userAgent 读取。
                    self.browser_context = await self.launch_browser_with_cdp(
                        playwright,
                        playwright_proxy_format,
                        None,
                        headless=self.settings.CDP_HEADLESS,
                    )
                else:
                    logger.info("[ZhihuCrawler] Launching browser in standard mode")
                    # Launch a browser context.
                    chromium = playwright.chromium
                    self.browser_context = await self.launch_browser(
                        chromium, None, None, headless=self.settings.HEADLESS
                    )

                self.context_page = await self.browser_context.new_page()
                # #185：在首页导航前挂上页面取数通道，才能截获页面自己的 /api/v4/me。
                ledger_mode = "repair" if self.settings.CRAWLER_TYPE == "detail" else "discovery"
                self._page_capture = ZhihuPageCapture.open(self.browser_context, mode=ledger_mode)
                self._page_capture.install(self.context_page)
                await self._close_stale_pages(self.context_page)
                try:
                    await self.context_page.goto(
                        self.index_url,
                        wait_until="domcontentloaded",
                        timeout=30_000,
                    )
                except Exception as exc:
                    logger.warning(
                        f"[ZhihuCrawler.start] Initial homepage navigation did not settle: {exc}"
                    )
                # #113：持久 profile 是知乎登录态的唯一来源；不向浏览器注入快照 Cookie，
                # 否则会用无 expires/httpOnly/secure 的副本覆盖 profile 中的实时 z_c0。
                await self._wait_for_initial_login_settle()
                await self._close_stale_pages(self.context_page)
                self._page_capture.install(self.context_page)

                search_cookie_keyword = self.settings.KEYWORDS.split(",", maxsplit=1)[0].strip()
                # 正文图仍用浏览器外 CDN；UA 经已登记的状态脚本从浏览器读取。
                self.zhihu_client = await self.create_zhihu_client()
                if not await self._page_capture.confirm_login():
                    self._stop_for_login_required()
                    return

                logger.info(
                    "[ZhihuCrawler.start] Zhihu navigating to the keyword search page"
                )
                await self._open_search_page(search_cookie_keyword)
                await self.ports.run_required_human_behavior(self.context_page, "zhihu")
                if self.settings.CRAWLER_TYPE == "search":
                    # Search for notes and retrieve their comment information.
                    await self.search()
                elif self.settings.CRAWLER_TYPE == "detail":
                    # Get the information and comments of the specified post
                    self.source_keyword = search_cookie_keyword
                    await self.get_specified_notes()
                else:
                    pass

                logger.info("[ZhihuCrawler.start] Zhihu Crawler finished ...")
        finally:
            await self._close_page_capture()

    def _stop_for_login_required(self) -> None:
        """登录态未通过 /me 复验：运行级阻断结束，提示操作人先跑 warmup，不在本轮重新登录。"""
        logger.error(
            "[ZhihuCrawler.start] Zhihu login state is invalid in the persistent profile; "
            "run scripts/login_warmup.py --platforms zhihu before the next formal run"
        )
        if self.settings.CRAWLER_TYPE != "search":
            raise PlatformRuntimeError("zhihu login state invalid", code="login_required")
        accumulator = self.ports.accumulator_factory("zhihu")
        accumulator.mark_runtime_failed(
            "login_required",
            source_page=1,
            resume_page=1,
            discovery_phase="frontier",
        )

    async def search(self) -> None:
        """#185：每轮从搜索第一页滚到 paging.is_end，不按保存页码恢复，也不做顶部刷新。"""
        logger.info("[ZhihuCrawler.search] Begin search zhihu keywords")
        accumulator = self.ports.accumulator_factory("zhihu")
        discovery_phase = "frontier"
        for keyword in self.settings.KEYWORDS.split(","):
            keyword = keyword.strip()
            self.source_keyword = keyword
            logger.info(
                f"[ZhihuCrawler.search] Current search keyword: {keyword}"
            )
            if self._page_capture is not None and keyword != self._opened_search_keyword:
                await self._open_search_page(keyword)
            page = 1
            while accumulator.can_continue:
                try:
                    requested_page = page
                    logger.info(
                        f"[ZhihuCrawler.search] search zhihu keyword: {keyword}, "
                        f"page: {requested_page}"
                    )
                    search_page: ZhihuSearchPage = await self._next_search_page(requested_page)
                    # #113：只有原始 paging.is_end=true 才是来源耗尽证据；过滤后为空的页
                    # （例如整页都是 zvideo 或非内容卡片）照常完成批次并翻到下一页。
                    raw_batch_count = search_page.raw_count
                    source_has_more = not search_page.is_end
                    if raw_batch_count == 0:
                        logger.info("[ZhihuCrawler.search] paging.is_end=true on an empty page")
                        if discovery_phase == "frontier":
                            accumulator.mark_source_exhausted(
                                "paging_is_end",
                                source_page=requested_page,
                                raw_batch_count=0,
                                resume_page=requested_page,
                                source_has_more=False,
                                discovery_phase=discovery_phase,
                                source_visit_id=search_page.visit_id or None,
                            )
                        break

                    content_list: List[ZhihuContent] = search_page.contents
                    pending_content_ids: set[str] = set()
                    unknown_contents: List[ZhihuContent] = []
                    for content in content_list:
                        content_id = str(content.content_id or "")
                        if accumulator.is_known(content_id) or (
                            content_id and content_id in pending_content_ids
                        ):
                            continue
                        if content_id:
                            pending_content_ids.add(content_id)
                        unknown_contents.append(content)
                    content_list = unknown_contents
                    await self._pause_before_details(self.settings.CRAWLER_MAX_SLEEP_SEC)
                    logger.info(
                        f"[ZhihuCrawler.search] Sleeping for {self.settings.CRAWLER_MAX_SLEEP_SEC} "
                        f"seconds after page {requested_page}"
                    )

                    page += 1
                    accumulator.begin_batch()
                    # zvideo 在解析阶段已丢弃；这里只计为已处理候选并进入候选记忆，不写内容记录。
                    for video_id in search_page.video_ids:
                        if not accumulator.is_known(video_id):
                            accumulator.consider(video_id, valid=False)
                    processed_count = 0
                    stored_contents: List[ZhihuContent] = []
                    for content in content_list:
                        content_id = str(content.content_id or "")
                        try:
                            content = await self.enrich_search_content_detail(content)
                        except ZhihuDetailFetchError as exc:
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
                                "[ZhihuCrawler.search] Skip content after detail "
                                f"attempts failed: {exc!r}"
                            )
                            processed_count += 1
                            should_stop = accumulator.skip_candidate_failure(
                                content_id or str(exc.content_id or ""),
                                failure_scope="post",
                                detail="content_detail_failed",
                                error_code=exc.code,
                                attempts=exc.attempts,
                                # #254：落到 404 页或首页不可重试，仍照常进入已处理记忆。
                                retryable=exc.code not in constant.DETAIL_NO_RETRY_CODES,
                                source_page=requested_page,
                                discovery_phase=discovery_phase,
                            )
                            if should_stop:
                                break
                            continue
                        observed_detail = (
                            content.content_detail_status == "detail_observed"
                            and content.content_detail_source
                            in {
                                "search_content",
                                "answer_detail",
                                "article_detail",
                            }
                        )
                        # #191：已观察的回答/文章允许零张正文图；有图时仍须投影出正文图再下载。
                        image_ready = observed_detail and (
                            bool(zhihu_store.zhihu_content_image_assets(content))
                            or content.content_type
                            in {constant.ANSWER_NAME, constant.ARTICLE_NAME}
                        )
                        valid = bool(
                            content.content_id
                            and content.content_type in {
                                constant.ANSWER_NAME,
                                constant.ARTICLE_NAME,
                            }
                            and content.content_text
                            and content.created_time
                            and content.author_platform_id
                            and content.user_nickname
                            and image_ready
                            and content.followers_observed
                        )
                        if valid:
                            try:
                                await self.get_content_images(content)
                            except ZhihuImageDownloadError as exc:
                                if is_runtime_blocking_image_error(exc.code):
                                    accumulator.mark_runtime_failed(
                                        exc.code,
                                        source_page=requested_page,
                                        resume_page=requested_page,
                                        discovery_phase=discovery_phase,
                                    )
                                    processed_count += 1
                                    break
                                should_stop = accumulator.skip_candidate_failure(
                                    str(content.content_id or ""),
                                    failure_scope="image",
                                    detail="image_download_failed",
                                    error_code=exc.code,
                                    attempts=exc.attempts,
                                    source_index=exc.source_index,
                                    source_page=requested_page,
                                    discovery_phase=discovery_phase,
                                )
                                processed_count += 1
                                if should_stop:
                                    break
                                continue
                        processed_count += 1
                        stored_contents.append(content)
                        await self._store_content(content)
                        should_stop = accumulator.consider(
                            str(content.content_id or ""),
                            valid=valid
                            and topic_relevant_for_web_post(
                                "zhihu",
                                content.model_dump(),
                                fallback_keyword=keyword,
                            ),
                        )
                        if should_stop:
                            break

                    batch_complete = processed_count >= len(content_list)
                    resume_page = page if batch_complete else requested_page
                    if accumulator.finish_batch(
                        source_page=requested_page,
                        source_has_more=source_has_more,
                        raw_batch_count=raw_batch_count,
                        resume_page=resume_page,
                        batch_complete=batch_complete,
                        discovery_phase=discovery_phase,
                        count_stagnation=discovery_phase == "frontier",
                    ):
                        break
                    if search_page.is_end:
                        if discovery_phase == "frontier":
                            accumulator.mark_source_exhausted(
                                "paging_is_end",
                                source_page=requested_page,
                                raw_batch_count=raw_batch_count,
                                resume_page=resume_page,
                                source_has_more=False,
                                batch_complete=batch_complete,
                                discovery_phase=discovery_phase,
                                source_visit_id=search_page.visit_id or None,
                            )
                        break
                except DataFetchError as exc:
                    # 登录失效、频控与响应无效保留各自错误码；其余请求失败统一为 search_request_failed。
                    code = getattr(exc, "code", "") or "search_request_failed"
                    logger.error(f"[ZhihuCrawler.search] Search request failed: {code}")
                    accumulator.mark_runtime_failed(
                        code,
                        source_page=page,
                        resume_page=page,
                        discovery_phase=discovery_phase,
                    )
                    return


    async def _open_search_page(self, keyword: str) -> None:
        """导航到本轮关键词搜索页。第一页 search_v3 由这次加载发出。"""
        capture = self._page_capture
        if capture is None:
            raise RuntimeError("zhihu_capture_channel_missing")
        capture.begin_navigation()
        try:
            await self.context_page.goto(
                self._search_page_url(keyword),
                wait_until="domcontentloaded",
                timeout=30_000,
            )
        except Exception as exc:
            logger.warning(
                f"[ZhihuCrawler.start] Search-page navigation did not settle: {exc}"
            )
        await capture.settle_pause()
        self._opened_search_keyword = keyword

    async def _next_search_page(self, page_number: int) -> ZhihuSearchPage:
        capture = self._page_capture
        if capture is None:
            raise RuntimeError("zhihu_capture_channel_missing")
        return await capture.next_page(page_number, self._extractor)

    async def _close_page_capture(self) -> None:
        capture = getattr(self, "_page_capture", None)
        if capture is None:
            return
        self._page_capture = None
        await capture.aclose()

    def _remember_repair_outcome(self, post_id: str, exc: ZhihuDetailFetchError) -> None:
        """记下修复目标的终态细码。不写 seen、排除表或 checkpoint。

        不可得（准入落点 #209，404 页或首页 #254）与作者字段不可满足（匿名 #256）都不可重试。
        只有不可得码会进入 content_unavailable_targets；匿名作者仍是候选失败。
        """

        identity = str(post_id or "").strip()
        recorded = constant.ZHIHU_UNAVAILABLE_CODES | constant.AUTHOR_FIELD_UNSATISFIED_CODES
        if not identity or "://" in identity or exc.code not in recorded:
            return
        item = {
            "platform_post_id": identity,
            "error_code": str(exc.code),
            "evidence_source": (
                "zhihu_admit" if exc.code in constant.ADMIT_UNAVAILABLE_CODES else "zhihu_detail"
            ),
            "attempts": max(1, int(exc.attempts)),
            "retryable": False,
        }
        self._repair_outcomes.append(item)
        writer = getattr(self.ports, "write_repair_outcomes", None)
        if callable(writer):
            writer(list(self._repair_outcomes))

    async def get_note_detail(
        self, full_note_url: str, semaphore: asyncio.Semaphore
    ) -> Optional[ZhihuContent]:
        """
        Get note detail
        Args:
            full_note_url: str
            semaphore:

        Returns:

        """
        async with semaphore:
            logger.info(
                f"[ZhihuCrawler.get_specified_notes] Begin get specified note {full_note_url}"
            )
            note_type: str = judge_zhihu_url(full_note_url)
            bare_id = bare_admit_answer_id(full_note_url)
            if note_type == constant.VIDEO_NAME:
                logger.info(
                    "[ZhihuCrawler.get_note_detail] Skip zvideo URL; video is not a detail target"
                )
                return None
            if bare_id:
                # 问题 ID 等最终地址，不从 /answer/{id} 的路径段猜测。
                note_type = constant.ANSWER_NAME
                content_id = bare_id
                question_id = ""
            elif note_type == constant.ANSWER_NAME:
                content_id = full_note_url.split("/")[-1]
                question_id = full_note_url.split("/")[-3]
            elif note_type == constant.ARTICLE_NAME:
                content_id = full_note_url.split("/")[-1]
                question_id = ""
            else:
                return None
            logger.info(
                "[ZhihuCrawler.get_note_detail] Open detail page "
                f"type={note_type} content_id={content_id}"
            )
            placeholder = ZhihuContent(
                content_id=content_id,
                question_id=question_id,
                content_type=note_type,
                content_url=full_note_url,
            )
            try:
                result = await self._detail_pages().open_direct(placeholder, full_note_url)
            except ZhihuDetailFetchError as exc:
                if exc.code in constant.ZHIHU_UNAVAILABLE_CODES:
                    self._remember_repair_outcome(content_id, exc)
                    return None
                if exc.code in constant.AUTHOR_FIELD_UNSATISFIED_CODES:
                    # 记细码与不可重试，但不算不可得，调用方仍拿到未观察的占位。
                    self._remember_repair_outcome(content_id, exc)
                if exc.runtime_blocking:
                    raise PlatformRuntimeError(str(exc), code=exc.code) from exc
                status = (
                    "parse_failed"
                    if exc.code in {"detail_entity_missing", "detail_content_missing"}
                    else "request_failed"
                )
                logger.warning(
                    "[ZhihuCrawler.get_note_detail] Detail page unavailable "
                    f"type={note_type} content_id={content_id} code={exc.code}"
                )
                return ZhihuContent(
                    content_id=content_id,
                    question_id=question_id,
                    content_type=note_type,
                    content_url=full_note_url,
                    content_detail_status=status,
                )
            if (
                str(result.content_id or "") != str(content_id)
                or result.content_type != note_type
                or not str(result.content_text or "").strip()
            ):
                return ZhihuContent(
                    content_id=content_id,
                    question_id=question_id,
                    content_type=note_type,
                    content_url=full_note_url,
                    content_detail_status="parse_failed",
                )
            result.content_detail_status = "detail_observed"
            result.content_detail_source = (
                "answer_detail" if note_type == constant.ANSWER_NAME else "article_detail"
            )
            return result

    async def get_specified_notes(self):
        """
        Get the information and comments of the specified post
        Returns:

        """
        get_note_detail_task_list = []
        semaphore = asyncio.Semaphore(self.settings.MAX_CONCURRENCY_NUM)
        for full_note_url in self.settings.ZHIHU_SPECIFIED_ID_LIST:
            # remove query params
            full_note_url = full_note_url.split("?")[0]
            crawler_task = self.get_note_detail(
                full_note_url=full_note_url,
                semaphore=semaphore,
            )
            get_note_detail_task_list.append(crawler_task)

        need_get_comment_notes: List[ZhihuContent] = []
        note_details = await asyncio.gather(*get_note_detail_task_list)
        for index, note_detail in enumerate(note_details):
            if not note_detail:
                logger.info(
                    f"[ZhihuCrawler.get_specified_notes] Note {self.settings.ZHIHU_SPECIFIED_ID_LIST[index]} not found"
                )
                continue

            note_detail = cast(ZhihuContent, note_detail)  # only for type check
            content_id = str(note_detail.content_id or "")
            image_assets = zhihu_store.zhihu_content_image_assets(note_detail)
            # #191：已观察的回答/文章可以没有正文图。有图时下面仍下载，失败则跳过该候选。
            detail_ready = bool(
                note_detail.content_detail_status == "detail_observed"
                and note_detail.content_detail_source
                in {"answer_detail", "article_detail"}
                and str(note_detail.content_text or "").strip()
            )
            if not detail_ready:
                logger.warning(
                    "[ZhihuCrawler.get_specified_notes] Skip incomplete detail candidate: "
                    f"content_id={content_id or '<missing>'}, "
                    f"detail_status={note_detail.content_detail_status or '<missing>'}, "
                    f"image_count={len(image_assets)}"
                )
                continue
            try:
                await self.get_content_images(note_detail)
            except ZhihuImageDownloadError as exc:
                if is_runtime_blocking_image_error(exc.code):
                    raise
                logger.warning(
                    "[ZhihuCrawler.get_specified_notes] Skip detail candidate after image "
                    f"failure: content_id={content_id}, code={exc.code}, "
                    f"source_index={exc.source_index}, attempts={exc.attempts}"
                )
                continue
            await self._store_content(note_detail)
            need_get_comment_notes.append(note_detail)


    async def get_content_images(self, content: ZhihuContent) -> None:
        """Download only observed answer/article body images."""

        if not self.settings.ENABLE_GET_MEIDAS:
            return
        content_id = str(content.content_id or "")
        image_assets = zhihu_store.zhihu_content_image_assets(content)
        if not image_assets:
            return
        capture = self._page_capture
        recorded: list[tuple[int, str]] = []
        initial_images = list((content.content_visit_refs or {}).get("images") or [])

        async def fetch(asset: Dict) -> tuple[bytes | None, int]:
            source_index = int(asset["source_index"])
            image_url = str(asset["url"])
            return await self.ports.fetch_image_bytes_with_retry(
                lambda image_url=image_url: self.zhihu_client.get_content_image(
                    image_url, referer=content.content_url
                ),
                logger=logger,
                label=(
                    f"platform=zhihu content_id={content_id} "
                    f"source_index={source_index}"
                ),
            )

        def on_success(asset: Dict, payload: bytes, attempts: int) -> None:
            del attempts
            if capture is None:
                return
            digest = sha256(payload).hexdigest()
            visit_id = capture.channel.record_direct_visit(
                source="cdn_direct",
                stage="note_image",
                rule=ZHIHU_CONTENT_IMAGE_RULE,
                subject_id=content_id,
                trigger=None,
                status=200,
                asset_key=str(asset["source_asset_key"]),
                sha256=digest,
            )
            recorded.append((int(asset["source_index"]), visit_id))
            refs = dict(content.content_visit_refs)
            refs["images"] = [
                *initial_images,
                *[item_id for _index, item_id in sorted(recorded)],
            ]
            content.content_visit_refs = refs

        try:
            downloaded = await download_images_bounded(
                image_assets, fetch=fetch, on_success=on_success,
            )
        except ImageDownloadBatchError as exc:
            failed_asset = next(
                asset for asset in image_assets if int(asset["source_index"]) == exc.source_index
            )
            await self.record_zhihu_content_image_failure(
                content_id,
                {
                    **failed_asset,
                    "attempts": exc.attempts,
                    "http_status": exc.http_status,
                    "error_code": exc.code,
                },
            )
            raise ZhihuImageDownloadError(
                content_id, exc.source_index, exc.code, exc.attempts
            ) from exc
        fetched_assets = [
            {**asset, "content": payload, "attempts": attempts, "http_status": 200}
            for asset, payload, attempts in downloaded
        ]
        try:
            await self.update_zhihu_content_images(content_id, fetched_assets)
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
            await self.record_zhihu_content_image_failure(
                content_id,
                {
                    **failed_asset,
                    "attempts": int(failed_asset.get("attempts") or 1),
                    "http_status": 200,
                    "error_code": exc.code,
                },
            )
            raise ZhihuImageDownloadError(
                content_id,
                source_index,
                exc.code,
                int(failed_asset.get("attempts") or 1),
            ) from exc

    def _search_page_url(self, keyword: str) -> str:
        return f"{self.index_url}/search?q={quote(keyword.strip())}&type=content"

    async def _pause_before_details(self, seconds: float) -> None:
        """搜索访问之后、点开本页卡片之前的停顿，阶段名与门禁的 search_results 一致。"""

        capture = self._page_capture
        pause_started = getattr(getattr(capture, "channel", None), "pause_started", None)
        if capture is None or not callable(pause_started):
            await asyncio.sleep(seconds)
            return
        start_seq = pause_started()
        await asyncio.sleep(seconds)
        capture.channel.pause_finished("search_results", start_seq, float(seconds), "completed")

    async def create_zhihu_client(self) -> ZhiHuClient:
        """正文图客户端只保留浏览器自报的 UA。不读取、不保存 Cookie。"""

        logger.info(
            "[ZhihuCrawler.create_zhihu_client] Begin create zhihu image client ..."
        )
        capture = self._page_capture
        if capture is None:
            raise RuntimeError("zhihu_capture_channel_missing")
        user_agent, _visit = await capture.channel.read_state(
            self.context_page,
            "zhihu.user_agent",
            stage="browser_ua",
            subject_id=None,
            trigger=None,
        )
        return self.ports.client_factory(headers={"user-agent": str(user_agent or "")})

    async def launch_browser(
        self,
        chromium: BrowserType,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """Launch browser and create browser context"""
        logger.info(
            "[ZhihuCrawler.launch_browser] Begin create browser context ..."
        )
        if self.settings.SAVE_LOGIN_STATE:
            # #142：知乎标准模式与 CDP 失败回退也使用共享持久启动配置，不再模拟 viewport。
            return await self.ports.launch_profile_context(
                chromium, platform_profile_dir("zhihu"), headless=headless,
            )
        else:
            browser = await chromium.launch(headless=headless, proxy=playwright_proxy)  # type: ignore
            browser_context = await browser.new_context(
                viewport=PROFILE_VIEWPORT, user_agent=user_agent
            )
            return browser_context

    async def launch_browser_with_cdp(
        self,
        playwright: Playwright,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """
        Launch browser using CDP mode
        """
        try:
            self.cdp_manager = self.ports.browser_manager_factory()
            browser_context = await self.cdp_manager.launch_and_connect(
                playwright=playwright,
                playwright_proxy=playwright_proxy,
                user_agent=user_agent,
                headless=headless,
            )

            # Display browser information
            browser_info = await self.cdp_manager.get_browser_info()
            logger.info(f"[ZhihuCrawler] CDP browser info: {browser_info}")

            return browser_context

        except Exception as e:
            logger.error(f"[ZhihuCrawler] CDP mode launch failed, falling back to standard mode: {e}")
            # Fall back to standard mode
            chromium = playwright.chromium
            return await self.launch_browser(
                chromium, playwright_proxy, user_agent, headless
            )

    async def close(self):
        """Close browser context"""
        # Special handling if using CDP mode
        if self.cdp_manager:
            await self.cdp_manager.cleanup()
            self.cdp_manager = None
        else:
            await self.browser_context.close()
        logger.info("[ZhihuCrawler.close] Browser context closed ...")

    async def update_zhihu_content_images(self, content_id: str, image_content_items: List[dict]):
        """使用本实例的图片暂存端口。"""
        return await update_zhihu_content_images(
            content_id, image_content_items, image_stager_factory=self.ports.image_stager_factory,
        )


    async def record_zhihu_content_image_failure(self, content_id: str, image_content_item: dict):
        """使用本实例的失败证据端口。"""
        return await record_zhihu_content_image_failure(
            content_id, image_content_item, image_stager_factory=self.ports.image_stager_factory,
        )

    async def _store_content(self, content_item: ZhihuContent) -> None:
        """使用本实例的关键词、时钟和内容出口。"""
        await store_zhihu_content(
            content_item, source_keyword=lambda: self.source_keyword,
            current_timestamp=self.ports.current_timestamp,
            content_sink_factory=self.ports.content_sink_factory,
        )


async def update_zhihu_content_images(content_id: str, image_content_items: List[dict], *, image_stager_factory):
    """在原写出时点构造暂存器，原子保存整帖正文图片。"""
    return await image_stager_factory().store_post_images(content_id, image_content_items)


async def record_zhihu_content_image_failure(content_id: str, image_content_item: dict, *, image_stager_factory):
    """在原写出时点构造暂存器，保存失败图片证据。"""
    return await image_stager_factory().record_failure(content_id, image_content_item)


async def store_zhihu_content(content_item: ZhihuContent, *, source_keyword, current_timestamp, content_sink_factory):
    """原 store 的 IO 尾部；纯投影后读取时钟，再按原时点创建内容出口。"""
    local_db_item = zhihu_store.update_zhihu_content(
        content_item, source_keyword=source_keyword(),
    )
    local_db_item.update({"last_modify_ts": current_timestamp()})
    # #82：整条记录含作者资料与正文，日志只记标识和计数。
    logger.info(
        "[store.zhihu.update_zhihu_content] zhihu content "
        f"id:{local_db_item.get('content_id')}, type:{local_db_item.get('content_type')}, "
        f"images:{local_db_item.get('image_count')}"
    )
    await content_sink_factory().store_content(local_db_item)

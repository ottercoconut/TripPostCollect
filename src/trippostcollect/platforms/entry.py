# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/main.py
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

# TripPostCollect：改为根解释器入口，仅延迟装配所选站点。
"""根解释器运行的选站 worker 入口。"""

import io
import os
import sys

from trippostcollect.application.worker_inputs import WorkerInputs, apply_to_config, parse_cmd, worker_config
from trippostcollect.runtime import worker


_config = None
_weibo_post_repair = False
_xhs_repair = False


def configure(argv) -> WorkerInputs:
    # 保留上游 UTF-8 包装，避免非 UTF-8 终端输出中文失败。
    if sys.stdout and hasattr(sys.stdout, 'buffer'):
        if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    if sys.stderr and hasattr(sys.stderr, 'buffer'):
        if sys.stderr.encoding and sys.stderr.encoding.lower() != 'utf-8':
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
    global _config
    inputs = parse_cmd(argv)
    # T12：根侧配置对象取代 fork config 包，不再把 fork 与 scripts 插入 sys.path。
    config = worker_config()
    apply_to_config(inputs, config)
    _config = config
    return inputs


def _save_data_root(save_data_path: str):
    """正式父进程总是显式传入 --save_data_path；缺省时失败，不再回落到 fork 数据目录。"""
    from pathlib import Path

    if not save_data_path:
        raise RuntimeError("worker_save_data_path_required")
    return Path(save_data_path)


def current_config():
    """configure 写回后的配置对象；未经 configure 时按默认值构造一次。"""
    global _config
    if _config is None:
        _config = worker_config()
    return _config


def install_hooks() -> None:
    global _weibo_post_repair, _xhs_repair

    from trippostcollect.application.worker_inputs import (
        weibo_input_readers,
        xhs_repair_reader,
    )

    from trippostcollect.application.events import configure_batch_checkpoint
    from trippostcollect.xhs.batch_checkpoint import ENABLED_ENV, publish_batch

    configure_batch_checkpoint(publish_batch if os.environ.get(ENABLED_ENV) == "1" else None)
    # 原旧桥 hook 在这里读取小红书修复开关；根 crawler 以显式分支选用修复编排。
    _xhs_repair = xhs_repair_reader()()
    # 原 hook 在这里读取修复开关；新客户端只接收该布尔值，不修改 fork 类。
    _weibo_post_repair = weibo_input_readers().post_repair()


def weibo_dependencies(config, *, post_repair=False):
    """微博专属装配；配置快照、正式写出与环境读取均经端口提供。"""
    import logging
    from dataclasses import fields
    from pathlib import Path

    from trippostcollect.application.candidates import AdaptiveAccumulator
    from trippostcollect.application.contracts import WeiboClientPorts, WeiboLoginPorts, WeiboPorts
    from trippostcollect.application.events import append_worker_execution_event
    from trippostcollect.application.repair import load_stored_image_index, open_stored_image
    from trippostcollect.application.worker_inputs import weibo_input_readers
    from trippostcollect.artifacts.image_staging import PostImageStager
    from trippostcollect.artifacts.jsonl import AsyncFileWriter, JsonlContentStore
    from trippostcollect.db.discovery_read import existing_platform_identities
    from trippostcollect.platforms.weibo.models import WeiboConfig
    from trippostcollect.platforms.weibo.parser import weibo_source_asset_key
    from trippostcollect.runtime import cookies, helpers, http, image_retry, login_helpers
    from trippostcollect.runtime.browser import CDPBrowserManager, CDPBrowserSettings
    from trippostcollect.application.worker_inputs import _enabled
    from trippostcollect.artifacts.evidence import write_evidence
    from trippostcollect.runtime import behavior
    from trippostcollect.runtime.behavior import project_browser_args
    from trippostcollect.runtime.browser_runtime import launch_profile_context

    values = {field.name: getattr(config, field.name) for field in fields(WeiboConfig)}
    values["WEIBO_SPECIFIED_ID_LIST"] = tuple(values["WEIBO_SPECIFIED_ID_LIST"])
    options = WeiboConfig(**values)
    browser_settings = CDPBrowserSettings(**{
        field.name: getattr(config, field.name) for field in fields(CDPBrowserSettings)
    })
    readers = weibo_input_readers()
    logger = logging.getLogger("TripPostCollect")

    async def run_required_human_behavior(page, platform_key):
        # 原 fork 行为桥：调用时读 env；scripts 不再插入 sys.path，xhs 就绪等待与证据写出改由包内同一实现提供。
        if not _enabled():
            return {"status": "disabled", "platform": platform_key}
        scripts_dir = Path(os.environ.get("TRIPPOSTCOLLECT_PROJECT_SCRIPTS", "")).expanduser()
        evidence_path = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_EVIDENCE", "").strip()
        profile_name = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_PROFILE", "social_high_risk").strip()
        if not scripts_dir.is_dir() or not evidence_path:
            raise RuntimeError("required TripPostCollect human behavior configuration is incomplete")
        from trippostcollect.platforms.xhs.behavior import wait_for_xhs_search_ready

        return await behavior.run_required_human_behavior(
            page,
            platform_key=platform_key,
            xhs_search_ready=wait_for_xhs_search_ready,
            write_evidence=write_evidence,
            evidence_path=evidence_path,
            profile_name=profile_name,
        )

    def accumulator():
        return AdaptiveAccumulator(
            platform="weibo", stagnation_basis="candidate_identity",
            existing_identities=existing_platform_identities("weibo", **readers.identity_scope()),
            event_sink=append_worker_execution_event,
        )

    def write_repair_outcomes(outcomes: list[dict]) -> None:
        raw_path = os.environ.get("TRIPPOSTCOLLECT_WEIBO_REPAIR_OUTCOMES_PATH", "").strip()
        if not raw_path:
            return
        from trippostcollect.artifacts.evidence import write_weibo_repair_outcomes

        write_weibo_repair_outcomes(raw_path, outcomes)

    return options, WeiboPorts(
        client=WeiboClientPorts(
            make_async_client=lambda **kwargs: http.make_async_client(
                disable_ssl_verify=getattr(config, "DISABLE_SSL_VERIFY", False), **kwargs,
            ),
            convert_browser_context_cookies=cookies.convert_browser_context_cookies,
            image_error=image_retry.ImageDownloadFetchError,
            classified_http_image_error=image_retry.classified_http_image_error,
            image_max_bytes=image_retry.IMAGE_DOWNLOAD_MAX_BYTES,
            detail_timeout=readers.detail_timeout,
        ),
        login=WeiboLoginPorts(
            convert_cookies=cookies.convert_cookies,
            convert_str_cookie_to_dict=cookies.convert_str_cookie_to_dict,
            find_login_qrcode=login_helpers.find_login_qrcode,
            show_qrcode=login_helpers.show_qrcode,
        ),
        accumulator=accumulator,
        refresh_max_pages=readers.refresh_max_pages,
        source_exhausted=readers.source_exhausted,
        post_repair=post_repair,
        store_factory=lambda: JsonlContentStore(AsyncFileWriter(
            platform="weibo", crawler_type=options.CRAWLER_TYPE,
            save_data_path=lambda: options.SAVE_DATA_PATH,
        )),
        image_stager=lambda: PostImageStager(
            save_data_root=_save_data_root(options.SAVE_DATA_PATH),
            platform="weibo", source_key="image_list",
            source_asset_key=lambda item: weibo_source_asset_key(item.get("pid"), item["url"]),
            log_saved=lambda count, note_id: logger.info(
                f"[WeiboImageStoreImplement.store_post_images] saved {count} body images for note {note_id}"
            ),
        ),
        current_timestamp=helpers.get_current_timestamp,
        fetch_image_bytes_with_retry=image_retry.fetch_image_bytes_with_retry,
        image_error=image_retry.ImageDownloadFetchError,
        is_runtime_blocking_image_error=image_retry.is_runtime_blocking_image_error,
        browser_manager=lambda: CDPBrowserManager(browser_settings, project_browser_args=project_browser_args),
        project_browser_args=project_browser_args,
        run_required_human_behavior=run_required_human_behavior,
        launch_profile_context=launch_profile_context,
        stored_images=lambda: (
            load_stored_image_index(readers.stored_images_path())
            if options.CRAWLER_TYPE == "detail" and readers.stored_images_path()
            else {}
        ),
        open_stored_image=open_stored_image,
        write_repair_outcomes=write_repair_outcomes,
    )


def load_crawler(code: str) -> type:
    if code == "wb":
        from trippostcollect.platforms.weibo.core import bind_weibo_crawler
        return bind_weibo_crawler(
            current_config(),
            lambda config: weibo_dependencies(config, post_repair=_weibo_post_repair),
        )
    if code == "dy":
        worker.init_loging_config()
        from trippostcollect.platforms.douyin.core import DouYinCrawler
        return DouYinCrawler.bind(lambda: douyin_dependencies(current_config()))
    if code == "zhihu":
        worker.init_loging_config()
        from trippostcollect.platforms.zhihu.core import ZhihuCrawler
        return ZhihuCrawler.with_dependencies(
            lambda: _zhihu_dependencies(current_config()),
        )
    if code == "xhs":
        worker.init_loging_config()
        from trippostcollect.platforms.xhs.core import XiaoHongShuCrawler
        return XiaoHongShuCrawler.bind(lambda: xhs_dependencies(current_config()))
    raise ValueError(f"不支持的 worker 平台：{code}")


def douyin_dependencies(config):
    """仅选中抖音时装配；正式写出不经过 fork store 工厂。"""
    from dataclasses import fields
    from functools import partial
    import logging
    from pathlib import Path
    import time

    from playwright.async_api import async_playwright
    from trippostcollect.application.contracts import (
        DouyinSettings, DouyinClientPorts, DouyinCrawlerPorts,
    )
    from trippostcollect.application.candidates import AdaptiveAccumulator
    from trippostcollect.application.events import append_worker_execution_event as append_execution_event
    from trippostcollect.application.worker_inputs import _enabled
    from trippostcollect.artifacts.evidence import write_evidence
    from trippostcollect.artifacts.image_staging import PostImageStager
    from trippostcollect.artifacts.jsonl import AsyncFileWriter, JsonlContentStore
    from trippostcollect.db.discovery_read import existing_platform_identities
    from trippostcollect.platforms.douyin.parser import douyin_source_asset_key
    from trippostcollect.runtime import behavior
    from trippostcollect.runtime.browser import CDPBrowserManager, CDPBrowserSettings
    from trippostcollect.runtime.browser_runtime import launch_profile_context
    from trippostcollect.runtime.http import make_async_client
    from trippostcollect.runtime.image_retry import (
        IMAGE_DOWNLOAD_MAX_BYTES,
        ImageDownloadFetchError,
        classified_http_image_error,
        fetch_image_bytes_with_retry,
    )

    values = {field.name: getattr(config, field.name) for field in fields(DouyinSettings)}
    settings = DouyinSettings(**values)
    browser_settings = CDPBrowserSettings(**{
        field.name: getattr(config, field.name) for field in fields(CDPBrowserSettings)
    })
    client_factory = partial(make_async_client, disable_ssl_verify=settings.DISABLE_SSL_VERIFY)

    def candidates():
        identities = existing_platform_identities(
            "douyin", db_path=os.environ.get("TRIPPOSTCOLLECT_DB_PATH", ""),
            xhs_target_key=os.environ.get("TRIPPOSTCOLLECT_XHS_DISCOVERY_TARGET_KEY", ""),
            xhs_account_id=os.environ.get("TRIPPOSTCOLLECT_XHS_ACCOUNT_ID", ""),
            xhs_fingerprint=os.environ.get("TRIPPOSTCOLLECT_XHS_DISCOVERY_QUERY_FINGERPRINT", ""),
            job_id=os.environ.get("TRIPPOSTCOLLECT_DISCOVERY_JOB_ID", ""),
            fingerprint=os.environ.get("TRIPPOSTCOLLECT_DISCOVERY_QUERY_FINGERPRINT", ""),
            resume_identities_path=os.environ.get("TRIPPOSTCOLLECT_RESUME_IDENTITIES_PATH", ""),
        )
        accumulator = AdaptiveAccumulator.for_platform("douyin", existing_identities=identities)
        accumulator.event_sink = append_execution_event
        return accumulator

    async def run_behavior(page, platform_key):
        if not _enabled():
            return {"status": "disabled", "platform": platform_key}
        scripts_dir = Path(os.environ.get("TRIPPOSTCOLLECT_PROJECT_SCRIPTS", "")).expanduser()
        evidence_path = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_EVIDENCE", "").strip()
        profile_name = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_PROFILE", "social_high_risk").strip()
        if not scripts_dir.is_dir() or not evidence_path:
            raise RuntimeError("required TripPostCollect human behavior configuration is incomplete")
        return await behavior.run_required_human_behavior(
            page, platform_key=platform_key, evidence_path=evidence_path,
            profile_name=profile_name, xhs_search_ready=None, write_evidence=write_evidence,
        )

    def content_sink(crawler_type):
        return JsonlContentStore(AsyncFileWriter(
            platform="douyin", crawler_type=crawler_type,
            save_data_path=lambda: settings.SAVE_DATA_PATH,
        ), writer_attribute="file_writer")

    def image_stager():
        return PostImageStager(
            save_data_root=_save_data_root(settings.SAVE_DATA_PATH),
            platform="douyin", source_key="note_download_url",
            source_asset_key=lambda item: douyin_source_asset_key(item.get("uri"), item["url"]),
            log_saved=lambda count, aweme_id: logging.getLogger("TripPostCollect").info(
                f"[DouYinImage.store_post_images] saved {count} body images for aweme {aweme_id}"
            ),
        )

    def _write_douyin_fill_observations(observations: list[dict]) -> None:
        from trippostcollect.application.repair import write_douyin_fill_observations

        write_douyin_fill_observations(observations)

    return {
        "settings": settings,
        "ports": DouyinCrawlerPorts(
            client=DouyinClientPorts(
                make_async_client=client_factory,
                image_error=ImageDownloadFetchError,
                classified_http_image_error=classified_http_image_error,
                image_max_bytes=IMAGE_DOWNLOAD_MAX_BYTES,
            ),
            async_playwright=async_playwright,
            cdp_manager=partial(CDPBrowserManager, browser_settings, project_browser_args=behavior.project_browser_args),
            project_browser_args=behavior.project_browser_args,
            run_required_human_behavior=run_behavior,
            candidates=candidates, append_execution_event=append_execution_event,
            current_timestamp=lambda: int(time.time() * 1000),
            content_sink=content_sink, image_stager=image_stager,
            fetch_image_bytes_with_retry=fetch_image_bytes_with_retry,
            launch_profile_context=launch_profile_context,
            write_fill_observations=_write_douyin_fill_observations,
        ),
    }


def _zhihu_dependencies(config):
    """T07：构造时冻结已解析配置；IO 与环境读取仍留在原操作时点。"""
    from dataclasses import fields
    from functools import partial
    import logging
    from pathlib import Path
    import time

    from playwright.async_api import async_playwright
    from trippostcollect.application.contracts import (
        ZhihuSettings, ZhihuPorts, ZhihuClientPorts,
    )
    from trippostcollect.application.candidates import AdaptiveAccumulator
    from trippostcollect.application.events import append_worker_execution_event
    from trippostcollect.application.worker_inputs import zhihu_operation_readers, _enabled
    from trippostcollect.artifacts.jsonl import AsyncFileWriter, JsonlContentStore
    from trippostcollect.artifacts.image_staging import PostImageStager
    from trippostcollect.artifacts.evidence import write_evidence
    from trippostcollect.db.discovery_read import existing_platform_identities
    from trippostcollect.runtime import behavior, cookies
    from trippostcollect.runtime.browser import CDPBrowserManager, CDPBrowserSettings
    from trippostcollect.runtime.browser_runtime import launch_profile_context
    from trippostcollect.runtime.http import make_async_client
    from trippostcollect.runtime.image_retry import fetch_image_bytes_with_retry
    from trippostcollect.platforms.zhihu.client import ZhiHuClient
    from trippostcollect.platforms.zhihu.parser import zhihu_source_asset_key

    values = {field.name: getattr(config, field.name) for field in fields(ZhihuSettings)}
    values["ZHIHU_SPECIFIED_ID_LIST"] = tuple(values["ZHIHU_SPECIFIED_ID_LIST"])
    settings = ZhihuSettings(**values)
    browser_settings = CDPBrowserSettings(**{
        field.name: getattr(config, field.name) for field in fields(CDPBrowserSettings)
    })
    save_data_path = config.SAVE_DATA_PATH
    logger = logging.getLogger("TripPostCollect")

    def write_zhihu_repair_outcomes(outcomes: list[dict]) -> None:
        raw_path = os.environ.get("TRIPPOSTCOLLECT_ZHIHU_REPAIR_OUTCOMES_PATH", "").strip()
        if not raw_path:
            return
        from trippostcollect.artifacts.evidence import write_weibo_repair_outcomes

        write_weibo_repair_outcomes(raw_path, outcomes)

    def accumulator_factory(platform):
        accumulator = AdaptiveAccumulator.for_platform(
            platform,
            existing_identities=existing_platform_identities(
                platform,
                db_path=os.environ.get("TRIPPOSTCOLLECT_DB_PATH", ""),
                job_id=os.environ.get("TRIPPOSTCOLLECT_DISCOVERY_JOB_ID", ""),
                fingerprint=os.environ.get("TRIPPOSTCOLLECT_DISCOVERY_QUERY_FINGERPRINT", ""),
                resume_identities_path=os.environ.get("TRIPPOSTCOLLECT_RESUME_IDENTITIES_PATH", ""),
            ),
        )
        accumulator.event_sink = append_worker_execution_event
        return accumulator

    async def run_behavior(page, platform_key):
        if not _enabled():
            return {"status": "disabled", "platform": platform_key}
        scripts_dir = Path(os.environ.get("TRIPPOSTCOLLECT_PROJECT_SCRIPTS", "")).expanduser()
        evidence_path = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_EVIDENCE", "").strip()
        profile_name = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_PROFILE", "social_high_risk").strip()
        if not scripts_dir.is_dir() or not evidence_path:
            raise RuntimeError("required TripPostCollect human behavior configuration is incomplete")
        return await behavior.run_required_human_behavior(
            page, platform_key, evidence_path=evidence_path, profile_name=profile_name,
            xhs_search_ready=None, write_evidence=write_evidence,
        )

    refresh, exhausted, settle = zhihu_operation_readers()
    return settings, ZhihuPorts(
        async_playwright=async_playwright,
        browser_manager_factory=partial(
            CDPBrowserManager, browser_settings, project_browser_args=behavior.project_browser_args,
        ),
        project_browser_args=behavior.project_browser_args,
        launch_profile_context=launch_profile_context,
        run_required_human_behavior=run_behavior,
        client_factory=partial(ZhiHuClient, ports=ZhihuClientPorts(
            # TLS 开关原本在每次 HTTPX 工厂调用时读取；共享输入暂不提前冻结。
            make_async_client=lambda **kwargs: make_async_client(
                disable_ssl_verify=getattr(config, "DISABLE_SSL_VERIFY", False), **kwargs,
            ),
            convert_browser_context_cookies=cookies.convert_browser_context_cookies,
        )),
        convert_browser_context_cookies=cookies.convert_browser_context_cookies,
        fetch_image_bytes_with_retry=fetch_image_bytes_with_retry,
        accumulator_factory=accumulator_factory,
        refresh_max_pages=refresh, source_exhausted=exhausted, initial_settle_seconds=settle,
        current_timestamp=lambda: int(time.time() * 1000),
        content_sink_factory=lambda: JsonlContentStore(AsyncFileWriter(
            platform="zhihu", crawler_type=settings.CRAWLER_TYPE,
            save_data_path=lambda: save_data_path,
        )),
        image_stager_factory=lambda: PostImageStager(
            save_data_root=_save_data_root(save_data_path),
            platform="zhihu", source_key="image_list",
            source_asset_key=lambda item: zhihu_source_asset_key(item["url"]),
            log_saved=lambda count, content_id: logger.info(
                f"[ZhihuStoreImage.store_post_images] saved {count} "
                f"body images for content {content_id}"
            ),
        ),
        write_repair_outcomes=write_zhihu_repair_outcomes,
    )

def xhs_dependencies(config, *, repair=None):
    """T09：仅选中小红书时装配；配置在构造时冻结，env 与 IO 仍在原操作时点读取。"""
    from dataclasses import fields
    from functools import partial
    import logging
    from pathlib import Path

    from playwright.async_api import async_playwright
    from trippostcollect.application.candidates import AdaptiveAccumulator
    from trippostcollect.application.contracts import (
        XhsBehaviorPorts, XhsPorts, XhsSettings,
    )
    from trippostcollect.application.events import append_worker_execution_event
    from trippostcollect.application.worker_inputs import _enabled, xhs_readers
    from trippostcollect.artifacts.evidence import _write_xhs_repair_report, write_evidence
    from trippostcollect.artifacts.image_staging import PostImageStager
    from trippostcollect.artifacts.jsonl import AsyncFileWriter, JsonlContentStore
    from trippostcollect.db.discovery_read import existing_platform_identities, xhs_retryable_failure_counts
    from trippostcollect.platforms.xhs import behavior as xhs_behavior
    from trippostcollect.platforms.xhs.behavior import wait_for_xhs_search_ready, xhs_list_area
    from trippostcollect.platforms.xhs.parser import xhs_source_asset_key
    from trippostcollect.runtime import behavior, helpers
    from trippostcollect.runtime.browser import CDPBrowserManager, CDPBrowserSettings
    from trippostcollect.xhs.discovery import XHS_RETRYABLE_RETRY_LIMIT

    values = {field.name: getattr(config, field.name) for field in fields(XhsSettings)}
    values["XHS_SPECIFIED_NOTE_URL_LIST"] = tuple(values["XHS_SPECIFIED_NOTE_URL_LIST"])
    settings = XhsSettings(**values)
    browser_settings = CDPBrowserSettings(**{
        field.name: getattr(config, field.name) for field in fields(CDPBrowserSettings)
    })
    save_data_path = config.SAVE_DATA_PATH
    logger = logging.getLogger("TripPostCollect")

    def accumulator_factory():
        # 小红书可重试的候选失败不写入跨轮 seen：下一轮全量扫描到时就地重试；跨轮最多再试
        # XHS_RETRYABLE_RETRY_LIMIT 轮，之后按不可重试写入 seen（#257）。
        db_path = os.environ.get("TRIPPOSTCOLLECT_DB_PATH", "")
        xhs_scope = {
            "target_key": os.environ.get("TRIPPOSTCOLLECT_XHS_DISCOVERY_TARGET_KEY", ""),
            "account_id": os.environ.get("TRIPPOSTCOLLECT_XHS_ACCOUNT_ID", ""),
            "fingerprint": os.environ.get("TRIPPOSTCOLLECT_XHS_DISCOVERY_QUERY_FINGERPRINT", ""),
        }
        accumulator = AdaptiveAccumulator.for_platform(
            "xhs",
            persist_retryable_skips=False,
            prior_retryable_failures=xhs_retryable_failure_counts(db_path=db_path, **xhs_scope),
            retryable_retry_limit=XHS_RETRYABLE_RETRY_LIMIT,
            existing_identities=existing_platform_identities(
                "xhs",
                db_path=db_path,
                xhs_target_key=xhs_scope["target_key"],
                xhs_account_id=xhs_scope["account_id"],
                xhs_fingerprint=xhs_scope["fingerprint"],
                job_id=os.environ.get("TRIPPOSTCOLLECT_DISCOVERY_JOB_ID", ""),
                fingerprint=os.environ.get("TRIPPOSTCOLLECT_DISCOVERY_QUERY_FINGERPRINT", ""),
                resume_identities_path=os.environ.get("TRIPPOSTCOLLECT_RESUME_IDENTITIES_PATH", ""),
            ),
        )
        accumulator.event_sink = append_worker_execution_event
        return accumulator

    async def run_behavior(page, platform_key):
        if not _enabled():
            return {"status": "disabled", "platform": platform_key}
        scripts_dir = Path(os.environ.get("TRIPPOSTCOLLECT_PROJECT_SCRIPTS", "")).expanduser()
        evidence_path = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_EVIDENCE", "").strip()
        profile_name = os.environ.get("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_PROFILE", "social_high_risk").strip()
        if not scripts_dir.is_dir() or not evidence_path:
            raise RuntimeError("required TripPostCollect human behavior configuration is incomplete")
        return await behavior.run_required_human_behavior(
            page, platform_key=platform_key, xhs_search_ready=wait_for_xhs_search_ready,
            xhs_list_area=xhs_list_area,
            write_evidence=write_evidence, evidence_path=evidence_path, profile_name=profile_name,
        )

    behavior_ports = XhsBehaviorPorts(enabled=_enabled, write_evidence=write_evidence)
    return {
        "settings": settings,
        "inputs": xhs_readers(config),
        "ports": XhsPorts(
            async_playwright=async_playwright,
            browser_manager_factory=partial(
                CDPBrowserManager, browser_settings, project_browser_args=behavior.project_browser_args,
            ),
            run_required_human_behavior=run_behavior,
            accumulator_factory=accumulator_factory,
            append_execution_event=append_worker_execution_event,
            behavior=behavior_ports,
            record_platform_security_limit=partial(
                xhs_behavior.record_platform_security_limit, ports=behavior_ports,
            ),
            current_timestamp=helpers.get_current_timestamp,
            content_sink_factory=lambda crawler_type: JsonlContentStore(AsyncFileWriter(
                platform="xhs", crawler_type=crawler_type, save_data_path=lambda: save_data_path,
            )),
            image_stager_factory=lambda: PostImageStager(
                save_data_root=_save_data_root(save_data_path),
                platform="xhs", source_key="image_list",
                source_asset_key=lambda item: xhs_source_asset_key(item["url"]),
                log_saved=lambda count, note_id: logger.info(
                    f"[XiaoHongShuImage.store_post_images] saved {count} "
                    f"body images for note {note_id}"
                ),
            ),
            write_repair_report=_write_xhs_repair_report,
            repair=_xhs_repair if repair is None else repair,
        ),
    }


def main(argv=None) -> int:
    inputs = configure(argv)
    install_hooks()
    state = {"crawler": None}

    async def app_main():
        crawler = load_crawler(inputs.platform)()
        state["crawler"] = crawler
        await crawler.start()

    async def app_cleanup():
        await worker.async_cleanup(state["crawler"], inputs.platform)

    worker.run(
        app_main, app_cleanup,
        cleanup_timeout_seconds=15.0,
        on_first_interrupt=lambda: worker.force_stop(state["crawler"]),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

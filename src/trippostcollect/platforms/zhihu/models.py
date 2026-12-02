# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/model/m_zhihu.py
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

from pydantic import BaseModel, Field

ZHIHU_URL = "https://www.zhihu.com"
ZHIHU_ZHUANLAN_URL = "https://zhuanlan.zhihu.com"

ANSWER_NAME = "answer"
ARTICLE_NAME = "article"
VIDEO_NAME = "zvideo"

# #209：按回答 ID 直开后的落点。都不重试、不改开其他地址。
# 只有平台明确给出的落点（首页、文章页、404、换成别的回答）记为不可得；
# 无法识别的落点按普通失败处理，不推断成已删除。
ADMIT_REDIRECT_HOME = "admit_redirect_home"
ADMIT_REDIRECT_ARTICLE = "admit_redirect_article"
ADMIT_NOT_FOUND = "admit_not_found"
ADMIT_ID_MISMATCH = "admit_id_mismatch"
ADMIT_REDIRECT_UNEXPECTED = "admit_redirect_unexpected"
ADMIT_UNAVAILABLE_CODES = frozenset({
    ADMIT_REDIRECT_HOME,
    ADMIT_REDIRECT_ARTICLE,
    ADMIT_NOT_FOUND,
    ADMIT_ID_MISMATCH,
})
ADMIT_NO_RETRY_CODES = ADMIT_UNAVAILABLE_CODES | {ADMIT_REDIRECT_UNEXPECTED}
# #254：准入以外的打开（搜索点击，修复直开 /question/{q}/answer/{a} 或 zhuanlan/p/{id}）落到知乎 404 页
# （HTTP 404，或 www.zhihu.com/404）或首页。不重试、不重开，修复入口记为不可得。
DETAIL_NOT_FOUND = "detail_not_found"
DETAIL_REDIRECT_HOME = "detail_redirect_home"
ZHIHU_LANDING_UNAVAILABLE_CODES = frozenset({DETAIL_NOT_FOUND, DETAIL_REDIRECT_HOME})
ZHIHU_UNAVAILABLE_CODES = ADMIT_UNAVAILABLE_CODES | ZHIHU_LANDING_UNAVAILABLE_CODES
# #256：详情页状态里作者 token 为空，或已是匿名用户形状。作者字段无法满足，不重开详情。
# 不是内容不可得，不进入 ZHIHU_UNAVAILABLE_CODES / content_unavailable_targets。
AUTHOR_ANONYMOUS = "author_anonymous"
AUTHOR_FIELD_UNSATISFIED_CODES = frozenset({AUTHOR_ANONYMOUS})
DETAIL_NO_RETRY_CODES = (
    ADMIT_NO_RETRY_CODES | ZHIHU_LANDING_UNAVAILABLE_CODES | AUTHOR_FIELD_UNSATISFIED_CODES
)


class ZhihuContent(BaseModel):
    """
    Zhihu content (answer, article, video)
    """
    content_id: str = Field(default="", description="Content ID")
    content_type: str = Field(default="", description="Content type (article | answer | zvideo)")
    content_text: str = Field(default="", description="Content text, empty for video type")
    content_url: str = Field(default="", description="Content landing page URL")
    question_id: str = Field(default="", description="Question ID, has value when type is answer")
    title: str = Field(default="", description="Content title")
    desc: str = Field(default="", description="Content description")
    created_time: int = Field(default=0, description="Create time")
    updated_time: int = Field(default=0, description="Update time")
    voteup_count: int | None = Field(default=None, description="Upvote count")
    comment_count: int | None = Field(default=None, description="Comment count")
    collected_count: int | None = Field(default=None, description="Favorite count from detail favlistsCount")
    image_list: list[str] = Field(default_factory=list, description="Content image URLs")
    image_count: int = Field(default=0, description="Content image count")
    image_list_source: str = Field(default="", description="Authoritative body image source")
    image_assets: list[dict] = Field(default_factory=list, description="Ordered body image assets")
    content_detail_status: str = Field(
        default="search_payload",
        description="Detail enrichment status for search results",
    )
    content_detail_source: str = Field(
        default="",
        description="Authoritative source that proved the persisted body complete",
    )
    source_keyword: str = Field(default="", description="Source keyword")
    author_platform_id: str = Field(default="", description="Creator raw platform user ID")
    creator_url_token: str = Field(default="", description="Creator URL token")
    user_nickname: str = Field(default="", description="User raw nickname")
    author_profile_url: str = Field(default="", description="Creator profile URL")
    # #113：头像只在内存中用于排除正文图候选，不进入 model_dump 与任何项目序列化。
    avatar_url: str = Field(default="", description="Creator avatar URL", exclude=True)
    followers_count: int = Field(default=0, description="Creator follower count")
    followers_observed: bool = Field(default=False, description="Whether the platform response explicitly included follower count")
    author_followers_source: str = Field(default="", description="Follower count source")
    following_count: int | None = Field(default=None, description="Creator following count")
    author_desc: str = Field(default="", description="Creator headline or description")
    verified_text: str = Field(default="", description="Creator verification text")
    content_visit_refs: dict = Field(
        default_factory=dict,
        description="Search, detail, author and image visit references for the visit gate",
    )
    author_posts_count: int | None = Field(
        default=None,
        description="answerCount + articlesCount from the author page; None when either count is missing",
    )
    author_page_counts: dict = Field(
        default_factory=dict,
        description="Raw author-page counts stored in author_json; missing keys are omitted",
    )
    author_verified: int | None = Field(
        default=None,
        description="1 for an org account or a passed official identity, 0 when read and absent, None when unknown",
    )
    author_page_badges: dict = Field(
        default_factory=dict,
        description="Author-page badges for raw_sample_json; icon, url, avatar and image keys removed",
    )


class ZhihuCreator(BaseModel):
    """
    Zhihu creator (in-memory only; personal profile is no longer persisted)
    """
    author_platform_id: str = Field(default="", description="Creator raw platform user ID")
    url_token: str = Field(default="", description="Creator URL token")
    user_nickname: str = Field(default="", description="User raw nickname")
    profile_url: str = Field(default="", description="Creator profile URL")
    avatar_url: str = Field(default="", description="Creator avatar URL", exclude=True)
    follows: int | None = Field(default=None, description="Follows count")
    fans: int = Field(default=0, description="Fans count")
    followers_observed: bool = Field(default=False, description="Whether the platform response explicitly included follower count")
    author_followers_source: str = Field(default="", description="Follower count source")
    headline: str = Field(default="", description="Creator headline or description")
    verified_text: str = Field(default="", description="Creator verification text")
    anwser_count: int = Field(default=0, description="Answer count")
    video_count: int = Field(default=0, description="Video count")
    question_count: int = Field(default=0, description="Question count")
    article_count: int = Field(default=0, description="Article count")
    column_count: int = Field(default=0, description="Column count")
    get_voteup_count: int = Field(default=0, description="Total upvotes received")


class ZhihuSearchPage(BaseModel):
    """One validated search_v3 page; only `is_end` proves source exhaustion."""

    contents: list[ZhihuContent] = Field(default_factory=list, description="Answer/article candidates")
    video_ids: list[str] = Field(default_factory=list, description="zvideo candidates dropped before projection")
    raw_count: int = Field(default=0, description="Raw `data` item count before filtering")
    is_end: bool = Field(default=False, description="Raw `paging.is_end` value")
    visit_id: str = Field(default="", description="Ledger id of the search_results visit for this page")


class DataFetchError(Exception):
    """A search or detail read that did not produce a usable platform payload."""


class PlatformRuntimeError(DataFetchError):
    """A login or rate-limit response that must stop the current run."""

    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


class NotFoundError(DataFetchError):
    """HTTP 404: deterministic, never retried; each caller decides what absence means."""


class ZhihuImageDownloadError(RuntimeError):
    """A Zhihu body image exhausted its applicable fetch attempts."""

    def __init__(self, content_id: str, source_index: int, code: str, attempts: int = 1):
        super().__init__(
            f"Zhihu image download failed: content_id={content_id}, "
            f"source_index={source_index}, code={code}"
        )
        self.content_id = content_id
        self.source_index = source_index
        self.code = code
        self.attempts = max(1, int(attempts))


class ZhihuDetailFetchError(RuntimeError):
    """A search candidate detail remained unavailable after retries."""

    def __init__(
        self,
        content_id: str,
        code: str,
        attempts: int = 3,
        *,
        runtime_blocking: bool = False,
    ):
        super().__init__(
            f"Zhihu detail fetch failed: content_id={content_id or '<missing>'}, code={code}"
        )
        self.content_id = content_id
        self.code = code
        self.attempts = max(1, int(attempts))
        self.runtime_blocking = runtime_blocking


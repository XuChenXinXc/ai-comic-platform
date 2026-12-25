import logging
import subprocess as subprocess
from threading import RLock
from typing import Any, Literal

from app.db import Database, db
from app.models.tables import (
    asset_image,
    keyframe_version,
    video_version,
)
from app.services.errors import ServiceError
from app.services.file_service import file_service as file_service
from app.services.job_service import JobService
from app.services.media_parts.handlers import _MediaHandlersMixin
from app.services.media_parts.queue import _MediaQueueMixin
from app.services.media_parts.references import _MediaReferencesMixin
from app.services.media_parts.versions import _MediaVersionsMixin
from app.services.provider_service import ProviderService
from app.services.shot_service import ShotService as ShotService

logger = logging.getLogger(__name__)

MediaKind = Literal["asset_image", "keyframe", "video"]


class JobCancelledError(RuntimeError):
    """任务被用户取消，媒体处理器应尽快中止轮询。"""


class MediaDependencyError(ServiceError):
    """媒体任务的前置依赖不存在或未成功完成。"""

    def __init__(self, detail: str) -> None:
        super().__init__(409, detail)


class ProviderPollTimeoutError(RuntimeError):
    """Provider 轮询无法继续但上游并非确认失败（超时，或任务已不存在）。

    两种情况都不应判定为最终失败：超时任务可能仍在生成；任务不存在时结果可能
    早已产出。调用方统一转入可重试的 interrupted 状态。
    """


_MEDIA_TABLES = {
    "asset_image": (asset_image, "asset_id"),
    "keyframe": (keyframe_version, "shot_id"),
    "video": (video_version, "shot_id"),
}

# 关键帧视觉质检：文字 Provider 启用视觉能力后，关键帧生成完成即自动质检；
# 不通过时自动换 seed 重新生成，同一分镜最多尝试 KEYFRAME_QA_MAX_ATTEMPTS 次。
_KEYFRAME_QA_MAX_ATTEMPTS = 3
_KEYFRAME_QA_PASS_SCORE = 70
_KEYFRAME_QA_PROVENANCE_KEY = "keyframe_qa"

_DELETED_MEDIA_ERROR = "__deleted_by_user__"
_ACTIVE_MEDIA_STATUSES = {"queued", "running", "waiting_provider", "downloading"}
# 允许被「提交前抢占」的媒体状态：queued 是首次提交，waiting_provider/downloading
# 是可重入的恢复态（重试继续轮询/下载，不重新提交 Provider）。
# 刻意不含 running：running 表示该版本已被某个执行流持有。
_CLAIMABLE_MEDIA_STATUSES = {"queued", "waiting_provider", "downloading"}
# gpt-image-2 及其已知渠道衍生模型前缀（不包含官方 gpt-image-1/-mini）。
_GPT_IMAGE_2_MODEL_PREFIXES = ("gpt-image-2",)
# 单个父级的媒体版本列表上限：列表用于版本切换，无需返回全部历史版本。
_MEDIA_VERSION_LIST_LIMIT = 200
# 动态依赖唤醒的单次扫描上限（该表当前无写入方的死路径，仅作防御）。
_DYNAMIC_DEPENDENT_QUERY_LIMIT = 500
# 「上游任务不存在」判定标记：适配器把 HTTP 失败统一包装为 ProviderError，
# 文本形如 "Provider 请求失败（HTTP 404）..."，据此降级为可重试状态。
_PROVIDER_TASK_MISSING_MARKERS = ("http 404", "http 410", "not found", "任务不存在")
_TERMINAL_JOB_STATUSES = {"completed", "failed", "cancelled", "interrupted"}
_DYNAMIC_PROTECTED_STATUSES = {
    "blocked",
    "cancelled",
    "failed",
    "interrupted",
    "partial_failed",
    "stale",
}
_MEDIA_VERSION_FILE_LOCK = RLock()


class _MediaSignaturePrefetch:
    """媒体版本列表签名计算的共享数据缓存。

    列表接口的签名需要项目记录、Job 输入快照和 Provider 参数，这些数据在同一
    父级下对所有版本行是共享的。逐行查询会产生 N+1；这里在列表开始时一次性
    预取，签名计算只做纯函数运算。
    """

    def __init__(self, project_record: dict[str, Any] | None) -> None:
        self.project_record = project_record
        self.job_inputs: dict[str, dict[str, Any]] = {}
        self.provider_params: dict[str, dict[str, Any]] = {}
        self.provider_records: dict[str, tuple[str, str]] = {}
        # 关键帧列表：分镜维度的有效签名与版本行无关，预取一次即可。
        self.shot_signature: str | None = None
        # 素材列表：场景族锚点路径与版本行无关，预取一次即可。
        self.family_anchor_resolved = False
        self.family_anchor_path: str | None = None

_GPT_IMAGE_2_SIZES = {
    # apib 按分辨率档位出图：这些像素尺寸只作为比例提示，
    # resolution=2k 时实际输出 2048 宽（3:2 / 16:9 保持）。
    # 实测 ai.rjk66.cn（OpenAI 兼容 relay）：请求 2560x1707 实际返回
    # 1536x1024、请求 2560x1440 实际返回 1672x941，即大尺寸会被静默缩图；
    # 只有 2048x1360 / 2048x1152 会按原尺寸输出真 2K，因此默认 16:9/3:2 用这两个值。
    "character": "2048x1360",
    "scene": "2048x1152",
    "prop": "2048x1360",
    "keyframe": "2048x1152",
}
_GPT_IMAGE_2_ASPECT_SIZES = {
    "16:9": "2048x1152",
    "9:16": "1152x2048",
    "3:2": "2048x1360",
    "2:3": "1360x2048",
    "4:3": "1792x1344",
    "3:4": "1344x1792",
    "1:1": "1536x1536",
}
_ASSET_VISUAL_PROFILE_FIELDS = {
    "character": (
        "appearance",
        "face",
        "hair",
        "eyes",
        "body",
        "costume",
        "immutable_features",
    ),
    "scene": (
        "layout",
        "architecture",
        "space_keywords",
        "regions",
        "furnishings",
        "main_view",
    ),
    "prop": (
        "description",
        "silhouette",
        "front_structure",
        "material",
        "special_features",
    ),
}


class MediaService(
    _MediaReferencesMixin,
    _MediaQueueMixin,
    _MediaVersionsMixin,
    _MediaHandlersMixin,
):
    def __init__(
        self,
        database: Database | None = None,
        jobs: JobService | None = None,
    ) -> None:
        self.database = database or db
        self.jobs = jobs or JobService(self.database)
        self.providers = ProviderService(self.database)

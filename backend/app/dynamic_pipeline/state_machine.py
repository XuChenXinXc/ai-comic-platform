"""动态漫流水线最小状态机：confirm/stale 屏障的唯一服务端真源。

不做完整 materializer：只提供阶段顺序、确认门禁、revision 冲突（409 语义）
与上游变化后的下游 stale 标记，供 media_service 的 4 处散落状态收敛调用。
旧 Job/媒体行为不变，表结构不删改。
"""

from __future__ import annotations

from typing import Any

# 阶段顺序：数字键只用于排序展示，服务端一律用稳定字符串判定依赖。
STAGE_ORDER: tuple[str, ...] = (
    "0-source",
    "1-character-bios",
    "2-rhythm",
    "3-script",
    "4-storyboard",
    "5a-image-prompts",
    "5b-video-prompts",
    "6-delivery",
)

# 终态：确认后不再接受下游物化；保护态：拒绝覆盖新结果。
TERMINAL_STAGE_STATUSES = frozenset({"confirmed", "cancelled", "failed"})
PROTECTED_STAGE_STATUSES = frozenset(
    {"cancelled", "stale", "blocked", "failed", "interrupted", "partial_failed"}
)

# 人工确认点：0-2 完成后必须确认，才允许进入 3-script 及下游物化。
CONFIRM_GATE_STAGES = frozenset({"0-source", "1-character-bios", "2-rhythm"})


def stage_index(stage_key: str) -> int:
    """阶段在流水线中的位置；未知键返回 -1（调用方按非法阶段拒绝）。"""
    try:
        return STAGE_ORDER.index(stage_key)
    except ValueError:
        return -1


def upstream_stages(stage_key: str) -> tuple[str, ...]:
    """给定阶段的全部上游阶段（按顺序）。"""
    index = stage_index(stage_key)
    if index <= 0:
        return ()
    return STAGE_ORDER[:index]


def can_confirm(status: str) -> bool:
    """只有 ready（门禁通过）才允许确认；其它状态一律拒绝。"""
    return str(status or "") == "ready"


def check_confirm(
    *,
    stage_key: str,
    status: str,
    expected_revision: int,
    current_revision: int,
) -> str | None:
    """确认门禁：返回 None 表示通过，否则返回中文拒绝原因（调用方转 409）。

    revision 对不上说明上游/本阶段已被并发修改，必须拒绝覆盖。
    """
    if stage_index(stage_key) < 0:
        return f"未知阶段：{stage_key}"
    if int(expected_revision) != int(current_revision):
        return (
            f"内容已被修改（期望 revision={expected_revision}，"
            f"当前 revision={current_revision}），请刷新后重试"
        )
    if not can_confirm(status):
        return f"阶段 {stage_key} 当前状态为 {status}，仅 ready 状态可确认"
    return None


def check_materialize_allowed(
    *,
    stage_key: str,
    confirmed_stages: Any,
) -> str | None:
    """物化屏障：下游物化前检查确认点阶段是否已确认。

    confirmed_stages 为已确认阶段键集合；0-2 任一未确认时，3 及下游一律拒绝。
    返回 None 表示允许，否则返回中文拒绝原因。
    """
    if stage_index(stage_key) < 0:
        return f"未知阶段：{stage_key}"
    if stage_index(stage_key) < stage_index("3-script"):
        return None
    confirmed = set(confirmed_stages or ())
    missing = [key for key in ("0-source", "1-character-bios", "2-rhythm") if key not in confirmed]
    if missing:
        return f"确认点未通过（缺：{'、'.join(missing)}），不能物化 {stage_key}"
    return None


def stale_downstream(
    changed_stage_key: str,
) -> tuple[str, ...]:
    """上游变化后需要标记 stale 的下游阶段（保留旧 attempt，只改状态）。"""
    index = stage_index(changed_stage_key)
    if index < 0:
        return ()
    return STAGE_ORDER[index + 1 :]


__all__ = [
    "CONFIRM_GATE_STAGES",
    "PROTECTED_STAGE_STATUSES",
    "STAGE_ORDER",
    "TERMINAL_STAGE_STATUSES",
    "can_confirm",
    "check_confirm",
    "check_materialize_allowed",
    "stage_index",
    "stale_downstream",
    "upstream_stages",
]

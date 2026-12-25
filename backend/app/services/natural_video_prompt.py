"""自然语言视频提示词生成器。

把结构化分镜事实（shot_template_context 输出 + 已净化的动作时间轴）渲染成
导演口吻的自然语言视频提示词，替代旧版 12 段【xxx】规则说明书式模板。

设计约束：

1. 只负责「表达层」：不改写剧情事实、不决定素材编号。
2. ``@ImageN`` 引用由调用方在进入本模块之前确定（编号即参考图数组下标），
   本模块只把既有引用自然嵌入句子，不新增、不删除、不重排。
3. 动作时间轴中的精确秒数默认去除，改按「开头 / 随后 / 接近结尾时」等
   粗粒度阶段表达，保留动作顺序。
4. 环境动态与约束从实际字段推导（有无角色、有无道具、室内/室外），
   不再无条件拼接通用规则。
5. 输出为少量自然段，不出现固定【XXX】标题。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.dynamic_pipeline.visual_validator import (
    animation_cadence_lock_for,
    dynamic_negative_rules_for,
    motion_style_lock_for,
    style_medium_of,
)

logger = logging.getLogger(__name__)

_IMAGE_TOKEN_RE = re.compile(r"@Image(\d+)")
_ANCHOR_LINE_RE = re.compile(r"^\s*@Image(\d+)\s*[:：]\s*(.*?)\s*$")
_TIMELINE_MARK_RE = re.compile(
    r"(?:^|[。；;，,]\s*)(\d+(?:\.\d+)?)\s*[-–—~－至]\s*(\d+(?:\.\d+)?)\s*秒\s*[:：]"
)
_LIP_SYNC_MARK_RE = re.compile(r"按第(\d+)句对白执行对应口型")
_CAMERA_INTRO_MARKS = (
    "机位",
    "镜头",
    "景别",
    "平视",
    "俯视",
    "仰视",
    "视角",
    "中景",
    "近景",
    "特写",
    "全景",
    "远景",
    "中近景",
    "中全景",
    "双人中景",
    "跟移",
    "横移",
    "摇镜",
    "推进",
)
_OPENING_PLACEHOLDER_PREFIXES = (
    "承接上一镜结束状态。",
    "承接上一镜结束状态",
    "接上一镜：",
    "接上一镜，",
    "同上一镜结束状态。",
    "同上一镜结束状态",
    "同上一镜。",
    "同上一镜",
)
_POSTURE_LEAD = (
    "站",
    "坐",
    "蹲",
    "躺",
    "跪",
    "靠",
    "背对",
    "面向",
    "侧对",
    "正对",
    "面朝",
    "背朝",
    "位于",
    "处在",
    "处于",
    "半蹲",
)

_DEFAULT_STYLE = "项目既定画风"

# 旧模板的机器化措辞，自然化后不得再出现（用于测试兜底断言）。
_FORBIDDEN_TEMPLATE_WORDS = (
    "严格保持",
    "全程保持",
    "不得变化",
    "不得突变",
    "不得重构",
    "忽略其他描述",
    "连续覆盖",
    "唯一时间轴",
    "本镜只执行",
    "必须完整继承",
    "本镜唯一开始状态",
    "全程闭口",
)

_MECHANICAL_TIMELINE_RE = re.compile(r"\d+(?:\.\d+)?\s*[-–—~－至]\s*\d+(?:\.\d+)?\s*秒")

# 毫米级动作描述（约三十度 / 半厘米 / 半寸 / 几公分 / 半圈）：视频模型不区分
# 这种精度，反而稀释主动作权重；验收时按语义化幅度要求拒绝。
_PRECISE_MEASUREMENT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:度|厘米|毫米|公分|寸)"
    r"|(?:半|几|数)\s*(?:厘米|毫米|公分|寸|圈)"
    r"|(?:约|大约|近|左右)?[一两二三四五六七八九十百零]+\s*度"
)

# 协议段标签（与 app.dynamic_pipeline.visual_validator 的豁免口径一致）：
# 这些行首标签之后是约束文本而非正文，不参与模板化措辞检查。
_PROTOCOL_SECTION_LABELS = ("Negative", "Motion style lock", "Animation cadence lock")


def _cut_protocol_sections(prompt: str) -> str:
    """切掉协议段（负向、运动风格锁），只返回可读正文，用于风格检查。"""
    body = prompt or ""
    for label in _PROTOCOL_SECTION_LABELS:
        match = re.search(rf"^\s*{label}\s*:", body, re.MULTILINE)
        if match:
            body = body[: match.start()]
    return body


def validate_natural_style(prompt: str) -> list[str]:
    """确定性检查提示词是否仍是模板/机械写法，返回问题列表。

    用于优化结果验收：自然语言化后的提示词不应再出现【】段落标题、
    0-2秒 式机械时间轴和规则说明书词汇；出现问题即拒绝采用，
    避免「优化提示词」把提示词改回旧模板。
    协议段（Negative / Motion style lock）是渲染器尾部注入的约束文本，
    与视觉校验器豁免口径一致，不参与模板化检查。
    """
    body = _cut_protocol_sections(prompt)
    issues: list[str] = []
    if "【" in body:
        issues.append("仍包含【】模板段落标题")
    if _MECHANICAL_TIMELINE_RE.search(body or ""):
        issues.append("仍包含机械时间轴（N-M秒 分段）")
    if _PRECISE_MEASUREMENT_RE.search(body or ""):
        issues.append("仍包含精确测量词（度数、厘米、寸等），应改为语义化幅度描述")
    for word in _FORBIDDEN_TEMPLATE_WORDS:
        if word in body:
            issues.append(f"仍包含机器化措辞「{word}」")
            break
    return issues


@dataclass(frozen=True)
class ReferenceToken:
    """进入生成器之前的素材引用：编号由程序决定，生成器只读使用。"""

    token: str
    role: str = "reference"
    label: str = ""
    asset_id: str = ""
    keyframe_id: str = ""
    shot_id: str = ""


@dataclass
class ReferenceValidation:
    """确定性素材绑定校验结果；issues 为空表示通过。"""

    issues: list[str] = field(default_factory=list)
    tokens_in_prompt: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


def _role_from_label(label: str) -> str:
    if "上一镜结束帧" in label:
        return "prev_end_frame"
    if "当前分镜关键帧" in label:
        return "keyframe"
    if "角色身份" in label:
        return "character_identity"
    if "场景" in label:
        return "scene_layout"
    if "物品" in label or "道具" in label:
        return "prop_identity"
    if "上一镜" in label:
        return "previous_keyframe"
    return "reference"


def parse_reference_anchors(anchors: Sequence[str | dict[str, Any]]) -> list[ReferenceToken]:
    """把调用方生成的 @ImageN 锚点文本解析成只读引用描述。

    支持两种输入：程序生成的锚点字符串（如
    ``@Image1：当前分镜关键帧，锁定构图、人物左右关系和起始站位。``），
    或已结构化的 dict（token/role/label/asset_id 等字段）。
    无法解析的行不会静默丢弃，而是记 warning 便于排查编号错位。
    """
    tokens: list[ReferenceToken] = []
    for anchor in anchors or []:
        if isinstance(anchor, dict):
            token = str(anchor.get("token") or "").strip()
            if not token:
                logger.warning("参考锚点缺少 token，已跳过：%s", anchor)
                continue
            tokens.append(
                ReferenceToken(
                    token=token,
                    role=str(anchor.get("role") or "reference"),
                    label=str(anchor.get("label") or ""),
                    asset_id=str(anchor.get("asset_id") or ""),
                    keyframe_id=str(anchor.get("keyframe_id") or ""),
                    shot_id=str(anchor.get("shot_id") or ""),
                )
            )
            continue
        match = _ANCHOR_LINE_RE.match(str(anchor))
        if not match:
            logger.warning("参考锚点无法解析为 @ImageN 行，已跳过：%s", anchor)
            continue
        label = match.group(2).strip("。")
        tokens.append(
            ReferenceToken(
                token=f"@Image{match.group(1)}",
                role=_role_from_label(label),
                label=label,
            )
        )
    return tokens


def token_number(token: str | ReferenceToken | None) -> int:
    """从 @ImageN 提取数字编号，用于数值大小比较（避免 '@Image10' < '@Image2' 字典序误判）。"""
    if token is None:
        return 0
    token_str = token.token if isinstance(token, ReferenceToken) else str(token)
    digits = "".join(ch for ch in token_str if ch.isdigit())
    return int(digits) if digits else 0


def _asset_name_from_label(token: ReferenceToken) -> str:
    """素材锚点的 label 形如「徐尘心，锁定角色身份与服装」，取逗号前的素材名。"""
    if token.role in {"keyframe", "prev_end_frame", "reference", "previous_keyframe"}:
        return ""
    name = token.label.split("，")[0].split(",")[0].strip()
    return name


_ASSET_NAME_NOISE_RE = re.compile(r"[\s·・．.\-—_（）()【】\[\]]+")


def _normalize_asset_name(value: str) -> str:
    """素材名规范化：去掉空白与装饰符号，仅用于「唯一候选」比较。"""
    return _ASSET_NAME_NOISE_RE.sub("", str(value or "")).casefold()


def _match_tokens_by_names(
    tokens: Sequence[ReferenceToken],
    role: str,
    names: Sequence[str],
    *,
    diagnostics: list[str] | None = None,
) -> dict[str, ReferenceToken]:
    """按素材名把参考锚点绑定到角色/道具。

    匹配顺序：精确同名优先 → 规范化后唯一命中的双向包含。双向包含可能把一个
    名字误配到更长的另一个名字（如「徐尘」误配「徐尘心」），因此只在候选唯一
    时采用；无法唯一确定时不绑定，并记诊断由调用方展示。
    """
    matched: dict[str, ReferenceToken] = {}
    pool = [token for token in tokens if token.role == role]
    if not pool:
        # 本镜没有任何该类参考锚点属于正常情况（纯文字降级），不产生诊断噪音。
        return matched
    used: set[str] = set()
    for name in names:
        if not name:
            continue
        available = [token for token in pool if token.token not in used]
        exact = [token for token in available if _asset_name_from_label(token) == name]
        if len(exact) == 1:
            matched[name] = exact[0]
            used.add(exact[0].token)
            continue
        if len(exact) > 1:
            _note_reference_match(
                f"素材「{name}」匹配到多个同名参考锚点"
                f"（{'、'.join(t.token for t in exact)}），已跳过绑定",
                diagnostics,
            )
            continue
        folded = _normalize_asset_name(name)
        if not folded:
            continue
        candidates = [
            token
            for token in available
            if (
                (label_name := _normalize_asset_name(_asset_name_from_label(token)))
                and (folded in label_name or label_name in folded)
            )
        ]
        if len(candidates) == 1:
            matched[name] = candidates[0]
            used.add(candidates[0].token)
            continue
        if len(candidates) > 1:
            _note_reference_match(
                f"素材「{name}」匹配到多个相近参考锚点"
                f"（{'、'.join(t.token for t in candidates)}），已跳过绑定",
                diagnostics,
            )
            continue
        _note_reference_match(f"素材「{name}」没有匹配到 {role} 参考锚点", diagnostics)
    return matched


def _note_reference_match(message: str, diagnostics: list[str] | None) -> None:
    """记录参考图绑定降级：同时写日志与可选出参，避免静默丢绑定。"""
    logger.warning(message)
    if diagnostics is not None:
        diagnostics.append(message)


def _split_person_parts(value: Any) -> list[tuple[str, str]]:
    """把「X：细节；Y：细节」拆成 (人物, 细节) 列表。"""
    parts: list[tuple[str, str]] = []
    raw = str(value or "").strip()
    if not raw:
        return parts
    for clause in re.split(r"[；;]", raw):
        clause = clause.strip().rstrip("。")
        if not clause:
            continue
        if "：" in clause:
            person, details = clause.split("：", 1)
        elif ":" in clause:
            person, details = clause.split(":", 1)
        else:
            continue
        person = person.strip()
        details = details.strip(" ，,；;")
        subparts = [p.strip() for p in re.split(r"[，,]", details) if p.strip()]
        subparts = [
            p
            for p in subparts
            if p not in {
                "无",
                "未提供",
                "none",
                "None",
                "以素材为准",
                "暂无",
                "无明确方向",
                "以当前场景为准",
            }
        ]
        details = "，".join(subparts)
        if details:
            parts.append((person, details))
    return parts


def _position_sentence(parts: list[tuple[str, str]]) -> str:
    rendered: list[str] = []
    for person, details in parts:
        if details.startswith(_POSTURE_LEAD):
            rendered.append(f"{person}{details}")
        else:
            rendered.append(f"{person}在{details}")
    return "；".join(rendered)


def _expression_sentence(parts: list[tuple[str, str]]) -> str:
    rendered: list[str] = []
    for person, details in parts:
        if details.startswith(("神情", "表情", "面带", "脸上")):
            rendered.append(f"{person}{details}")
        else:
            rendered.append(f"{person}的神情为{details}")
    return "；".join(rendered)


def _clean_opening(opening: str) -> str:
    """去掉起始状态里的承接占位前缀，避免「开始时，接上一镜：」这类冗余。"""
    text = opening.strip()
    for prefix in _OPENING_PLACEHOLDER_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix) :].strip(" ，,。；;")
            break
    if text in {"承接上一镜结束状态", "同上一镜"}:
        return ""
    return text


def _strip_trailing_punct(value: str) -> str:
    return value.strip().rstrip("。，；、 ")


def _ensure_sentence_end(value: str) -> str:
    stripped = _strip_trailing_punct(value)
    if stripped.endswith(("！", "？")):
        return stripped
    return f"{stripped}。"


def _strip_camera_intro(segment: str) -> str:
    """去掉动作段开头重复的机位描述句（机位由摄影机段落统一承担）。"""
    parts = re.split(r"(?<=。)", segment)
    while parts and any(mark in parts[0] for mark in _CAMERA_INTRO_MARKS):
        parts.pop(0)
    return "".join(parts) if parts else segment


def naturalize_timeline_flow(action_flow: str, duration_sec: float) -> str:
    """把可能带 0-2秒 前缀的动作流改写成自然连续表达，保留动作顺序。

    时间标记可能出现在句首，也可能出现在描述句之后（提取模型常先写一句
    机位/场景铺垫再写时间轴），因此按整段文本扫描时间标记切分。
    口径与原模板一致：末段结束时间不足总时长时补一段自然收尾。
    """
    text = str(action_flow or "").strip()
    if not text:
        return ""
    text = _LIP_SYNC_MARK_RE.sub(r"口型与第\1句对白同步", text)

    matches = list(_TIMELINE_MARK_RE.finditer(text))
    if not matches:
        return f"{_strip_camera_intro(text).rstrip('。')}。"

    segments: list[str] = []
    first = matches[0]
    intro = text[: first.start()].strip().strip("。；;，, ")
    if intro:
        segments.append(_strip_camera_intro(intro))
    last_end = 0.0
    for index, match in enumerate(matches):
        last_end = float(match.group(2))
        body_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end() : body_end].strip().strip("。；;，, ")
        if body:
            segments.append(body)

    if not segments:
        return text

    if last_end and last_end < float(duration_sec) - 0.1:
        segments.append("保持当前状态自然收尾")

    count = len(segments)
    if count == 1:
        return f"{segments[0]}。"
    if count == 2:
        return f"先{segments[0]}，随后{segments[1]}。"
    if count == 3:
        return f"开头{segments[0]}，随后{segments[1]}，接近结尾时{segments[2]}。"
    middle = "；".join(segments[1:-1])
    return f"开头{segments[0]}，随后{middle}，接近结尾时{segments[-1]}。"


def _normalize_timeline_flow(action_flow: str, duration_sec: float) -> str:
    return naturalize_timeline_flow(action_flow, duration_sec)


# 与起始状态高度重合的构图子句才会被判定为重复删除；比例/层级/焦点等构图
# 维度即使文字重合也必须保留，避免把有效构图信息一起删掉。
_COMPOSITION_DUPLICATE_RATIO = 0.6
_COMPOSITION_KEEP_MARKERS = ("比例", "层级", "焦点", "留白", "重心", "构图")


def _is_kept_composition_clause(subpart: str) -> bool:
    """构图维度白名单：命中比例/层级/焦点等关键词的子句不参与去重。"""
    return any(marker in subpart for marker in _COMPOSITION_KEEP_MARKERS)


def _dedupe_composition_clauses(comp: str, ref: str) -> str:
    """过滤构图中与起始状态（opening_frame）高度重合的重复描述，保留构图比例与空间层级。"""
    if not comp or not ref:
        return comp
    clauses = [c.strip() for c in re.split(r"[；;。]", comp) if c.strip()]
    kept: list[str] = []
    for c in clauses:
        subparts = [sp.strip() for sp in re.split(r"[，,]", c) if sp.strip()]
        kept_subparts: list[str] = []
        for sp in subparts:
            if _is_kept_composition_clause(sp):
                kept_subparts.append(sp)
                continue
            if len(sp) >= 4 and sp in ref:
                continue
            common_chars = sum(1 for ch in sp if ch in ref)
            if len(sp) >= 6 and (common_chars / len(sp)) > _COMPOSITION_DUPLICATE_RATIO:
                continue
            kept_subparts.append(sp)
        if kept_subparts:
            kept.append("，".join(kept_subparts))
    result = "；".join(kept)
    # 子句级去重可能把「（说明，补充）」从中间切断，残留孤立括号会形成
    # 「…后期叠加），…」这类碎片句；这里只清理不成对的括号，不改写其余文本。
    chars: list[str] = []
    depth = 0
    for ch in result:
        if ch == "（":
            depth += 1
        elif ch == "）":
            if depth == 0:
                continue
            depth -= 1
        chars.append(ch)
    if depth > 0:
        # 仍有未闭合的左括号：从后往前移除多余的那个
        for index in range(len(chars) - 1, -1, -1):
            if chars[index] == "（":
                del chars[index]
                depth -= 1
                if depth == 0:
                    break
    return "".join(chars)


def _camera_sentence(camera_move: Any) -> str:
    raw = str(camera_move or "").strip()
    pov_markers = ("pov", "第一人称", "主观视角", "主观镜头")
    if any(marker in raw.lower() for marker in pov_markers):
        return (
            f"镜头为{raw}；以该主观视角持续观察，"
            "锁定主观镜头机位，无中途机位切换、无无故变焦，头部微幅自然转动。"
        )
    fixed_markers = ("固定", "不动", "静止", "机位不动", "无运镜")
    move_markers = ("推近", "推进", "横移", "摇镜", "跟随", "缓推", "移动", "升降", "环绕")
    follow_markers = ("跟拍", "跟随", "跟移")
    is_fixed = any(marker in raw for marker in fixed_markers) or not raw
    has_move = any(marker in raw for marker in move_markers)
    if is_fixed and has_move:
        move_word = next(marker for marker in move_markers if marker in raw)
        return f"机位基本固定，只在{move_word}方向上做幅度很小的调整。"
    if is_fixed:
        return "机位固定，画面变化由人物动作推动。"
    if any(marker in raw for marker in follow_markers):
        # 「手持」措辞容易被视频模型放大成明显晃动，与负向的「禁止镜头抖动」
        # 互相打架；跟拍统一渲染为平顺的稳定器式跟随，速度随人物自然变化。
        cleaned = raw.replace("手持跟拍", "跟拍").replace("手持", "").strip("，, ")
        return (
            f"镜头{cleaned}；运动平顺连续，随人物移动速度自然跟随，"
            "不突然加速或减速，保持稳定器式的平稳、无明显晃动。"
        )
    return f"镜头{raw}，幅度小而明确，运动平顺连续、不突然加速或减速。"


def _environment_motion_sentence(shot_context: dict[str, Any]) -> str:
    """环境动态只按需写入：分镜明确标注 environment_motion 时才描述。

    默认不写树叶草叶轻摆、窗帘纸张飘动等通用微动——背景元素全员微动
    是视频 AI 味（全程均匀插值）的主要来源之一，无戏元素应静止持帧。
    """
    environment_motion = str(shot_context.get("environment_motion") or "").strip()
    if not environment_motion:
        return ""
    return _ensure_sentence_end(environment_motion.rstrip("。"))


def _continuity_sentence(transition: str, prev_ending: str, scene_name: str) -> str:
    if transition == "continuous":
        base = _ensure_sentence_end(prev_ending) if prev_ending else ""
        if base:
            return (
                f"这一镜直接接在上一镜之后：{base}"
                "人物仍保持上一镜结束时的位置、姿态与朝向，动作从这里自然开始。"
            )
        return "这一镜直接接在上一镜之后，人物的位置、姿态与朝向保持连续。"
    if transition == "elliptical":
        location = f"直接切至{scene_name}" if scene_name else "重新建立画面"
        return (
            f"上一镜结束后省略了一段过程，本镜{location}，不连续展示中间的移动或转场；"
            "人物的服装与随身物品保持连续。"
        )
    if transition == "same_scene_cut":
        location = f"{scene_name}内" if scene_name else "同一场景"
        return (
            f"本镜与上一镜同处{location}，属于独立机位（对切或景别切换），"
            "不承接上一镜的画面构图；人物的空间位置与持有物承接上一镜，"
            "构图以本镜起始画面为准。"
        )
    if scene_name:
        return f"镜头切换至{scene_name}，本镜是全新的画面，不承接上一镜的构图。"
    return "本镜是全新的画面，不承接上一镜的构图。"


def continuity_opening_sentence(transition: str, prev_ending: str, scene_name: str) -> str:
    """连续性开头句的公开入口：导演计划渲染器与自然语言渲染器共用同一口径。

    换场景（scene_change / elliptical 且空间不同）时明确写出省略式切换，
    避免「上一镜结束动作」被视频模型理解成同一时空连续承接。
    """
    return _continuity_sentence(transition, prev_ending, scene_name)


def _negative_line(
    negative_prompt: str,
    dynamic_rules: Sequence[str] = (),
    *,
    intentional_flicker: bool = False,
) -> str:
    base_items = [
        "人物变形或服装变化",
        "新增人物",
        "画面内文字或字幕",
        "道具瞬移",
        "道具脱手悬空飞行",
        "隔空移物",
        "隔空取物",
    ]
    if not intentional_flicker:
        base_items.extend(["灯光频闪", "画面闪烁", "光线忽明忽暗"])
    base = f"画面中不出现：{'、'.join(base_items)}。"
    extra = re.sub(
        r"^禁止出现\s*[:：]\s*",
        "",
        str(negative_prompt or "").strip(),
    ).rstrip("。")
    extra = extra.strip(" ，、；;")
    if not extra and not dynamic_rules:
        return base
    covered = (
        "人物变形",
        "服装变化",
        "新增人物",
        "文字",
        "字幕",
        "道具瞬移",
        "悬空飞行",
        "隔空移物",
        "隔空取物",
        "灯光频闪",
        "画面闪烁",
        "忽明忽暗",
        "水印",
    )
    clauses = [item.strip() for item in re.split(r"[，,；;、]", extra) if item.strip()]
    kept = [item for item in clauses if not any(word in item for word in covered)]
    if intentional_flicker:
        kept = [
            item
            for item in kept
            if not any(k in item for k in ("灯光频闪", "画面闪烁", "光线忽明忽暗", "忽明忽暗"))
        ]
    for rule in dynamic_rules:
        if rule not in base and not any(rule in item for item in kept):
            kept.append(rule)
    if not kept:
        return base
    return base.rstrip("。") + "；" + "、".join(kept) + "。"


def render_natural_video_prompt(
    *,
    style_prompt: str,
    aspect_ratio: str,
    duration_sec: float,
    action_flow: str,
    shot_context: dict[str, Any],
    dialogue_entries: Sequence[dict[str, str]],
    tokens: Sequence[ReferenceToken] = (),
    negative_prompt: str = "",
    visual_bible: Mapping[str, Any] | None = None,
    audio_driven: bool = False,
) -> str:
    """把结构化事实渲染成自然语言视频提示词（少量自然段）。"""
    from app.dynamic_pipeline.visual_anchor import (
        compile_visual_bible,
        render_visual_style_spec,
        visual_style_negative_terms,
    )

    style_spec = compile_visual_bible(style_prompt, visual_bible)
    structured_style = render_visual_style_spec(style_spec)
    scene_name = str(shot_context.get("scene_name") or "").strip()
    characters = [str(item).strip() for item in (shot_context.get("characters") or []) if item]
    props = [str(item).strip() for item in (shot_context.get("props") or []) if item]
    opening = str(shot_context.get("opening_frame") or "").strip()
    ending = str(shot_context.get("ending_frame") or "").strip()
    transition = str(shot_context.get("transition_from_prev") or "scene_change")
    prev_ending = str(shot_context.get("prev_end_state") or "").strip()
    shot_type = str(shot_context.get("shot_type") or "").strip()
    camera_angle = str(shot_context.get("camera_angle") or "").strip()
    camera_move = shot_context.get("camera_move")
    composition = str(
        shot_context.get("composition") or shot_context.get("frame_description") or ""
    ).strip()
    sound_effects = str(shot_context.get("sound_effects") or "").strip()
    voice_over = str(shot_context.get("voice_over") or "").strip()

    token_list = list(tokens)
    keyframe = next((item for item in token_list if item.role == "keyframe"), None)
    prev_end_frame = next((item for item in token_list if item.role == "prev_end_frame"), None)
    prev_keyframe = next(
        (item for item in token_list if item.role == "previous_keyframe"), None
    )
    scene_token = next((item for item in token_list if item.role == "scene_layout"), None)
    reference_notes: list[str] = []
    character_tokens = _match_tokens_by_names(
        token_list, "character_identity", characters, diagnostics=reference_notes
    )
    prop_tokens = _match_tokens_by_names(
        token_list, "prop_identity", props, diagnostics=reference_notes
    )
    extra_tokens = [
        item
        for item in token_list
        if item.role == "reference"
        or (
            item.role == "character_identity"
            and item.token not in {matched.token for matched in character_tokens.values()}
        )
        or (
            item.role == "prop_identity"
            and item.token not in {matched.token for matched in prop_tokens.values()}
        )
    ]

    paragraphs: list[str] = []

    # 第一段：场景、时间与整体画面气质
    opening_lines = [
        _ensure_sentence_end(f"这一镜发生在{scene_name}") if scene_name else "本镜画面。",
        (
            _ensure_sentence_end(
                f"整体延续{_strip_trailing_punct(str(style_prompt or _DEFAULT_STYLE).strip())}"
                "的风格"
            )
            + f"画面比例 {aspect_ratio}，时长约 {duration_sec:g} 秒。"
        ),
        structured_style if structured_style else "",
    ]
    if scene_token:
        opening_lines.append(
            f"场景结构、陈设与光线沿用 {scene_token.token} 的参考素材。"
        )
    paragraphs.append("".join(opening_lines))

    # 第二段：人物初始状态与起始画面
    start_lines: list[str] = []
    position_parts = _split_person_parts(shot_context.get("positions"))
    # 位置描述里标注「入画」的角色（如「仅在末段入画」）开场并不在画面里：
    # 不能写进起始画面锁定句，否则模型会从第 0 秒就把该角色生成进画面。
    late_entry_parts = {
        person: next((part for part in re.split(r"[，,]", details) if "入画" in part), "")
        for person, details in position_parts
        if "入画" in details
    }
    continuity = _continuity_sentence(transition, prev_ending, scene_name)
    if continuity:
        start_lines.append(continuity)
    if prev_end_frame and keyframe and token_number(prev_end_frame) < token_number(keyframe):
        start_lines.append(
            f"画面从 {prev_end_frame.token}（上一镜的结束画面）自然进入，"
            f"向 {keyframe.token} 展示的目标画面发展。"
        )
    elif keyframe:
        on_screen = [name for name in characters if name not in late_entry_parts]
        if on_screen:
            subject = "、".join(on_screen)
            start_lines.append(
                f"以 {keyframe.token} 作为这一镜的起始画面，"
                f"沿用其中{subject}的位置、朝向、服装以及人物与场景之间的空间关系。"
            )
        elif characters:
            start_lines.append(
                f"以 {keyframe.token} 作为这一镜的起始画面，"
                "沿用其中的场景结构、陈设与光线关系。"
            )
        else:
            start_lines.append(
                f"以 {keyframe.token} 作为这一镜的起始画面，"
                "沿用其中人物与场景之间的位置、朝向、服装与空间关系。"
            )
        for name in characters:
            timing = late_entry_parts.get(name, "").strip(" ，,")
            if timing:
                start_lines.append(f"{name}在起始画面中不出现，{timing}。")
        if prev_end_frame:
            start_lines.append(
                f"上一镜的结束画面（{prev_end_frame.token}）仅用于衔接连贯，"
                "不改变本镜的起始构图。"
            )
    elif prev_end_frame:
        start_lines.append(f"起始状态承接 {prev_end_frame.token}（上一镜的结束画面）。")
    if prev_keyframe:
        start_lines.append(f"人物与空间的关系沿用 {prev_keyframe.token}（上一镜的画面）。")
    cleaned_opening = _clean_opening(opening)
    if cleaned_opening:
        start_lines.append(_ensure_sentence_end(f"这一镜开始时，{cleaned_opening}"))
    if characters:
        start_lines.append(_ensure_sentence_end(f"画面中的角色只有{'、'.join(characters)}"))
    if position_parts:
        start_lines.append(_ensure_sentence_end(f"开始时，{_position_sentence(position_parts)}"))
    expression_parts = _split_person_parts(shot_context.get("expressions"))
    if expression_parts:
        start_lines.append(_expression_sentence(expression_parts) + "。")
    for name in characters:
        token = character_tokens.get(name)
        if token is not None:
            start_lines.append(
                f"{name}的外貌、发型和当天服装沿用 {token.token} 的参考素材，"
                "镜头过程中不发生变化。"
            )
    if start_lines:
        paragraphs.append("".join(start_lines))

    # 第三段：动作发展
    flow = _normalize_timeline_flow(action_flow, duration_sec)
    if flow:
        action_lines = [f"从这一起始状态出发，{flow}"]
        if characters:
            # 节奏句按画风媒介分支：二维绘画保留关键姿势顿挫（快出慢收 + 短暂持帧）；
            # 三维CG / 真人写实要求细微动作自然连续，不强制逐帧持帧，
            # 避免走路顿、转头跳、眼神卡。
            medium = style_medium_of(style_spec)
            if medium in {"3d", "photoreal"}:
                action_lines.append(
                    "动作按快出、慢收的节奏执行，短暂停顿时有清晰的关键姿势；"
                    "人物步行、转头、视线变化与细微肢体动作保持自然连续，"
                    "不做机械匀速运动，也不强制逐帧持帧；"
                    "头发与衣摆随动作带出轻微过冲，主体停住后短暂回稳。"
                )
            else:
                action_lines.append(
                    "动作按快出、慢收的节奏执行，关键姿势之间快速过渡，"
                    "停顿时有短暂持帧；头发与衣摆随动作带出轻微过冲，"
                    "主体停住后短暂回稳。"
                )
        if props:
            prop_note = _strip_trailing_punct(f"本镜道具：{'、'.join(props)}")
            if prop_tokens:
                prop_references = "；".join(
                    f"{name}沿用 {token.token} 的外观与材质" for name, token in prop_tokens.items()
                )
                if prop_references:
                    # 句号必须留在最后：先补句号再追引用会拼出「。；」接缝。
                    prop_note = f"{prop_note}；{prop_references}"
            prop_note = _ensure_sentence_end(prop_note) + (
                "道具被拿取、递出、接取或移动时，必须全程由手部手指实体握持接触，"
                "随手臂伸展与动作路径自然位移，严禁道具脱手悬空飞行、严禁隔空移物；"
                "未发生交互时道具保持原位，严禁悬空漂浮或瞬移。"
            )
            action_lines.append(prop_note)
        elif any(kw in flow for kw in ("递给", "递出", "递到", "递向", "拿给", "交给", "递过")):
            action_lines.append(
                "物品被传递、递出或拿取时，必须全程由手部手指实体握持接触，"
                "随手臂伸展与动作路径自然位移，严禁道具脱手悬空飞行、严禁隔空移物；"
                "未发生交互时道具保持原位，严禁悬空漂浮或瞬移。"
            )
        paragraphs.append("".join(action_lines))

    # 第四段：摄影机与构图
    camera_lines: list[str] = []
    if shot_type or camera_angle:
        framing = "、".join(
            item for item in (f"景别为{shot_type}" if shot_type else "", camera_angle) if item
        )
        camera_lines.append(_ensure_sentence_end(framing))
    camera_lines.append(_camera_sentence(camera_move))
    if composition:
        cleaned_comp = _dedupe_composition_clauses(composition.rstrip("。"), cleaned_opening)
        if cleaned_comp:
            camera_lines.append(_ensure_sentence_end(f"构图方面，{cleaned_comp}"))
    if scene_name and composition:
        camera_lines.append(
            f"背景保持{scene_name}的环境细节，前景随人物动作自然形成层次。"
        )
    if camera_lines:
        paragraphs.append("".join(camera_lines))

    # 第五段：对白、声音、环境动态、连续性与结束状态
    tail_lines: list[str] = []
    dialogue_entries = list(dialogue_entries)
    if dialogue_entries:
        valid_entries: list[tuple[str, str]] = []
        for item in dialogue_entries:
            speaker = str(item.get("speaker") or "").strip()
            text = str(item.get("text") or "").strip()
            if not speaker or not text:
                # 缺键条目不能抛 KeyError，也不能拼出空台词；跳过并记 warning。
                logger.warning("对白条目缺少 speaker/text，已跳过：%s", item)
                continue
            valid_entries.append((speaker, text))
        if valid_entries:
            tail_lines.append("本镜对白按以下顺序进行：")
            tail_lines.extend(
                _ensure_sentence_end(f"第{index}句，{speaker}说：“{text}”")
                for index, (speaker, text) in enumerate(valid_entries, start=1)
            )
            # 「其余角色保持聆听」只在多角色镜头成立：单人镜头写入这句是模板冗余，
            # 反而可能诱导模型在画面里补出第二个倾听者。
            others_line = "，其余角色保持专注聆听与神态反应" if len(characters) > 1 else ""
            if audio_driven:
                # Provider 收到本镜配音音频，口型由音频驱动，可以要求自然配合。
                tail_lines.append(f"说话人开口时口型与配音自然配合{others_line}。")
            else:
                # 无音频输入时模型只能凭空表演说话：要求嘴部动作克制、幅度轻微，
                # 避免夸张口型与后期配音严重错位；对白由后期配音与字幕呈现。
                tail_lines.append(
                    "说话人嘴部只做轻微启合、口型幅度克制（对白由后期配音与字幕呈现）"
                    f"{others_line}。"
                )
        else:
            no_dialogue = "本镜没有画内对白，人物全程不开口"
            no_dialogue += (
                "；旁白与画外音由后期合成，画面人物保持闭口。" if voice_over else "。"
            )
            tail_lines.append(no_dialogue)
    else:
        no_dialogue = "本镜没有画内对白，人物全程不开口"
        no_dialogue += (
            "；旁白与画外音由后期合成，画面人物保持闭口。" if voice_over else "。"
        )
        tail_lines.append(no_dialogue)
    if sound_effects:
        tail_lines.append(_ensure_sentence_end(f"环境与动作声：{sound_effects}"))
    env_motion = _environment_motion_sentence(shot_context)
    if env_motion:
        tail_lines.append(env_motion)
    if ending:
        tail_lines.append(
            f"接近结尾时，{_ensure_sentence_end(ending)}"
        )
    if extra_tokens:
        tail_lines.append(
            "；".join(f"{item.token} 作为画面参考" for item in extra_tokens) + "。"
        )
    # 人物服装/外观文字兜底锚点：防止单图或长镜视频中人物换装换发色
    character_costumes = shot_context.get("character_costumes")
    if isinstance(character_costumes, Mapping) and character_costumes:
        costume_hints = [
            f"{char_name}（{str(desc).strip()}）"
            for char_name, desc in character_costumes.items()
            if str(char_name).strip() and str(desc or "").strip()
        ]
        if costume_hints:
            tail_lines.append(f"人物外貌与着装始终沿用：{'；'.join(costume_hints)}。")
    # 光影稳定句按画风媒介分支：二维绘画 / 半写实电影感 / 三维渲染 / 真人写实
    # 各有对应措辞；unknown 媒介不注入任何预置光影表达。
    medium = style_medium_of(style_spec)
    if medium == "2d":
        if getattr(style_spec.lighting, "realism", "") == "写实电影布光":
            tail_lines.append(
                "光线与阴影按写实电影布光逻辑保持稳定，光源方向与明暗关系不漂移、不跳变。"
            )
        else:
            tail_lines.append(
                "光线与阴影以二维绘画语言保持稳定，不随人物与镜头移动产生写实光影变化。"
            )
    elif medium == "3d":
        tail_lines.append(
            "光线与阴影随人物与镜头运动保持三维渲染的光影一致，"
            "光源方向与明暗关系不漂移、不跳变。"
        )
    elif medium == "photoreal":
        tail_lines.append(
            "光线与阴影随人物与镜头运动保持真实光学规律一致，"
            "物理快门动态模糊自然，光源方向与明暗关系不漂移、不跳变。"
        )
    intentional_flicker = any(
        kw in str(action_flow)
        or kw in str(opening)
        or kw in str(shot_context.get("action", ""))
        or kw in str(shot_context.get("lighting", ""))
        for kw in (
            "忽明忽暗",
            "闪烁",
            "频闪",
            "电光",
            "雷电",
            "火光",
            "摇曳",
            "烛光",
            "故障灯",
            "火苗跳动",
            "烛火跳动",
            "光影跳动",
            "灯光跳动",
        )
    )
    if medium in {"2d", "3d", "photoreal"}:
        if not intentional_flicker:
            tail_lines.append(
                "场景照明与环境光线保持恒定稳定，光源无频闪、无忽明忽暗、画面无闪烁跳变。"
            )
        else:
            tail_lines.append(
                "场景明暗变化契合环境剧情氛围，过渡平滑自然。"
            )
    paragraphs.append("".join(tail_lines))

    # 协议尾部：负向段与运动风格锁行均在渲染器出口注入，格式为
    # 行首标签 + 英文冒号，与视觉校验器的豁免口径一致。
    negative = negative_prompt
    for term in visual_style_negative_terms(style_spec):
        if term not in str(negative or ""):
            negative = f"{negative or ''}、{term}"
    neg_str = _negative_line(
        negative,
        dynamic_negative_rules_for(style_spec),
        intentional_flicker=intentional_flicker,
    )
    paragraphs.append(f"Negative: {neg_str}")
    motion_lock = motion_style_lock_for(style_spec)
    cadence_lock = animation_cadence_lock_for(style_spec)
    if motion_lock:
        paragraphs.append(f"Motion style lock: {motion_lock}")
    if cadence_lock:
        paragraphs.append(f"Animation cadence lock: {cadence_lock}")

    compiled = "\n\n".join(part for part in paragraphs if part.strip())
    return compiled


def validate_prompt_references(
    prompt: str,
    tokens: Sequence[ReferenceToken],
    *,
    require_keyframe: bool = True,
) -> ReferenceValidation:
    """确定性校验最终提示词中的 @ImageN 引用。

    检查项：

    - 提示词中出现的每个 @ImageN 是否都有对应绑定（禁止引用不存在的 token）；
    - 必需的关键帧引用是否丢失（compile 路径必须保留）；
    - 同一 token 是否被绑定到多个素材（由 token 列表本身保证，这里查重）。
    """
    issues: list[str] = []
    found = _IMAGE_TOKEN_RE.findall(prompt or "")
    found_tokens = [f"@Image{number}" for number in found]
    known = {token.token for token in tokens}
    # token 列表内同一编号出现两次 = 同一编号指向多个素材
    seen: dict[str, tuple[str, str]] = {}
    for token in tokens:
        if token.token in seen and seen[token.token] != (token.role, token.label):
            issues.append(
                f"引用 {token.token} 被绑定到多个素材：{seen[token.token]} 与 "
                f"{(token.role, token.label)}"
            )
        seen.setdefault(token.token, (token.role, token.label))
    for token in found_tokens:
        if token not in known:
            issues.append(f"提示词引用了不存在的参考素材 {token}")
    if require_keyframe:
        keyframe = next((item for item in tokens if item.role == "keyframe"), None)
        if keyframe is not None and keyframe.token not in found_tokens:
            issues.append(f"当前分镜关键帧引用 {keyframe.token} 缺失")
    return ReferenceValidation(issues=issues, tokens_in_prompt=found_tokens)


__all__ = [
    "ReferenceToken",
    "ReferenceValidation",
    "naturalize_timeline_flow",
    "parse_reference_anchors",
    "render_natural_video_prompt",
    "token_number",
    "validate_natural_style",
    "validate_prompt_references",
    "_FORBIDDEN_TEMPLATE_WORDS",
]

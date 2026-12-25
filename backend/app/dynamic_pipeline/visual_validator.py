"""确定性视觉一致性校验器与视频时间锁协议。

用途：在 Prompt 编译出口与旧链路出口扫描下游生成提示词中的越权美术描述，
把「项目画风唯一来源」从文字约束升级为可执行的确定性检查。

口径：
- 项目画风原文（style_prompt / VisualBible）是唯一事实来源，不参与校验；
  同一词汇若已出现在画风原文中，不重复判定。
- 校验对象是下游生成提示词（角色/场景/道具/分镜/视频）的正向内容，
  负向提示词中的禁词是期望表达，不参与扫描。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

# 禁词表：写实化 / 电影化 / 三维化的美术越权词。
# 中文词保留精确匹配；英文词按整词边界匹配。
FORBIDDEN_LATIN_TERMS: tuple[str, ...] = (
    "PBR",
    "photorealistic",
    "photo-realistic",
    "realistic skin",
    "cinematic",
    "cinematic lighting",
    "dramatic lighting",
    "ray tracing",
    "raytracing",
    "volumetric lighting",
    "octane render",
    "unreal engine",
    "realistic reflection",
    "physically accurate",
    "physically based",
    "soft depth of field",
    "realistic rain",
    "realistic fire",
    "realistic water",
    "realistic hair",
    # 写实摄影参数：镜头焦段、大光圈与散景。二维画风锁要求景深/虚化由画风
    # 指纹决定，下游提示词自带这些参数即属越权注入。
    "bokeh",
    "shallow depth of field",
    "f1.8",
    "f/1.8",
    "f1.4",
    "f/1.4",
    "f0.95",
    "f/0.95",
    "24mm",
    "35mm",
    "50mm",
    "85mm",
    "105mm",
    "135mm",
    # 电影摄影机品牌与机型（不含裸品牌词 red/sony：会与普通英文词冲突，
    # 机型统一用带修饰的完整写法覆盖）。
    "sony venice",
    "arri alexa",
    "arri",
    "red komodo",
    "red camera",
    "blackmagic",
    "canon eos",
)
FORBIDDEN_CJK_TERMS: tuple[str, ...] = (
    "真实反射",
    "镜面高光",
    "透明折射",
    "电影感布光",
    "电影光影",
    "电影级灯光",
    "电影级质感",
    "体积光",
    "物理精确",
    "物理模拟",
    "真实材质",
    "逼真材质",
    "真实发丝",
    "每根发丝清晰可见",
    "背景柔和虚化",
    "真实皮肤",
    "真实布料",
    "写实渲染",
    "三维写实",
    "3D建模渲染",
    "真实物理",
    "流体模拟",
    "摄影级反射",
    # 写实摄影参数（景深/虚化/大光圈）：与二维画风锁直接冲突。
    "浅景深",
    "深景深",
    "大光圈",
    "背景虚化",
    "景深",
)
_FORBIDDEN_LATIN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    + "|".join(
        r"\s+".join(re.escape(part) for part in term.split())
        for term in sorted(FORBIDDEN_LATIN_TERMS, key=len, reverse=True)
    )
    + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

# 同级语义冲突对：双方同时出现在下游内容中即判定冲突（若一方来自画风原文，
# 另一方出现在下游内容同样判定冲突）。
_SEMANTIC_CONFLICT_PAIRS: tuple[tuple[str, str], ...] = (
    ("粗笔", "精细轮廓"),
    ("粗笔", "细腻线条"),
    ("粗笔", "纤细轮廓"),
    ("写意", "每根发丝"),
    ("二维", "真实空间体积感"),
    ("二维", "浅景深"),
    ("二维", "背景虚化"),
    ("无景深", "背景虚化"),
    ("无景深", "浅景深"),
    ("无景深", "bokeh"),
    ("低饱和", "高饱和"),
    ("墨色明暗", "真实光影"),
    ("绘画概括", "逐根发丝"),
    ("克制配色", "色彩绚丽"),
)

# 视频 Motion / Temporal Style Lock 协议文本（咨询建议 16）。
# 必须放在渲染器尾部注入，不能放在导演计划自由文本中：
# shot_video_optimize.md 会删除「锁定/保持/稳定」类措辞。
MOTION_STYLE_LOCK_TEXT = (
    "运动风格锁：视频仅对现有二维绘画画面进行运动延展，全程保持原始关键帧的二维绘画属性；"
    "不得将人物、建筑、服装、器物、水体、雨水或光影重解释为真实摄影、三维渲染或 PBR 材质；"
    "运动过程中线条粗细、墨色浓度、上色方式与笔触质感保持稳定；"
    "人物面部不得因转头、眨眼或嘴部运动而提高写实程度；"
    "画面中若出现雨、水、烟、火、光等动态元素，一律采用二维写意动画表达，不做真实物理模拟。"
)

# 视频负向补充：反动态写实化（追加到全局负向规则）。
# 仅适用于二维绘画类画风；三维CG/真人写实项目中 PBR、真实反射、摄影级景深
# 是正向要求，注入该组条款会反向禁用正向画风（见 dynamic_negative_rules_for）。
DYNAMIC_REALISM_NEGATIVE_RULES = (
    "写实化动态",
    "真实物理模拟",
    "流体模拟",
    "PBR 材质",
    "真实反射",
    "摄影级景深",
)

# 未知画风保守锁：画风无法识别时仍保持关键帧画法稳定、禁跨媒介重解释。
# 与二维版同口径但弱化媒介断言——不预设二维/三维/写实，只锁定「不漂移」。
MOTION_STYLE_LOCK_TEXT_UNKNOWN = (
    "运动风格锁：视频仅对现有画面进行运动延展，全程保持原始关键帧的画法与材质属性；"
    "不得将人物、建筑、服装、器物、水体、雨水或光影重解释为其他媒介的摄影、三维渲染或 PBR 材质；"
    "运动过程中线条粗细、上色方式与笔触质感保持稳定；"
    "人物面部不得因转头、眨眼或嘴部运动而提高写实程度；"
    "画面中若出现雨、水、烟、火、光等动态元素，延续关键帧已有的表达方式，不做真实物理模拟。"
)

ANIMATION_CADENCE_LOCK_TEXT_UNKNOWN = (
    "动画节奏锁：动作遵循快出、慢收、短暂停住的节奏，关键姿势之间快速过渡；"
    "人物面部与身体保持关键帧画法；"
    "头发与衣摆等附属物在主体停住后短暂过冲再回稳；"
    "除叙事必需元素外，背景与无戏元素保持沉静稳定。"
)

_UNKNOWN_CONSERVATIVE_NEGATIVE_RULES = (
    "写实化动态",
    "真实物理模拟",
    "流体模拟",
)

# 三维CG项目的运动风格锁：与二维版同构，但锁定对象是三维渲染属性，
# 防止模型把三维渲染帧漂移回二维手绘。
MOTION_STYLE_LOCK_TEXT_3D = (
    "运动风格锁：视频仅对现有三维渲染画面进行运动延展，全程保持原始关键帧的三维CG属性；"
    "不得将人物、建筑、服装、器物、水体、雨水或光影重解释为二维手绘、平涂动漫或赛璐璐；"
    "运动过程中模型轮廓、PBR材质、反射与三维光影关系保持稳定；"
    "人物面部不得因转头、眨眼或嘴部运动而改变写实程度；"
    "画面中若出现雨、水、烟、火、光等动态元素，一律采用三维渲染表达，不做二维手绘式贴图或赛璐璐明暗。"
)

# 真人写实项目的运动风格锁：锁定写实影像属性，排除二维手绘与三维CG漂移。
MOTION_STYLE_LOCK_TEXT_PHOTOREAL = (
    "运动风格锁：视频仅对现有写实影像画面进行运动延展，全程保持原始关键帧的真人实拍属性；"
    "不得将人物、建筑、服装、器物、水体、雨水或光影重解释为二维手绘、三维CG或卡通渲染；"
    "运动过程中皮肤质感、面料纹理、光线与反射属性保持稳定；"
    "人物面部不得因转头、眨眼或嘴部运动而失真；"
    "画面中若出现雨、水、烟、火、光等动态元素，一律保持真实摄影质感表达，不做二维手绘或CG特效。"
)

# 视频动画节奏锁协议（咨询建议：去视频 AI 味）。
# 与 Motion style lock 同属渲染器出口注入的约束文本，不在导演计划自由文本中：
# shot_video_optimize.md 会删除「锁定/保持/稳定」类措辞。
# 全部采用正向表述：点名缺陷（如「不做平滑插值」）会按负向召唤口径适得其反。
ANIMATION_CADENCE_LOCK_TEXT = (
    "动画节奏锁：运动采用手绘二维动画节奏（一拍二），关键姿势之间快速过渡，"
    "姿势与姿势之间保留持帧停顿，画面呈现清晰的张数顿挫感；"
    "快速动作的速度感交给速度线、涂抹帧与背景滚动表达，人物面部与身体保持关键帧画法；"
    "动作遵循快出、慢收、短暂停住的节奏，头发与衣摆等附属物在主体停住后短暂过冲再回稳；"
    "除叙事必需元素外，背景与无戏元素保持静止持帧。"
)

# 三维CG项目的动画节奏锁：保留关键姿势的节奏感（去视频AI味），但不强制
# 一拍二持帧与涂抹帧——三维CG + 写实题材的动作大量依赖眼神、肩颈、步伐等
# 细微连续运动，逐帧顿挫会造成走路顿、转头跳、眼神卡；
# 改为「快出慢收 + 短暂停顿 + 自然连续」，并在需要力度时靠关键姿势与
# 运动模糊强化，明确排除二维涂抹线/手绘残影/赛璐璐速度表现。
ANIMATION_CADENCE_LOCK_TEXT_3D = (
    "动画节奏锁：动画节奏以清晰关键姿势为主，动作遵循快出、慢收、短暂停顿；"
    "人物步行、转头、视线变化与细微肢体动作保持自然连续，不做机械匀速运动，"
    "也不强制逐帧持帧。需要强调动作力度时可适度强化关键姿势与运动模糊，"
    "但不得出现二维涂抹线、手绘残影或赛璐璐式速度表现；"
    "头发与衣摆等附属物在主体停住后短暂过冲再回稳；"
    "除叙事必需元素外，背景与无戏元素保持相对静止。"
)

# 半写实电影感二维项目的动画节奏锁：保留快出慢收与关键姿势停留，
# 人物面部微表情平滑过渡，不使用一拍二顿挫感或涂抹帧等粗糙二维动画特征。
ANIMATION_CADENCE_LOCK_TEXT_2D_CINEMATIC = (
    "动画节奏锁：动作遵循快出、慢收与关键姿势停留，人物面部微表情、眨眼与呼吸过渡平滑自然，"
    "不出现机械卡顿或抽帧断续；快速动作的速度感交由运动模糊表达，人物面部与身体保持关键帧画法；"
    "头发与衣摆等附属物在主体停住后短暂过冲再回稳；除叙事必需元素外，背景与无戏元素保持沉静稳定。"
)

# 真人写实项目不使用一拍二抽帧节奏：动作按真实物理规律过渡。
ANIMATION_CADENCE_LOCK_TEXT_PHOTOREAL = (
    "动画节奏锁：运动节奏遵循真实物理规律，关键动作之间过渡自然；"
    "动作遵循快出、慢收的节奏，头发与衣摆等附属物在主体停住后短暂过冲再回稳；"
    "除叙事必需元素外，背景与无戏元素保持静止。"
)

StyleMedium = Literal["2d", "3d", "photoreal", "unknown"]


def style_medium_of(spec: Any) -> StyleMedium:
    """按结构化画风判定渲染媒介：``3d`` / ``photoreal`` / ``2d`` / ``unknown``。

    判定依据是推导分支写入的结构化指纹与材质方法：
    - 三维CG分支：``material.pbr`` 为 True；
    - 真人写实分支：``render_fingerprint`` 以「画面为真人实拍」开头；
    - 指纹或材质方法已推导（二维/国漫/水墨/半写实等）按二维绘画处理；
    - 指纹与材质方法均为空（未命中任何推导关键词、用户也未设置结构化字段）
      返回 ``unknown``：不套用任何二维/写实预置锁，避免误伤三渲二、像素、
      皮影等未识别画风。
    """
    material = getattr(spec, "material", None)
    if getattr(material, "pbr", None) is True:
        return "3d"
    fingerprint = str(getattr(spec, "render_fingerprint", "") or "")
    if fingerprint.startswith("画面为真人实拍"):
        return "photoreal"
    if fingerprint.startswith("画面为三维建模渲染"):
        return "3d"
    method = str(getattr(material, "method", "") or "").strip() if material else ""
    if fingerprint.strip() or method:
        return "2d"
    return "unknown"


def _cinematic_two_d(spec: Any) -> bool:
    """二维媒介中的电影感变体（半写实电影感）：写实电影布光 + 景深启用。"""
    lighting = getattr(spec, "lighting", None)
    return getattr(lighting, "realism", "") == "写实电影布光"


def motion_style_lock_for(spec: Any) -> str:
    """按画风媒介选择运动风格锁文本；unknown 用通用保守锁兜底。"""
    medium = style_medium_of(spec)
    if medium == "3d":
        return MOTION_STYLE_LOCK_TEXT_3D
    if medium == "photoreal":
        return MOTION_STYLE_LOCK_TEXT_PHOTOREAL
    if medium == "unknown":
        return MOTION_STYLE_LOCK_TEXT_UNKNOWN
    return MOTION_STYLE_LOCK_TEXT


def animation_cadence_lock_for(spec: Any) -> str:
    """按画风媒介选择动画节奏锁文本；unknown 用通用保守锁兜底。

    三维CG 使用自然连续版节奏锁（关键姿势 + 快出慢收 + 自然连续，不强制
    一拍二持帧/涂抹帧），避免写实题材细微动作被逐帧顿挫；
    半写实电影感二维保留关键姿势顿挫版本，但不带「手绘二维、速度线」措辞。
    """
    medium = style_medium_of(spec)
    if medium == "3d":
        return ANIMATION_CADENCE_LOCK_TEXT_3D
    if medium == "photoreal":
        return ANIMATION_CADENCE_LOCK_TEXT_PHOTOREAL
    if medium == "unknown":
        return ANIMATION_CADENCE_LOCK_TEXT_UNKNOWN
    if _cinematic_two_d(spec):
        return ANIMATION_CADENCE_LOCK_TEXT_2D_CINEMATIC
    return ANIMATION_CADENCE_LOCK_TEXT


def dynamic_negative_rules_for(spec: Any) -> tuple[str, ...]:
    """反动态写实化负向条款：二维绘画项目全量，未知画风用保守子集兜底。

    三维CG/真人写实项目中 PBR、真实反射、摄影级景深是正向要求，
    注入该组条款会与正向画风指纹直接冲突。
    半写实电影感变体正向启用景深时，剔除「摄影级景深」避免同镜正负互斥。
    """
    medium = style_medium_of(spec)
    if medium == "unknown":
        return _UNKNOWN_CONSERVATIVE_NEGATIVE_RULES
    if medium != "2d":
        return ()
    rules = list(DYNAMIC_REALISM_NEGATIVE_RULES)
    if getattr(getattr(spec, "depth_of_field", None), "enabled", None) is True:
        rules = [item for item in rules if item != "摄影级景深"]
    return tuple(rules)

_VALIDATOR_DIAGNOSTIC_CODES = {
    "visual_conflict_forbidden_term",
    "visual_conflict_semantic",
    "visual_conflict_glow",
}

_GLOW_TERMS = ("光晕", "辉光", "泛光", "bloom")
_BLOOM_BOUNDARY_RE = re.compile(r"(?<![A-Za-z0-9_])bloom(?![A-Za-z0-9_])", re.IGNORECASE)


def _style_disables_glow(style_source: str, style: Any = None) -> bool:
    """画风是否声明禁用辉光（结构化 cinematic_glow=False 或文本禁用声明）。"""
    if isinstance(style, Mapping):
        lighting = style.get("lighting")
        if isinstance(lighting, Mapping) and lighting.get("cinematic_glow") is False:
            return True
    elif style is not None and hasattr(style, "lighting"):
        if getattr(getattr(style, "lighting", None), "cinematic_glow", None) is False:
            return True
    if not style_source:
        return False
    if "禁用电影级辉光" in style_source:
        return True
    return bool(
        re.search(r"辉光.{0,6}(?:禁用|关闭|禁止)|(?:禁用|关闭|禁止).{0,6}辉光", style_source)
    )


def _style_exemption_text(style: Any) -> str:
    """收集风格来源的正向文本作为豁免来源（排除负向规则与 forbidden_styles）。"""
    if style is None:
        return ""
    if isinstance(style, Mapping):
        payload = dict(style)
    elif hasattr(style, "model_dump"):
        payload = style.model_dump(mode="python")
    else:
        return str(getattr(style, "style_prompt", "") or "").strip()

    parts: list[str] = []

    def collect(value: Any, key: str = "") -> None:
        if key in (
            "global_negative_rules",
            "negative_prompt",
            "negative_rules",
            "forbidden_styles",
        ):
            return
        if isinstance(value, str):
            if value.strip():
                parts.append(value.strip())
        elif isinstance(value, Mapping):
            for sub_k, sub_v in value.items():
                collect(sub_v, sub_k)
        elif isinstance(value, list | tuple | set | frozenset):
            for item in value:
                collect(item, key)

    for k, v in payload.items():
        collect(v, k)

    # 显式启用的结构化三态特征，作为正向画风已声明特征豁免
    material = payload.get("material") if isinstance(payload, Mapping) else None
    if isinstance(material, Mapping):
        if material.get("photographic_reflection") is True:
            parts.append("摄影级反射")
        if material.get("pbr") is True:
            parts.append("PBR")
    elif hasattr(style, "material"):
        mat = style.material
        if getattr(mat, "photographic_reflection", None) is True:
            parts.append("摄影级反射")
        if getattr(mat, "pbr", None) is True:
            parts.append("PBR")

    lighting = payload.get("lighting") if isinstance(payload, Mapping) else None
    if isinstance(lighting, Mapping):
        if lighting.get("volumetric") is True:
            parts.append("体积光")
        if lighting.get("cinematic_glow") is True:
            parts.append("电影级辉光")
    elif hasattr(style, "lighting"):
        lt = style.lighting
        if getattr(lt, "volumetric", None) is True:
            parts.append("体积光")
        if getattr(lt, "cinematic_glow", None) is True:
            parts.append("电影级辉光")

    shading = payload.get("shading") if isinstance(payload, Mapping) else None
    if isinstance(shading, Mapping):
        if shading.get("realistic_shading") is True:
            parts.append("写实明暗")
    elif hasattr(style, "shading"):
        sh = style.shading
        if getattr(sh, "realistic_shading", None) is True:
            parts.append("写实明暗")

    return "\n".join(parts)


def _cut_protocol_sections(prompt: str) -> str:
    """协议段（负向、运动风格锁、动画节奏锁）是约束文本而非内容，不参与正向扫描。"""
    body = prompt
    for label in (
        "Negative prompt",
        "Negative",
        "Motion style lock",
        "Animation cadence lock",
        "负向提示词",
        "负向提示",
        "负向约束",
        "运动风格锁",
        "动画节奏锁",
        "禁止出现",
    ):
        escaped = re.escape(label)
        match = re.search(
            rf"^\s*(?:【{escaped}】\s*[:：]?|{escaped}\s*[:：])",
            body,
            re.MULTILINE | re.IGNORECASE,
        )
        if match:
            body = body[: match.start()]
    return body


def _positive_body(prompt: str) -> str:
    return _cut_protocol_sections(prompt or "")


_CJK_NEGATION_RE = re.compile(
    r"(?:"
    r"禁用|禁止|不得|不要|不可|不能|无需|无须|避免|排除|关闭|取消|并非|不是|毫不|严禁|禁绝"
    r"|非(?!常|凡|同)"
    r"|不(?!同|断|时|少|久|光|过|论)"
    r"|无(?!缝|边|限|数|比|论|意)"
    r"|禁(?!城)"
    r")"
)
_NEG_LIST_HEADER_RE = re.compile(
    r"(?:禁止|禁用|避免|排除|不要|不得)(?:风格|元素|词|词汇|出现|包含)?\s*[:：][^\n。；;!！?？]*$"
)
_EN_NEGATION_RE = re.compile(r"\b(?:no|not|without|never|avoid)\b", re.IGNORECASE)
_NEGATION_SUFFIXES = ("禁用", "关闭", "禁止")


def _is_negated(text: str, start: int, end: int) -> bool:
    """判断命中词是否处于否定语境（如「无体积光」「PBR 禁用」「禁止风格：3D、PBR」）。"""
    sent_raw = text[max(0, start - 64) : start]
    sent_cut = max(
        sent_raw.rfind("。"),
        sent_raw.rfind("；"),
        sent_raw.rfind(";"),
        sent_raw.rfind("！"),
        sent_raw.rfind("!"),
        sent_raw.rfind("？"),
        sent_raw.rfind("?"),
        sent_raw.rfind("\n"),
    )
    sentence_before = sent_raw[sent_cut + 1 :] if sent_cut >= 0 else sent_raw
    if _NEG_LIST_HEADER_RE.search(sentence_before):
        return True

    raw_before = text[max(0, start - 24) : start]
    last_punct_before = max(
        raw_before.rfind("。"),
        raw_before.rfind("；"),
        raw_before.rfind(";"),
        raw_before.rfind("！"),
        raw_before.rfind("!"),
        raw_before.rfind("？"),
        raw_before.rfind("?"),
        raw_before.rfind("，"),
        raw_before.rfind(","),
        raw_before.rfind("、"),
        raw_before.rfind("\n"),
    )
    before = raw_before[last_punct_before + 1 :] if last_punct_before >= 0 else raw_before
    if _CJK_NEGATION_RE.search(before) or _EN_NEGATION_RE.search(before):
        return True

    raw_after = text[end : min(len(text), end + 16)]
    punct_candidates = [
        idx
        for idx in (
            raw_after.find("。"),
            raw_after.find("；"),
            raw_after.find(";"),
            raw_after.find("！"),
            raw_after.find("!"),
            raw_after.find("？"),
            raw_after.find("?"),
            raw_after.find("，"),
            raw_after.find(","),
            raw_after.find("、"),
            raw_after.find("\n"),
        )
        if idx >= 0
    ]
    first_punct_after = min(punct_candidates) if punct_candidates else len(raw_after)
    after = raw_after[:first_punct_after]
    if any(suffix in after for suffix in _NEGATION_SUFFIXES):
        return True
    return False


# 画风指纹自身的景深声明（「景深逻辑」「景深：启用/禁用」）属于结构化画风
# 的合法声明，不是下游越权注入；命中时按声明豁免，避免每条提示词都误报。
_STYLE_DECLARATION_PATTERNS = (
    re.compile(r"景深逻辑"),
    re.compile(r"景深\s*[:：]\s*(?:启用|禁用|开启|关闭)"),
)


def _is_style_declaration(text: str, index: int, term: str) -> bool:
    """判断命中词是否处于画风指纹的声明语境。"""
    window = text[max(0, index - 4) : index + len(term) + 4]
    return any(pattern.search(window) for pattern in _STYLE_DECLARATION_PATTERNS)


def _forbidden_hits(text: str) -> list[str]:
    hits: list[tuple[int, int, str]] = []
    for match in _FORBIDDEN_LATIN_PATTERN.finditer(text):
        if _is_negated(text, match.start(), match.end()):
            continue
        hits.append((match.start(), match.end(), match.group(0)))
    for term in FORBIDDEN_CJK_TERMS:
        start = 0
        while True:
            index = text.find(term, start)
            if index < 0:
                break
            start = index + len(term)
            end = index + len(term)
            if _is_negated(text, index, end):
                continue
            if _is_style_declaration(text, index, term):
                continue
            # 已被更长命中覆盖的短词（如「浅景深」中的「景深」）不重复报告
            if any(start_at <= index and end_at >= end for start_at, end_at, _ in hits):
                continue
            hits.append((index, end, term))
    ordered: list[str] = []
    for _, _, term in hits:
        if term not in ordered:
            ordered.append(term)
    return ordered


def _contains_positive_claim(
    text: str,
    term: str,
    *,
    ignore_case: bool = False,
) -> bool:
    """文本中是否以正向陈述出现该词；否定语境（「无景深」「禁用浅景深」）不计入。"""
    if not text or not term:
        return False
    is_ascii = term.isascii() and any(ch.isalnum() for ch in term)
    if is_ascii:
        flags = re.IGNORECASE if ignore_case else 0
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])",
            flags,
        )
        for match in pattern.finditer(text):
            if not _is_negated(text, match.start(), match.end()):
                return True
        return False
    haystack = text.casefold() if ignore_case else text
    needle = term.casefold() if ignore_case else term
    start = 0
    while True:
        index = haystack.find(needle, start)
        if index < 0:
            return False
        if not _is_negated(text, index, index + len(term)):
            return True
        start = index + len(term)


def _conflict_hits(content: str, style_source: str) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for first, second in _SEMANTIC_CONFLICT_PAIRS:
        first_in_style = _contains_positive_claim(style_source, first, ignore_case=True)
        second_in_style = _contains_positive_claim(style_source, second, ignore_case=True)
        if first_in_style and second_in_style:
            continue
        first_in_content = _contains_positive_claim(content, first, ignore_case=True)
        second_in_content = _contains_positive_claim(content, second, ignore_case=True)
        if first_in_content and second_in_content:
            hits.append((first, second))
            continue
        if first_in_style and second_in_content:
            hits.append((first, second))
            continue
        if second_in_style and first_in_content:
            hits.append((first, second))
    return hits


_GENERIC_STYLE_UNITS = {
    "材质",
    "光影",
    "线条",
    "色彩",
    "画面",
    "风格",
    "质感",
    "光线",
    "灯光",
    "渲染",
}
_GENERIC_TERM_PREFIXES = {"背景", "画面", "材质", "真实", "光线", "光影", "渲染"}


def _style_exempt_units(style_source: str) -> list[str]:
    """画风原文中的正向概念单元，用于豁免下游复用的更长表达。"""
    units = [
        unit
        for unit in re.split(r"[\s，,。；;、]+", style_source)
        if len(unit) >= 2
        and unit not in _GENERIC_STYLE_UNITS
        and _contains_positive_claim(style_source, unit)
    ]
    roots = set()
    for term in FORBIDDEN_CJK_TERMS:
        root = term[:3] if len(term) >= 4 else term[:2]
        if root in _GENERIC_TERM_PREFIXES:
            continue
        if _contains_positive_claim(style_source, root):
            roots.add(root)
    return [*units, *roots]


def validate_visual_prompt(
    prompt: str,
    *,
    style: Any = None,
    path: str = "prompt",
) -> list[dict[str, Any]]:
    """校验一份下游生成提示词，返回诊断列表。

    返回项为 dict：``{"level", "code", "message", "path", "details"}``，
    便于调用方直接构造 Diagnostic；本模块不依赖 pydantic，避免服务层导入环。
    """
    content = _positive_body(prompt)
    style_source = _style_exemption_text(style)
    diagnostics: list[dict[str, Any]] = []

    hits = _forbidden_hits(content)
    folded_units = [unit.casefold() for unit in _style_exempt_units(style_source)]

    def _unit_exempts_term(unit: str, term_folded: str) -> bool:
        if not unit:
            return False
        # 英文短词（如 "real"、"red"）必须整词匹配，避免误豁免 "realistic skin" / "red camera"。
        if re.fullmatch(r"[a-z0-9._-]+", unit):
            return bool(re.search(rf"(?<![a-z0-9]){re.escape(unit)}(?![a-z0-9])", term_folded))
        return unit in term_folded

    exempt = {
        term
        for term in hits
        if style_source
        and (
            _contains_positive_claim(style_source, term, ignore_case=True)
            or any(_unit_exempts_term(unit, term.casefold()) for unit in folded_units)
        )
    }
    violations = [term for term in hits if term.casefold() not in {e.casefold() for e in exempt}]
    if violations:
        diagnostics.append(
            {
                "level": "blocking",
                "code": "visual_conflict_forbidden_term",
                "message": f"提示词含与项目画风冲突的写实化/电影化词汇：{', '.join(violations)}",
                "path": path,
                "details": {"terms": violations, "exempt_in_style": sorted(exempt)},
            }
        )

    for first, second in _conflict_hits(content, style_source):
        diagnostics.append(
            {
                "level": "warning",
                "code": "visual_conflict_semantic",
                "message": f"提示词同时出现同级语义冲突：「{first}」与「{second}」",
                "path": path,
                "details": {"terms": [first, second]},
            }
        )

    # 画风禁用电影级辉光时，正文出现发光词会被生成模型理解为 bloom/glow，
    # 与负向约束直接冲突：提示改为「高亮逆光区域 / 明亮背景」等中性描述。
    if _style_disables_glow(style_source, style):
        glow_hits: list[str] = []
        for term in _GLOW_TERMS:
            if term == "bloom":
                for match in _BLOOM_BOUNDARY_RE.finditer(content):
                    if not _is_negated(content, match.start(), match.end()):
                        if term not in glow_hits:
                            glow_hits.append(term)
                continue
            start = 0
            while True:
                index = content.find(term, start)
                if index < 0:
                    break
                if not _is_negated(content, index, index + len(term)):
                    if term not in glow_hits:
                        glow_hits.append(term)
                start = index + len(term)
        if glow_hits:
            diagnostics.append(
                {
                    "level": "warning",
                    "code": "visual_conflict_glow",
                    "message": (
                        f"画风禁用电影级辉光，但正文出现发光词：{'、'.join(glow_hits)}，"
                        "请改为「高亮逆光区域 / 明亮背景」等中性描述"
                    ),
                    "path": path,
                    "details": {"terms": glow_hits},
                }
            )
    return diagnostics


def validate_visual_prompt_lenient(
    prompt: str,
    *,
    style: Any = None,
    path: str = "prompt",
) -> list[dict[str, Any]]:
    """旧链路只读暴露：全部降级为 warning，不阻断既有流程。"""
    return [
        {**item, "level": "warning"}
        for item in validate_visual_prompt(prompt, style=style, path=path)
    ]


def is_visual_validator_code(code: str) -> bool:
    return code in _VALIDATOR_DIAGNOSTIC_CODES


__all__ = [
    "ANIMATION_CADENCE_LOCK_TEXT",
    "ANIMATION_CADENCE_LOCK_TEXT_2D_CINEMATIC",
    "ANIMATION_CADENCE_LOCK_TEXT_3D",
    "ANIMATION_CADENCE_LOCK_TEXT_PHOTOREAL",
    "ANIMATION_CADENCE_LOCK_TEXT_UNKNOWN",
    "DYNAMIC_REALISM_NEGATIVE_RULES",
    "FORBIDDEN_CJK_TERMS",
    "FORBIDDEN_LATIN_TERMS",
    "MOTION_STYLE_LOCK_TEXT",
    "MOTION_STYLE_LOCK_TEXT_3D",
    "MOTION_STYLE_LOCK_TEXT_PHOTOREAL",
    "MOTION_STYLE_LOCK_TEXT_UNKNOWN",
    "animation_cadence_lock_for",
    "dynamic_negative_rules_for",
    "is_visual_validator_code",
    "motion_style_lock_for",
    "style_medium_of",
    "validate_visual_prompt",
    "validate_visual_prompt_lenient",
]

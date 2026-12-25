"""分镜人物/道具可见性判定与镜内单一真相源收口。

核心原则：
1. `character_names` 只登记本镜实际需要绘制（出镜）的人物；
2. 已离场/不可见/没入远方/画外/屏幕文字/仅被提及/所有格物件归属角色
   一律归入 `off_screen_characters`，绝不倒灌进 `character_names`；
3. `positions` / `expressions` 与 `action` / `start_state` 是入画主证据，
   `end_state` 中的离场描写不得反向把已离场人物塞回本镜出镜列表。
"""

from __future__ import annotations

import re
from typing import Any

from app.services.asset_matching import normalize_label

PRIMARY_VISUAL_FIELDS = ("start_state", "action", "frame_description")
VISUAL_FIELDS = ("start_state", "action", "end_state", "frame_description")

# 位置/站位描述本身即声明角色不在画面中（如 {"character": "顾珩", "position": "画外"}）
_OFFSCREEN_POSITION_RE = re.compile(
    r"(?:画外|场外|不在画面|未入画|不出镜|不可见|已离场|已离开|已消失|无此人|仅声音|仅文字)"
)

# 角色名之后出现“已离场 / 已没入……不可见 / 彻底消失”等状态结果（允许中间带身影/背影等修饰）
_DEPARTED_OR_INVISIBLE_AFTER_RE = re.compile(
    r"^(?:的?(?:青色|白色|黑色|红色|蓝色|灰色|模糊|远去|渐远|纤细|修长|高大|单薄)?"
    r"(?:身影|背影|身形|人影|轮廓|衣角|剑光|遁光))?"
    r"[^，。！？；]{0,16}"
    r"(?:"
    r"(?:已经|早已|彻底|完全|逐渐|慢慢|最终|已|仍)?(?:不在|未在|没有进入|未进入|未|不)"
    r"(?:画面|入画|出镜|出现|可见|在场|见踪影|见人影)"
    r"|(?:已经|早已|彻底|完全|已)(?:离场|离开|离去|退场|消失|消散|隐没|隐入|没入|远去|不见|失去踪影)"
    r"|(?:没入|隐没在?|隐入|消失在?|消散在?|融没在?|遁入)[^，。！？；]{0,12}(?:深处|尽头|不可见|不见|之中|中)"
    r"|(?:已经|仍然|依然|已|仍)?(?:留在|位于|处于|在)?画外"
    r")"
)

# 角色名之前出现明确缺席/离场/不见前缀
_ABSENT_BEFORE_RE = re.compile(
    r"(?:没有|不见|未见|不见了|看不到|看不见|不显示|排除|无|空无|早已没了|已无)"
    r"(?:任何|那把|这把|那位|这位|半点)?$"
)

# 所有格指向物品/声音/遗留痕迹而非角色本人入画（如「林风的玉佩」「林风的声音」「林风留下的信」）
_POSSESSIVE_NON_BODY_AFTER_RE = re.compile(
    r"^(?:"
    r"的(?:名字|姓名|昵称|称呼|署名|文字|消息|发言|聊天记录|发来的消息"
    r"|声音|嗓音|回音|回声|脚步声|话音|笑声|叹息声|语气|口吻|呼吸声|呼喊声"
    r"|玉佩|佩剑|长剑|短剑|剑穗|法宝|灵石|丹药|符箓|令牌|卷轴|玉简|储物袋"
    r"|信件|信封|密信|纸条|字迹|笔记|日记|合同|方案|图纸|病历|档案|文件|账本|遗嘱"
    r"|手机|电脑|录音笔|怀表|手表|匕首|手枪|武器|刀|枪|弓|扇"
    r"|外套|大衣|披风|斗篷|发簪|发带|手帕|钥匙|戒指|项链|耳钉|背包|手提箱|行李"
    r"|东西|遗物|物件|道具|工牌|名片|照片|画像|印记|留痕|气息|残息"
    r"|群聊|短信|微信|文字消息|聊天消息)"
    r"|(?:留下|遗留|遗落|寄来|送来|赠予|送给|写下|发出|传来|所赠|所留)的"
    r")"
)

# 道具已离开画面/不再被持有或已毁坏（用于避免道具幽灵回填）
_PROP_GONE_AFTER_RE = re.compile(
    r"^[^，。！？；]{0,12}(?:"
    r"(?:已|已经|早已)?(?:被烧毁|烧成灰|化为灰烬|彻底消失|碎裂消散|沉入|坠入|遗失|不见)"
    r"|(?:不再|没有|未)(?:在手|持有|出现|可见)"
    r")"
)

# 仅以画外/远程/转述声音或屏幕文本形式出现
_REMOTE_DELIVERY_AFTER_RE = re.compile(
    r"^(?:(?:发来|发出|发送)(?:了|过)?(?:一条|一则)?"
    r"(?:群聊|群里|群组|聊天|短信|邮件|文字?消息|消息|答复|通知)"
    r"|回复(?:了|过)?(?:一条|一则)?(?:群聊|聊天|短信|邮件|文字?消息|消息|答复|私信)"
    r"|(?:在|通过)(?:群聊|群里|群组|聊天中?)(?:回复|发送|发言|留言|发布))"
)


def is_offscreen_position(position: str) -> bool:
    """判断站位文本本身是否声明该角色在画外/已离场。"""
    return bool(_OFFSCREEN_POSITION_RE.search(normalize_label(position)))


def _non_overlapping_label_matches(
    clause: str,
    labels: set[str],
) -> list[tuple[str, int, int]]:
    candidates = sorted(
        (
            (match.start(), match.end(), normalize_label(label))
            for label in labels
            if normalize_label(label)
            for match in re.finditer(re.escape(normalize_label(label)), clause)
        ),
        key=lambda item: (item[0], -(item[1] - item[0]), item[2]),
    )
    accepted: list[tuple[str, int, int]] = []
    for start, end, label in candidates:
        if any(start < prior_end and end > prior_start for _, prior_start, prior_end in accepted):
            continue
        accepted.append((label, start, end))
    return accepted


def is_visible_mention(
    clause: str,
    start: int,
    end: int,
    *,
    character: bool = False,
) -> bool:
    """判断文本分句中命中的实体是否构成“本镜画内真实可见”。

    文字姓名、画外声音、被谈论/回忆的对象、所有格物品归属、以及已离场/没入不可见状态
    均不作为人物入画证据。
    """
    before, after = clause[:start], clause[end:]
    if _ABSENT_BEFORE_RE.search(before):
        return False
    if re.search(
        r"(?:想起|提到|谈起|回忆起|思念|想念|念及|想起曾|脑海里浮现)[^，。]{0,8}$",
        before,
    ):
        return False
    if _DEPARTED_OR_INVISIBLE_AFTER_RE.search(after):
        return False
    if re.search(r"画外(?:的)?[^，。]{0,8}$", before):
        return False
    if not character:
        if _PROP_GONE_AFTER_RE.search(after):
            return False
        return True
    if _POSSESSIVE_NON_BODY_AFTER_RE.search(after):
        return False
    if re.search(r"(?:念出|读出|说出|喊出|叫出|提及|谈到|说起|称呼|喊着)[^，。]{0,10}$", before):
        return False
    if _REMOTE_DELIVERY_AFTER_RE.search(after):
        return False
    # 转述性认知动词（知道/听说/得知/收到...要求/指示/通知）不代表对方在场
    if re.search(
        r"(?:知道|听说|得知|记得|以为|传达|转达|转述|接到|收到)[^，。]{0,12}$",
        before,
    ) and re.search(r"^(?:要求|通知|指示|下令|交代|叮嘱|让|派)", after):
        return False
    # 清晰的人像仍需要角色参考图；屏幕上的姓名或消息不需要（已排除上方远程消息）。
    if re.search(r"(?:视频(?:通话|画面)|照片|肖像|合影)[^，。]{0,12}$", before):
        return True
    # 角色正在看屏幕/消息的定语结构（「盯着手机屏幕的林深」）仍为真实入画角色。
    looking_at_screen = bool(
        re.search(
            r"(?:盯着|看着|望着|注视着|扫视着|瞥见|看完|读完|听完)[^，。]{0,16}"
            r"(?:屏幕|显示屏|手机|聊天记录|群聊|短信|消息|信件)的$",
            before,
        )
    )
    if not looking_at_screen and re.search(
        r"(?:群聊|聊天记录|通讯录|联系人|发件人|发送者|消息|短信|昵称|屏幕|显示屏)"
        r"[^，。]{0,18}$",
        before,
    ):
        return False
    return True


def reconcile_visible_characters(
    shot: dict[str, Any],
    aliases: dict[str, set[str]] | None = None,
) -> set[str]:
    """统一收口单镜的入画角色与画外/离场角色，消除镜内三元组自相矛盾。

    收口规则（单一真相源）：
    1. 显式声明在 `off_screen_characters` 中的角色，一律视为本镜非入画角色；
    2. `positions` 中标为「画外/已离场/不可见」的条目被剥离并归入画外角色；
    3. 仅以画外/离场/不可见/所有格/间接提及形式出现的角色被剥离；
    4. 若本镜已有明确在画 `positions`，对既不在 `positions`/`expressions`、
       又在 `action`/`start_state`/`frame_description` 中无可见提及的角色
       （常见于 `end_state` 离场尾句或误抄场景全员名单）自动剥离；
    5. 不仅凭 `end_state` 凭空把角色塞进 `character_names`。
    """
    aliases = {name: set(labels) | {name} for name, labels in (aliases or {}).items()}
    names = list(shot.get("character_names") or [])
    explicit_offscreen_raw = list(shot.get("off_screen_characters") or [])
    speakers = [
        item.get("speaker", "")
        for item in shot.get("dialogue") or []
        if isinstance(item, dict)
    ]

    # 先区分有效在画站位与显式画外站位
    raw_positions = [
        item for item in shot.get("positions") or [] if isinstance(item, dict)
    ]
    raw_expressions = [
        item for item in shot.get("expressions") or [] if isinstance(item, dict)
    ]
    valid_positioned_raw: list[str] = []
    offscreen_positioned_raw: list[str] = []
    for item in raw_positions:
        char = str(item.get("character") or "").strip()
        if not char:
            continue
        if is_offscreen_position(str(item.get("position") or "")):
            offscreen_positioned_raw.append(char)
        else:
            valid_positioned_raw.append(char)
    expression_chars_raw = [
        str(item.get("character") or "").strip()
        for item in raw_expressions
        if str(item.get("character") or "").strip()
    ]

    known_labels: dict[str, set[str]] = {}
    for name, labels in aliases.items():
        for label in labels:
            normalized = normalize_label(label)
            if normalized:
                known_labels.setdefault(normalized, set()).add(name)
    for name in [
        *names,
        *explicit_offscreen_raw,
        *speakers,
        *valid_positioned_raw,
        *offscreen_positioned_raw,
        *expression_chars_raw,
    ]:
        normalized = normalize_label(name)
        if name and normalized not in known_labels:
            aliases.setdefault(name, {name})
            known_labels.setdefault(normalized, set()).add(name)

    def _canonical(label: str) -> str:
        normalized = normalize_label(label)
        owners = known_labels.get(normalized)
        if owners and len(owners) == 1:
            return next(iter(owners))
        return label

    canonical_speakers = {_canonical(item) for item in speakers if item}
    canonical_valid_positioned = {_canonical(item) for item in valid_positioned_raw if item}
    canonical_expressions = {_canonical(item) for item in expression_chars_raw if item}
    canonical_offscreen_positioned = {
        _canonical(item) for item in offscreen_positioned_raw if item
    }
    canonical_explicit_offscreen = {
        _canonical(item) for item in explicit_offscreen_raw if item
    }
    canonical_staged = canonical_valid_positioned | canonical_expressions

    text = "；".join(str(shot.get(field) or "") for field in VISUAL_FIELDS)
    delivery = bool(
        re.search(
            r"画外音|画外声|电话那头|电话另一端|群聊|短信|屏幕.*(?:消息|文字)",
            text,
        )
    )

    primary_visible: set[str] = set()
    end_visible: set[str] = set()
    indirect_by_name: set[str] = set()
    all_labels = set(known_labels)

    for field in VISUAL_FIELDS:
        for clause in re.split(r"[，,。！？；;\n]+", str(shot.get(field) or "")):
            clause = normalize_label(clause)
            if not clause:
                continue
            for label, start, end in _non_overlapping_label_matches(clause, all_labels):
                owners = known_labels[label]
                if len(owners) != 1:
                    continue
                name = next(iter(owners))
                if is_visible_mention(clause, start, end, character=True):
                    if field in PRIMARY_VISUAL_FIELDS:
                        primary_visible.add(name)
                    else:
                        end_visible.add(name)
                else:
                    indirect_by_name.add(name)

    removed: set[str] = set()
    visible_names: list[str] = []
    offscreen_canonical: list[str] = list(
        dict.fromkeys(
            _canonical(item)
            for item in [*explicit_offscreen_raw, *offscreen_positioned_raw]
            if item
        )
    )

    has_explicit_staging = bool(canonical_valid_positioned)
    for name, labels in aliases.items():
        is_explicit_off = name in canonical_explicit_offscreen
        is_off_pos = name in canonical_offscreen_positioned
        in_primary = name in primary_visible
        in_end = name in end_visible
        indirect = name in indirect_by_name
        in_staged = name in canonical_staged

        # 显式标为画外/离场，或站位明确为画外且主画面无可见动作
        if is_explicit_off or (is_off_pos and not in_primary):
            removed.update(labels)
            if name not in offscreen_canonical:
                offscreen_canonical.append(name)
            continue

        # 主视觉和收尾视觉均无可见提及，且存在间接/离场证据或远程对白交付
        if not in_primary and not in_end and (
            indirect
            or (delivery and name in canonical_speakers and not in_staged)
        ):
            removed.update(labels)
            if name not in offscreen_canonical:
                offscreen_canonical.append(name)
            continue

        # 镜内一致性不变量：本镜已列出在画站位，但某角色既不在站位/表情中，
        # 也不在 action/start_state/frame_description 中可见（例如只在 end_state 提及）
        if has_explicit_staging and not in_staged and not in_primary:
            if name in {_canonical(n) for n in names} or indirect or in_end:
                removed.update(labels)
                if name not in offscreen_canonical:
                    offscreen_canonical.append(name)
                continue

        # 只有主视觉字段明确可见的人物才主动补入 visible_names；
        # 禁止仅凭 end_state（尤其是离场尾句）凭空补入人物。
        if in_primary:
            visible_names.append(name)

    normalized_removed = {normalize_label(name) for name in removed}
    shot["character_names"] = list(
        dict.fromkeys(
            _canonical(name)
            for name in [*names, *valid_positioned_raw, *expression_chars_raw, *visible_names]
            if name
            and normalize_label(name) not in normalized_removed
            and normalize_label(_canonical(name)) not in normalized_removed
        )
    )
    retained_norm = {normalize_label(name) for name in shot["character_names"]}
    shot["off_screen_characters"] = [
        name
        for name in dict.fromkeys(offscreen_canonical)
        if name and normalize_label(name) not in retained_norm
    ]
    shot["positions"] = [
        item
        for item in raw_positions
        if not is_offscreen_position(str(item.get("position") or ""))
        and normalize_label(str(item.get("character") or "")) not in normalized_removed
        and normalize_label(_canonical(str(item.get("character") or ""))) not in normalized_removed
    ]
    shot["expressions"] = [
        item
        for item in raw_expressions
        if normalize_label(str(item.get("character") or "")) not in normalized_removed
        and normalize_label(_canonical(str(item.get("character") or ""))) not in normalized_removed
    ]
    shot["missing_assets"] = [
        item
        for item in shot.get("missing_assets") or []
        if not isinstance(item, dict)
        or item.get("asset_type") != "character"
        or (
            normalize_label(str(item.get("suggested_name") or "")) not in normalized_removed
            and normalize_label(_canonical(str(item.get("suggested_name") or "")))
            not in normalized_removed
        )
    ]
    return removed

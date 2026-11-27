import re
from typing import Any

from app.services.asset_matching import normalize_label

VISUAL_FIELDS = ("start_state", "action", "end_state", "frame_description")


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
    """文字姓名、画外声音和被谈论的对象不作为人物入画证据。"""
    before, after = clause[:start], clause[end:]
    if re.search(r"(?:没有|不见|未见|不显示|排除|无)(?:任何|那把|这把|那位|这位)?$", before):
        return False
    if re.search(r"(?:想起|提到|谈起|回忆起|思念|想念|念及)[^，。]{0,8}$", before):
        return False
    if re.search(
        r"^(?:已经|仍然|依然|已|仍)?(?:不在|未在|没有进入|未进入|未|不)"
        r"(?:画面|入画|出镜|出现|可见)",
        after,
    ):
        return False
    if re.search(r"^(?:已经|仍然|依然|已|仍)?(?:留在|位于|处于|在)?画外", after):
        return False
    if re.search(r"画外(?:的)?[^，。]{0,8}$", before):
        return False
    if not character:
        return True
    if re.search(r"^(?:的)?(?:名字|姓名|昵称|称呼|署名|文字|消息|发言|聊天记录|发来的消息)", after):
        return False
    if re.search(r"(?:念出|读出|说出|喊出|叫出|提及|谈到|说起|称呼|喊着)[^，。]{0,10}$", before):
        return False
    # 清晰的人像仍需要角色参考图；屏幕上的姓名或消息不需要。
    if re.search(r"(?:视频(?:通话|画面)|照片|肖像|合影)[^，。]{0,12}$", before):
        return True
    if re.search(
        r"(?:群聊|聊天记录|通讯录|联系人|发件人|发送者|消息|短信|昵称|屏幕|显示屏)"
        r"[^，。]{0,18}$",
        before,
    ):
        return False
    if re.search(r"^(?:的)?(?:群聊|短信|微信|文字消息|聊天消息)", after):
        return False
    if re.search(
        r"^(?:(?:发来|发出|发送|回复|要求|通知|指示)(?:了|过)?(?:一条|一则)?"
        r"(?:群聊|群里|群组|聊天|短信|邮件|消息|答复|要求|通知)?|"
        r"(?:在|通过)(?:群聊|群里|群组|聊天中?)(?:回复|发送|发言|留言|发布))",
        after,
    ):
        return False
    return True


def reconcile_visible_characters(
    shot: dict[str, Any],
    aliases: dict[str, set[str]] | None = None,
) -> set[str]:
    """只清理有明确间接提及证据的角色，保留声音、对白和屏幕内容。"""
    aliases = {name: set(labels) | {name} for name, labels in (aliases or {}).items()}
    names = list(shot.get("character_names") or [])
    speakers = [item.get("speaker", "") for item in shot.get("dialogue") or []]
    positioned = [
        item.get("character", "")
        for field in ("positions", "expressions")
        for item in shot.get(field) or []
    ]
    known_labels: dict[str, set[str]] = {}
    for name, labels in aliases.items():
        for label in labels:
            normalized = normalize_label(label)
            if normalized:
                known_labels.setdefault(normalized, set()).add(name)
    for name in [*names, *speakers, *positioned]:
        normalized = normalize_label(name)
        if name and normalized not in known_labels:
            aliases.setdefault(name, {name})
            known_labels.setdefault(normalized, set()).add(name)
    removed: set[str] = set()
    visible_names: list[str] = []
    text = "；".join(str(shot.get(field) or "") for field in VISUAL_FIELDS)
    delivery = bool(
        re.search(
            r"画外音|画外声|电话那头|电话另一端|群聊|短信|屏幕.*(?:消息|文字)",
            text,
        )
    )
    visible_by_name: set[str] = set()
    indirect_by_name: set[str] = set()
    all_labels = set(known_labels)
    for field in VISUAL_FIELDS:
        for clause in re.split(r"[，,。！？；;\n]+", str(shot.get(field) or "")):
            clause = normalize_label(clause)
            for label, start, end in _non_overlapping_label_matches(clause, all_labels):
                owners = known_labels[label]
                if len(owners) != 1:
                    continue
                name = next(iter(owners))
                target = visible_by_name if is_visible_mention(
                    clause, start, end, character=True
                ) else indirect_by_name
                target.add(name)

    for name, labels in aliases.items():
        visible = name in visible_by_name
        indirect = name in indirect_by_name
        if not visible and (indirect or (delivery and name in speakers and name not in positioned)):
            removed.update(labels)
        if visible:
            visible_names.append(name)
    normalized_removed = {normalize_label(name) for name in removed}
    shot["character_names"] = list(
        dict.fromkeys(
            name
            for name in [*names, *positioned, *visible_names]
            if name and normalize_label(name) not in normalized_removed
        )
    )
    for field in ("positions", "expressions"):
        shot[field] = [
            item
            for item in shot.get(field) or []
            if normalize_label(item.get("character", "")) not in normalized_removed
        ]
    shot["missing_assets"] = [
        item
        for item in shot.get("missing_assets") or []
        if item.get("asset_type") != "character"
        or normalize_label(item.get("suggested_name", "")) not in normalized_removed
    ]
    return removed

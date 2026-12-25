from __future__ import annotations

import re

from app.services.prop_utils import normalize_prop_name


def normalize_label(value: str) -> str:
    """素材名归一化：删除所有非字母数字字符并转小写。"""
    return re.sub(r"[\W_]+", "", str(value or "").casefold())


def scene_bracket_equivalent(left: str, right: str) -> bool:
    """仅归一化括号等标点，括号内的房间、楼层和空间信息必须参与匹配。"""
    left_base = normalize_label(left)
    right_base = normalize_label(right)
    return bool(left_base) and left_base == right_base


def names_match(left: str, right: str, asset_type: str | None = None) -> bool:
    """绑定口径的名称等价判定：素材审计与分镜绑定必须共用这一套规则。

    只接受确定性等价：完全相同、标点归一化后相同；物品额外兼容
    数量前缀（「一把青铜古剑」）与单侧归属前缀（「顾珩的马克杯」↔「马克杯」）。

    严禁子串包含与后缀匹配：「苏棠公寓客厅」与「苏棠公寓」是两个不同的视觉空间，
    一旦在审计侧判为等价、在绑定侧判为不等价，就会出现「素材审计通过、分镜绑定
    失败」的割裂。需要跨名合并的场合由 `AssetService._asset_name_matches`
    （建档去重，会同步登记别名）负责，不在绑定口径里放宽。
    """
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text or not right_text:
        return False
    if left_text == right_text:
        return True
    left_norm = normalize_label(left_text)
    right_norm = normalize_label(right_text)
    if not left_norm or not right_norm:
        return False
    if left_norm == right_norm:
        return True
    if asset_type != "prop":
        return False
    left_clean = normalize_label(normalize_prop_name(left_text))
    right_clean = normalize_label(normalize_prop_name(right_text))
    if left_clean and right_clean and left_clean == right_clean:
        return True
    # 双侧同时去「的」：「顾珩的马克杯」与「顾珩马克杯」等价，
    # 但「张三的命灯」与「李四的命灯」仍不等价（归属人不同）。
    left_no_de = left_clean.replace("的", "")
    right_no_de = right_clean.replace("的", "")
    if left_no_de and left_no_de == right_no_de:
        return True
    # 仅单侧带归属前缀时剥离本体比较，避免两个不同归属者的同类物品被误合并
    if "的" in left_text and "的" not in right_text:
        left_tail = normalize_label(normalize_prop_name(left_text.split("的")[-1]))
        if left_tail and right_clean and left_tail == right_clean:
            return True
    elif "的" in right_text and "的" not in left_text:
        right_tail = normalize_label(normalize_prop_name(right_text.split("的")[-1]))
        if right_tail and left_clean and right_tail == left_clean:
            return True
    return False

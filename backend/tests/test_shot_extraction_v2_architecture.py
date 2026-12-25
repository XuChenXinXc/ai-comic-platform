"""分镜提取四层正交重构专项回归测试。

覆盖：
1. 离场/不可见/所有格物件/画外站位的可见性判定与单一真相源收口；
2. ShotOutput / ShotStagingItem Schema 级 on-screen 与 off-screen 严格互斥；
3. 两步解耦流水线（Stage 1 剧情节拍拆镜 → Stage 2 画面调度绑定）；
4. 复核外科手术式单镜 Patch（不推倒整场重生成，且不回灌已删角色）与 missing 回退；
5. 超长旁白延续拆镜自动剥离已离场角色；
6. MockTextProvider 端到端两步提取闭环。
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest
from test_extraction_integrity import _confirm, _run, _scene, _shot

from app.schemas import (
    ShotBeatPlanOutput,
    ShotOutput,
    ShotReviewPatchOutput,
    ShotStagingItem,
    ShotStagingOutput,
    StoryReviewFinding,
    StoryReviewOutput,
)
from app.services.shot_service import ShotService
from app.services.shot_visibility import is_visible_mention, reconcile_visible_characters


@pytest.mark.parametrize(
    ("text", "label", "expected"),
    [
        # 用户现场原句与各类离场/不可见变形
        ("林风的青色身影已没入云海深处不可见", "林风", False),
        ("林风的背影彻底消失在雾中", "林风", False),
        ("林风早已离开院落", "林风", False),
        ("林风的身影已隐没在夜色尽头", "林风", False),
        ("画面中已无林风踪影", "林风", False),
        # 所有格物品/声音不等于人物入画
        ("苏月低头摩挲着林风的玉佩", "林风", False),
        ("桌上放着林风留下的信封", "林风", False),
        ("林风的声音从门外传来", "林风", False),
        # 真实正在画面内表演/伫立仍判为可见
        ("林风转身步入云海", "林风", True),
        ("林风的青色身影伫立在云海边缘", "林风", True),
        ("林风抬手按住剑柄望向苏月", "林风", True),
    ],
)
def test_visibility_distinguishes_departed_possessive_from_on_screen_action(
    text: str,
    label: str,
    expected: bool,
) -> None:
    start = text.index(label)
    assert is_visible_mention(text, start, start + len(label), character=True) is expected


def test_departed_character_in_end_state_is_not_injected_into_character_names(
    extraction_chain_services: dict[str, Any],
) -> None:
    """复现 shot:15 事故：end_state 写「林风的青色身影已没入云海深处不可见」，
    后端不得把林风塞回 character_names，且模型误写时自动移入 off_screen_characters。
    """
    s = extraction_chain_services
    suyue = s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "苏月"})
    linfeng = s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "林风"})
    lookup = s["shots"]._asset_lookup(s["project"]["id"])

    # 场景 A：模型本身已正确留空林风，验证后端同步绝不反向污染
    clean_shot = _shot(
        shot_no=15,
        character_names=["苏月"],
        positions=[{"character": "苏月", "position": "画面中央偏右，抬头望向夜空"}],
        expressions=[{"character": "苏月", "expression": "凝神目送"}],
        start_state="苏月独立崖边，夜风拂动衣袂。",
        action="苏月仰望满天星光，轻抚袖口久久未动。",
        end_state="苏月独自站在星光下，林风的青色身影已没入云海深处不可见。",
    )
    s["shots"]._synchronize_named_asset_mentions([clean_shot], lookup)
    assert clean_shot["character_names"] == ["苏月"]
    assert "林风" in clean_shot["off_screen_characters"]

    # 场景 B：模型误把林风也列入 character_names，验证镜内一致性守卫自动剔除
    polluted_shot = deepcopy(clean_shot)
    polluted_shot["character_names"] = ["苏月", "林风"]
    polluted_shot["character_asset_ids"] = [suyue["id"], linfeng["id"]]
    s["shots"]._synchronize_named_asset_mentions([polluted_shot], lookup)
    assert polluted_shot["character_names"] == ["苏月"]
    assert polluted_shot["character_asset_ids"] == [suyue["id"]]
    assert "林风" in polluted_shot["off_screen_characters"]


def test_offscreen_position_and_explicit_offscreen_strip_ghost_character() -> None:
    shot_data: dict[str, Any] = {
        "character_names": ["苏月", "林风"],
        "off_screen_characters": ["林风"],
        "positions": [
            {"character": "苏月", "position": "画面中央"},
            {"character": "林风", "position": "已离场不可见"},
        ],
        "expressions": [
            {"character": "苏月", "expression": "平静"},
            {"character": "林风", "expression": "坚定"},
        ],
        "start_state": "苏月站在山崖边。",
        "action": "苏月摩挲着林风的玉佩。",
        "end_state": "苏月收起玉佩。",
        "dialogue": [],
        "missing_assets": [
            {"asset_type": "character", "suggested_name": "林风"},
        ],
    }
    reconcile_visible_characters(shot_data)
    assert shot_data["character_names"] == ["苏月"]
    assert shot_data["off_screen_characters"] == ["林风"]
    assert [p["character"] for p in shot_data["positions"]] == ["苏月"]
    assert [e["character"] for e in shot_data["expressions"]] == ["苏月"]
    assert shot_data["missing_assets"] == []


def test_shot_output_and_staging_schema_enforce_on_off_screen_exclusivity() -> None:
    checked = ShotOutput.model_validate(
        _shot(
            character_names=["苏月", "林风", "苏月"],
            off_screen_characters=["林风"],
        )
    )
    assert checked.character_names == ["苏月"]
    assert checked.off_screen_characters == ["林风"]

    staging = ShotStagingItem.model_validate(
        {
            "shot_no": 1,
            "character_names": ["苏月", "林风"],
            "off_screen_characters": ["林风"],
            "positions": [
                {"character": "苏月", "position": "居中"},
                {"character": "林风", "position": "画外"},
            ],
            "expressions": [
                {"character": "苏月", "expression": "宁静"},
                {"character": "林风", "expression": "淡然"},
            ],
            "shot_type": "远景",
            "camera_angle": "平视",
        }
    )
    assert staging.character_names == ["苏月"]
    assert staging.off_screen_characters == ["林风"]
    assert [p.character for p in staging.positions] == ["苏月"]
    assert [e.character for e in staging.expressions] == ["苏月"]


def test_staged_extraction_pipeline_decouples_beat_and_staging(
    extraction_chain_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两步解耦模式：Stage 1 产剧情骨架 → Stage 2 产调度与画内/画外绑定 → 复核一次通过。"""
    s = extraction_chain_services
    suyue = s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "苏月"})
    linfeng = s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "林风"})
    s["assets"].create(s["project"]["id"], {"asset_type": "scene", "name": "云崖"})
    _confirm(
        s,
        _scene(
            scene_no=1,
            scene_name="云崖",
            characters=["苏月", "林风"],
            action="林风转身踏入云海。苏月仰望满天星光。",
            transition_to_next="夜色渐深。",
        ),
    )

    schemas_called: list[str] = []

    class StagedProvider:
        supports_staged_extraction = True
        supports_review_patch = True

        async def generate_json(self, **values: Any):
            schema = values["schema"]
            schemas_called.append(schema.__name__)
            if schema is ShotBeatPlanOutput:
                return ShotBeatPlanOutput.model_validate(
                    {
                        "shots": [
                            {
                                "shot_no": 1,
                                "scene_no": 1,
                                "scene_name": "云崖",
                                "coverage_refs": ["S1:O01", "S1:A01"],
                                "start_state": "林风站在崖边云海前，苏月在身后相送。",
                                "action": "林风转身踏入云海。",
                                "end_state": "林风的青色身影渐行渐远没入云海。",
                                "next_hook": "苏月独自留在崖边。",
                                "transition_from_prev": "scene_change",
                                "duration_sec": 6,
                            },
                            {
                                "shot_no": 2,
                                "scene_no": 1,
                                "scene_name": "云崖",
                                "coverage_refs": ["S1:A02", "S1:T01"],
                                "start_state": "苏月独自站在崖边。",
                                "action": "苏月仰望满天星光。",
                                "end_state": "林风的青色身影已没入云海深处不可见，苏月独自伫立。",
                                "next_hook": "夜色渐深。",
                                "transition_from_prev": "same_scene_cut",
                                "duration_sec": 6,
                            },
                        ]
                    }
                )
            if schema is ShotStagingOutput:
                return ShotStagingOutput.model_validate(
                    {
                        "stagings": [
                            {
                                "shot_no": 1,
                                "character_names": ["林风", "苏月"],
                                "off_screen_characters": [],
                                "positions": [
                                    {"character": "林风", "position": "画面右侧边缘"},
                                    {"character": "苏月", "position": "画面左侧"},
                                ],
                                "expressions": [{"character": "苏月", "expression": "不舍"}],
                                "shot_type": "全景",
                                "camera_angle": "平视",
                                "camera_move": "固定",
                            },
                            {
                                "shot_no": 2,
                                "character_names": ["苏月"],
                                "off_screen_characters": ["林风"],
                                "positions": [{"character": "苏月", "position": "画面中央"}],
                                "expressions": [{"character": "苏月", "expression": "宁静"}],
                                "shot_type": "中近景",
                                "camera_angle": "轻微仰拍",
                                "camera_move": "缓慢上摇",
                            },
                        ]
                    }
                )
            if schema is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                # 验证送交复核员的第 2 镜已被干净收口，不含林风
                assert payload["items"][1]["shot"]["character_names"] == ["苏月"]
                assert payload["items"][1]["shot"]["off_screen_characters"] == ["林风"]
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=[],
                )
            raise AssertionError(f"Unexpected schema: {schema}")

    monkeypatch.setattr(
        s["shots"].providers,
        "resolve",
        lambda **_kw: (StagedProvider(), {"id": "staged-p", "params": {}}),
    )

    result = _run(s)
    assert result["count"] == 2
    assert schemas_called == ["ShotBeatPlanOutput", "ShotStagingOutput", "StoryReviewOutput"]
    saved = s["shots"].list(s["chapter"]["id"])
    assert len(saved) == 2
    assert set(saved[0]["character_ids"]) == {linfeng["id"], suyue["id"]}
    assert saved[1]["character_ids"] == [suyue["id"]]


def test_surgical_review_patch_fixes_single_shot_without_regenerating_whole_scene(
    extraction_chain_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复核指出单镜局部冲突时，优先调用 ShotReviewPatchOutput 外科修补，
    不再重跑整场生成，且修补后不会把被删角色再倒灌回来。
    """
    s = extraction_chain_services
    suyue = s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "苏月"})
    s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "林风"})
    s["assets"].create(s["project"]["id"], {"asset_type": "scene", "name": "云崖"})
    _confirm(
        s,
        _scene(
            scene_no=1,
            scene_name="云崖",
            characters=["苏月", "林风"],
            action="林风拱手告别。苏月仰望星光。",
            transition_to_next="夜色渐深。",
        ),
    )

    schemas_called: list[str] = []
    review_calls = 0

    class PatchableProvider:
        supports_staged_extraction = True
        supports_review_patch = True

        async def generate_json(self, **values: Any):
            nonlocal review_calls
            schema = values["schema"]
            schemas_called.append(schema.__name__)
            if schema is ShotBeatPlanOutput:
                return ShotBeatPlanOutput.model_validate(
                    {
                        "shots": [
                            {
                                "shot_no": 1,
                                "scene_no": 1,
                                "scene_name": "云崖",
                                "coverage_refs": ["S1:O01", "S1:A01"],
                                "start_state": "林风与苏月相对而立。",
                                "action": "林风拱手告别。",
                                "end_state": "林风放下双手转身离去。",
                                "next_hook": "苏月目送。",
                                "transition_from_prev": "scene_change",
                                "duration_sec": 6,
                            },
                            {
                                "shot_no": 2,
                                "scene_no": 1,
                                "scene_name": "云崖",
                                "coverage_refs": ["S1:A02", "S1:T01"],
                                "start_state": "苏月站在星光下。",
                                "action": "苏月仰望星光。",
                                "end_state": "苏月静立原地。",
                                "next_hook": "林风拱手告别。",  # 故意制造重复前镜动作冲突
                                "transition_from_prev": "same_scene_cut",
                                "duration_sec": 6,
                            },
                        ]
                    }
                )
            if schema is ShotStagingOutput:
                return ShotStagingOutput.model_validate(
                    {
                        "stagings": [
                            {
                                "shot_no": 1,
                                "character_names": ["林风", "苏月"],
                                "positions": [
                                    {"character": "林风", "position": "左侧"},
                                    {"character": "苏月", "position": "右侧"},
                                ],
                                "shot_type": "中景",
                                "camera_angle": "平视",
                            },
                            {
                                "shot_no": 2,
                                "character_names": ["苏月"],
                                "positions": [{"character": "苏月", "position": "中央"}],
                                "shot_type": "近景",
                                "camera_angle": "仰拍",
                            },
                        ]
                    }
                )
            if schema is StoryReviewOutput:
                review_calls += 1
                payload = json.loads(values["user_prompt"])
                refs = [item["ref"] for item in payload["items"]]
                if review_calls == 1:
                    issue = "shot:2 的 next_hook 重复了前镜已完成的林风拱手告别动作。"
                    return StoryReviewOutput(
                        checked_refs=refs,
                        issues=[issue],
                        findings=[
                            StoryReviewFinding(
                                issue=issue,
                                ref="shot:2",
                                scene_no=1,
                                kind="continuity",
                                severity="error",
                                source_quote="林风拱手告别。",
                                screenplay_quote="林风拱手告别。",
                            )
                        ],
                    )
                assert payload["items"][1]["shot"]["next_hook"] == "夜色渐深。"
                return StoryReviewOutput(checked_refs=refs, issues=[], findings=[])
            if schema is ShotReviewPatchOutput:
                return ShotReviewPatchOutput.model_validate(
                    {
                        "patches": [
                            {
                                "shot_ref": "shot:2",
                                "changed_fields": ["next_hook"],
                                "reason": "移除重复的已发生告别动作，保留真正未发生的夜色渐深承接",
                                "next_hook": "夜色渐深。",
                            }
                        ]
                    }
                )
            raise AssertionError(f"Unexpected schema: {schema}")

    monkeypatch.setattr(
        s["shots"].providers,
        "resolve",
        lambda **_kw: (PatchableProvider(), {"id": "patch-p", "params": {}}),
    )

    result = _run(s)
    assert schemas_called == [
        "ShotBeatPlanOutput",
        "ShotStagingOutput",
        "StoryReviewOutput",
        "ShotReviewPatchOutput",
        "StoryReviewOutput",
    ]
    assert schemas_called.count("ShotBeatPlanOutput") == 1
    assert any("外科补丁" in w["message"] for w in result["warnings"])
    saved = s["shots"].list(s["chapter"]["id"])
    assert saved[1]["next_hook"] == "夜色渐深。"
    assert saved[1]["character_ids"] == [suyue["id"]]


def test_narration_split_continuation_shot_drops_departed_character() -> None:
    """超长旁白拆出的延续镜以原镜 end_state 起幅，应自动剔除已离场角色。"""
    long_narration = (
        "夜风卷过云崖松影，星河低垂在无垠的群峰之上，仿佛时间在此刻静止下来。"
        "苏月独自站在石阶尽头，回想着这一年来的聚散离合，心底渐渐升起从未有过的笃定与平静。"
    )
    parts = ShotService._split_narration_shot(
        {
            "shot_no": 1,
            "scene_no": 1,
            "duration_sec": 15,
            "character_names": ["苏月", "林风"],
            "positions": [
                {"character": "苏月", "position": "左侧"},
                {"character": "林风", "position": "右侧"},
            ],
            "expressions": [{"character": "苏月", "expression": "凝视"}],
            "start_state": "林风与苏月并肩站在云崖边。",
            "action": "林风挥袖踏入云海，苏月仰望夜空。",
            "end_state": "苏月独自站在星光下，林风的青色身影已没入云海深处不可见。",
            "narration": long_narration,
            "dialogue": [],
            "coverage_refs": ["S1:A01", "S1:N01"],
            "transition_from_prev": "scene_change",
        }
    )
    assert len(parts) == 2
    assert set(parts[0]["character_names"]) == {"苏月", "林风"}
    assert parts[1]["character_names"] == ["苏月"]
    assert "林风" in parts[1]["off_screen_characters"]
    assert [p["character"] for p in parts[1]["positions"]] == ["苏月"]


def test_mock_text_provider_runs_full_staged_extraction_end_to_end(
    extraction_chain_services: dict[str, Any],
) -> None:
    """默认 MockTextProvider 完整跑通 Stage 1 + Stage 2 + 复核全链。"""
    s = extraction_chain_services
    s["assets"].create(s["project"]["id"], {"asset_type": "character", "name": "主角"})
    s["assets"].create(s["project"]["id"], {"asset_type": "scene", "name": "主要场景"})
    _confirm(
        s,
        _scene(
            scene_no=1,
            scene_name="主要场景",
            characters=["主角"],
            action="主角走入场景并观察四周。",
            dialogue=[{"speaker": "主角", "text": "就是这里。"}],
            transition_to_next="主角发现线索。",
        ),
    )
    result = _run(s)
    assert result["count"] == 1
    saved = s["shots"].list(s["chapter"]["id"])
    assert len(saved) == 1
    assert saved[0]["dialogue"] == [{"speaker": "主角", "text": "就是这里。"}]


def test_surgical_review_patch_falls_back_to_scene_regeneration_on_missing_kind(
    extraction_chain_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """当复核指出 kind=missing（遗漏关键事件需重拆镜）时，不强行 Patch 而是回退精准单场重规划。"""
    s = extraction_chain_services
    _confirm(s, _scene(action="小明取出密信。小明烧毁密信。", transition_to_next="结束本场。"))

    schemas_called: list[str] = []
    review_calls = 0

    class MissingFallbackProvider:
        supports_staged_extraction = False
        supports_review_patch = True

        async def generate_json(self, **values: Any):
            nonlocal review_calls
            schema = values["schema"]
            schemas_called.append(schema.__name__)
            if schema is StoryReviewOutput:
                review_calls += 1
                payload = json.loads(values["user_prompt"])
                refs = [item["ref"] for item in payload["items"]]
                if review_calls == 1:
                    issue = "shot:1 遗漏了动作之间的情绪停顿转折。"
                    return StoryReviewOutput(
                        checked_refs=refs,
                        issues=[issue],
                        findings=[
                            StoryReviewFinding(
                                issue=issue,
                                ref="shot:1",
                                scene_no=1,
                                kind="missing",
                                severity="error",
                                source_quote="小明取出密信。",
                                screenplay_quote="",
                            )
                        ],
                    )
                return StoryReviewOutput(checked_refs=refs, issues=[], findings=[])
            if schema is ShotReviewPatchOutput:
                raise AssertionError("kind=missing 不应触发外科补丁，必须走单场重规划")
            return schema.model_validate(
                {
                    "shots": [
                        _shot(
                            action="小明取出密信。小明烧毁密信。",
                            coverage_refs=["S1:O01", "S1:A01", "S1:A02", "S1:T01"],
                            next_hook="结束本场。",
                        )
                    ]
                }
            )

    monkeypatch.setattr(
        s["shots"].providers,
        "resolve",
        lambda **_kw: (MissingFallbackProvider(), {"id": "fallback-p", "params": {}}),
    )

    result = _run(s)
    assert result["count"] == 1
    assert "ShotReviewPatchOutput" not in schemas_called
    assert schemas_called.count("ShotExtractionOutput") == 2


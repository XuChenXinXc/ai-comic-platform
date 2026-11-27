from __future__ import annotations

import pytest

from app.db import Database
from app.services.asset_service import AssetService
from app.services.errors import ServiceError
from app.services.shot_service import ShotService
from app.services.writing_service import WritingService

LifecycleFixture = tuple[
    Database,
    WritingService,
    AssetService,
    ShotService,
    dict[str, object],
    dict[str, object],
]


@pytest.fixture
def lifecycle_services(tmp_path) -> LifecycleFixture:
    database = Database(f"sqlite:///{tmp_path / 'test_props.db'}")
    database.create_all()
    database.seed_mock_providers()
    writing_service = WritingService(database)
    asset_service = AssetService(database)
    shot_service = ShotService(database)

    project_record = {
        "name": "道具测试项目",
        "source_text": "少年手持青铜古剑，走进厨房，放下纸袋和手机，看着灶台。",
    }
    with database.engine.begin() as conn:
        from app.models.tables import chapter, project
        from app.services.utils import new_id, utc_now

        p_id = new_id("proj")
        c_id = new_id("chap")
        now = utc_now()
        conn.execute(
            project.insert().values(
                id=p_id,
                name=project_record["name"],
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            chapter.insert().values(
                id=c_id,
                project_id=p_id,
                chapter_no=1,
                title="第一章",
                source_text=project_record["source_text"],
                source_signature="sig_test",
                created_at=now,
                updated_at=now,
            )
        )

    return (
        database,
        writing_service,
        asset_service,
        shot_service,
        {"id": p_id, "name": project_record["name"]},
        {
            "id": c_id,
            "project_id": p_id,
            "source_text": project_record["source_text"],
            "source_signature": "sig_test",
        },
    )


def test_screenplay_preserves_declared_props_on_save_and_confirm(
    lifecycle_services: LifecycleFixture,
) -> None:
    """剧本保存和确认不能仅凭通用名称删除已声明的制作需求。"""
    _, writing_service, _, _, _, chapter_dict = lifecycle_services
    chapter_id = str(chapter_dict["id"])

    dirty_props = [
        "纸袋",
        "咖啡袋",
        "文件夹",
        "手机",
        "抱枕",
        "遥控器",
        "锅铲",
        "灶台",
        "门框",
        "碗筷",
        "青铜古剑",
        "染血的信封",
    ]

    screenplay_content = {
        "title": "测试剧本",
        "logline": "故事梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "厨房",
                "time_weather": "夜晚",
                "characters": ["少年"],
                "objective": "寻找线索",
                "action": "少年手持青铜古剑走入厨房，靠着门框，放下手机和纸袋。",
                "dialogue": [],
                "narration": [],
                "emotion": "警惕",
                "transition_to_next": "次日清晨离开",
                "props": dirty_props,
            }
        ],
    }

    # 保存剧本
    saved = writing_service.update_screenplay(
        chapter_id,
        {"content": screenplay_content, "status": "confirmed"},
    )

    cleaned_props = saved["content"]["scenes"][0]["props"]
    # 布局不清洗模型声明的道具；关键与否由剧情判断，不按名称删除。
    assert cleaned_props == dirty_props
    for non_prop in [
        "纸袋", "咖啡袋", "文件夹", "手机", "抱枕",
        "遥控器", "锅铲", "灶台", "门框", "碗筷",
    ]:
        assert non_prop in cleaned_props


def test_asset_audit_lifecycle_with_legacy_dirty_screenplay(
    lifecycle_services: LifecycleFixture,
) -> None:
    """存量剧本重新确认后，素材审计只核对真正的关键道具（手机/纸袋/灶台不阻断）。"""
    database, writing_service, asset_service, _, project_dict, chapter_dict = lifecycle_services
    project_id = str(project_dict["id"])
    chapter_id = str(chapter_dict["id"])

    # 模拟一个存量旧剧本，直接写库绕过保存清洗
    dirty_screenplay_content = {
        "title": "旧剧本",
        "logline": "旧梗概",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "客厅",
                "time_weather": "白天",
                "characters": ["少年"],
                "action": "少年坐在沙发上拿手机看纸袋。",
                "dialogue": [],
                "narration": [],
                "source_refs": ["P001"],
                "props": ["手机", "纸袋", "灶台", "传家信物"],
            }
        ],
    }
    with database.engine.begin() as conn:
        from app.models.tables import screenplay
        from app.services.signature_service import screenplay_signature
        from app.services.utils import json_dumps, utc_now

        conn.execute(
            screenplay.insert().values(
                chapter_id=chapter_id,
                content_json=json_dumps(dirty_screenplay_content),
                status="confirmed",
                source_signature="sig_test",
                own_signature=screenplay_signature(dirty_screenplay_content),
                revision=1,
                updated_at=utc_now(),
            )
        )

    with pytest.raises(ServiceError, match="原著剧情复核"):
        asset_service.audit_screenplay_assets(chapter_id)
    dirty_screenplay_content["scenes"][0].update({
        "objective": "寻找线索", "emotion": "警惕", "transition_to_next": "结束本场",
    })
    writing_service.update_screenplay(chapter_id, {
        "content": dirty_screenplay_content, "status": "confirmed",
    })
    # 1. 旧剧本重新确认后，进行素材审计：
    # 日常杂物与场景陈设（手机/纸袋/灶台）不参与完整性审计，只核对关键道具「传家信物」。
    audit = asset_service.audit_screenplay_assets(chapter_id)
    missing_by_type = {
        item["asset_type"]: [
            m["suggested_name"]
            for m in audit["missing_assets"]
            if m["asset_type"] == item["asset_type"]
        ]
        for item in audit["missing_assets"]
    }
    assert "prop" in missing_by_type
    assert missing_by_type["prop"] == ["传家信物"]
    assert "手机" not in missing_by_type["prop"]
    assert "纸袋" not in missing_by_type["prop"]
    assert "灶台" not in missing_by_type["prop"]

    # 2. 补齐角色、场景和关键道具
    asset_service.create(project_id, {"asset_type": "scene", "name": "客厅"})
    asset_service.create(project_id, {"asset_type": "character", "name": "少年"})
    asset_service.create(project_id, {"asset_type": "prop", "name": "传家信物"})

    # 3. 再次审计：此时素材齐全，必须完全通过（complete is True）
    audit_after = asset_service.audit_screenplay_assets(chapter_id)
    assert audit_after["complete"] is True
    assert audit_after["missing_assets"] == []


def test_shot_binding_preserves_key_props_and_ignores_non_critical(
    lifecycle_services: LifecycleFixture,
) -> None:
    """分镜提取保存时，非关键道具不进入 prop_ids，关键道具准确绑定到素材 ID。"""
    _, _, asset_service, shot_service, project_dict, chapter_dict = lifecycle_services
    project_id = str(project_dict["id"])

    asset_service.create(project_id, {"asset_type": "scene", "name": "林间空地"})
    asset_service.create(project_id, {"asset_type": "character", "name": "少年"})
    sword_asset = asset_service.create(project_id, {"asset_type": "prop", "name": "青铜古剑"})

    # 模拟分镜模型输出的分镜数据，prop_names 中混杂了关键道具和日常非关键物品
    raw_shots = [
        {
            "shot_no": 1,
            "scene_no": 1,
            "scene_name": "林间空地",
            "character_names": ["少年"],
            "prop_names": ["青铜古剑", "手机", "纸袋", "门框"],
            "duration_sec": 6,
            "start_state": "少年站立在空地中。",
            "action": "少年拔出青铜古剑，拿起手机。",
            "end_state": "少年手握青铜古剑神色凝重。",
            "next_hook": "远处传来风声。",
            "shot_type": "中景",
            "camera_angle": "平视",
            "camera_move": "固定",
            "narration": "",
            "image_prompt": "",
            "video_prompt": "",
            "negative_prompt": "",
            "frame_description": "少年手持青铜古剑直视前方。",
            "transition_from_prev": "scene_change",
        }
    ]

    saved_result = shot_service._save_extracted(
        current_chapter=chapter_dict,
        source_type="novel",
        input_data={"scope": "all"},
        extracted_shots=raw_shots,
    )

    assert saved_result["count"] == 1
    shot_item = shot_service.get(saved_result["shot_ids"][0])

    # prop_ids 中必须只包含关键道具「青铜古剑」的 ID
    assert shot_item["prop_ids"] == [sword_asset["id"]]

    # 验证没有报“分镜物品名未匹配到素材库：手机、纸袋、门框”的虚假警告
    warnings = saved_result.get("warnings", [])
    prop_warns = [w for w in warnings if "分镜物品名未匹配" in w.get("message", "")]
    assert len(prop_warns) == 0


def test_full_lifecycle_canon_consistency(
    lifecycle_services: LifecycleFixture,
) -> None:
    """全生命周期验证：小说分析确立资产基准 -> 剧本复用基准 -> 素材精准建档 -> 分镜100%绑定。"""
    database, writing_service, asset_service, shot_service, project_dict, chapter_dict = (
        lifecycle_services
    )
    project_id = str(project_dict["id"])
    chapter_id = str(chapter_dict["id"])

    # 1. 小说正文分析：确立全剧核心资产基准
    analysis_content = {
        "summary": "少年林舟在苏棠公寓客厅中找到了一把青铜古剑。",
        "genre": "奇幻",
        "time_period": "现代",
        "worldview": "都市隐秘修真",
        "main_characters": ["林舟", "苏棠"],
        "character_relations": [{"character1": "林舟", "character2": "苏棠", "relation": "盟友"}],
        "locations": ["苏棠公寓客厅"],
        "key_props": ["青铜古剑"],
        "core_conflict": "寻找古剑的下落",
        "plot_structure": {},
        "emotion_curve": [],
        "foreshadowing": [],
        "visualizable_content": ["古剑泛着幽幽冷光"],
        "hard_to_visualize": [],
        "production_risks": [],
    }
    writing_service.update_analysis(chapter_id, {"content": analysis_content})

    # 2. 剧本生成基于小说分析基准：出场角色为林舟、苏棠，场景为苏棠公寓客厅，props为青铜古剑
    screenplay_content = {
        "title": "第一场 古剑苏醒",
        "logline": "林舟在苏棠客厅发现青铜古剑",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": "苏棠公寓客厅",
                "time_weather": "夜晚",
                "characters": ["林舟", "苏棠"],
                "source_refs": ["P001"],
                "objective": "确认古剑真伪",
                "action": "林舟拔出青铜古剑，苏棠用手机记录剑身纹路。",
                "dialogue": [{"speaker": "林舟", "text": "这就是传说中的青铜古剑？"}],
                "narration": [],
                "emotion": "震撼",
                "transition_to_next": "次日清晨",
                "props": ["青铜古剑", "手机"],
            }
        ],
    }
    confirmed_screenplay = writing_service.update_screenplay(
        chapter_id,
        {"content": screenplay_content, "status": "confirmed"},
    )
    # 保存不清洗模型声明的道具：手机与古剑都被保留
    assert confirmed_screenplay["content"]["scenes"][0]["props"] == ["青铜古剑", "手机"]

    # 3. 素材库根据剧本事实建档
    char1 = asset_service.create(project_id, {"asset_type": "character", "name": "林舟"})
    char2 = asset_service.create(project_id, {"asset_type": "character", "name": "苏棠"})
    scene1 = asset_service.create(project_id, {"asset_type": "scene", "name": "苏棠公寓客厅"})
    prop1 = asset_service.create(project_id, {"asset_type": "prop", "name": "青铜古剑"})
    prop2 = asset_service.create(project_id, {"asset_type": "prop", "name": "手机"})

    # 审计验证：素材需求完全对齐，complete 必须为 True
    audit = asset_service.audit_screenplay_assets(chapter_id)
    assert audit["complete"] is True
    assert audit["missing_assets"] == []

    # 4. 分镜提取与绑定：分镜模型根据素材库输出分镜
    raw_shots = [
        {
            "shot_no": 1,
            "scene_no": 1,
            "scene_name": "苏棠公寓客厅",
            "character_names": ["林舟", "苏棠"],
            "prop_names": ["青铜古剑", "手机"],
            "duration_sec": 6,
            "start_state": "林舟与苏棠站在客厅中央。",
            "action": "林舟缓缓拔出青铜古剑。",
            "end_state": "古剑出鞘半截寒光逼人。",
            "next_hook": "苏棠上前一步观察。",
            "shot_type": "近景",
            "camera_angle": "平视",
            "camera_move": "推镜头",
            "narration": "",
            "image_prompt": "",
            "video_prompt": "",
            "negative_prompt": "",
            "frame_description": "林舟手握青铜古剑，剑身寒芒闪烁，苏棠立于身侧。",
            "transition_from_prev": "scene_change",
        }
    ]
    saved_result = shot_service._save_extracted(
        current_chapter=chapter_dict,
        source_type="screenplay",
        input_data={"scope": "all", "expected_source_signature": audit["screenplay_signature"]},
        extracted_shots=raw_shots,
    )
    assert saved_result["count"] == 1
    shot_data = shot_service.get(saved_result["shot_ids"][0])

    # 验证资产绑定 100% 精确一致
    assert shot_data["scene_asset_id"] == scene1["id"]
    assert set(shot_data["character_ids"]) == {char1["id"], char2["id"]}
    assert shot_data["prop_ids"] == [prop1["id"], prop2["id"]]
    assert len(saved_result["warnings"]) == 0


def test_continuity_preserves_current_shots_when_start_state_is_unverified(
    lifecycle_services: LifecycleFixture,
) -> None:
    """无法确定连续状态一致时明确报错，不通过修改转场标签掩盖问题。"""
    _, _, asset_service, shot_service, project_dict, chapter_dict = lifecycle_services
    project_id = str(project_dict["id"])
    _ = asset_service.create(project_id, {"asset_type": "scene", "name": "苏棠公寓客厅"})

    raw_shots = [
        {
            "shot_no": 1,
            "scene_no": 1,
            "scene_name": "苏棠公寓客厅",
            "start_state": "顾工站在门口。",
            "action": "顾工双手插在工装裤口袋，看着苏棠。",
            "end_state": "顾工双手插在工装裤口袋站在门边看着苏棠。",
            "duration_sec": 5,
            "shot_type": "中景",
            "camera_angle": "平视",
            "camera_move": "固定",
            "next_hook": "顾工准备开口。",
            "narration": "",
            "image_prompt": "",
            "video_prompt": "",
            "negative_prompt": "",
            "transition_from_prev": "scene_change",
        },
        {
            "shot_no": 2,
            "scene_no": 1,
            "scene_name": "苏棠公寓客厅",
            # 模型未逐字抄写「工装裤」，轻微改写为「双手插兜」
            "start_state": "顾工双手插兜看着苏棠。",
            "action": "顾工微微点头回应。",
            "end_state": "顾工神色自若。",
            "next_hook": "苏棠递过茶杯。",
            "duration_sec": 5,
            "shot_type": "中景",
            "camera_angle": "平视",
            "camera_move": "固定",
            "narration": "",
            "image_prompt": "",
            "video_prompt": "",
            "negative_prompt": "",
            # 模型标记了 continuous
            "transition_from_prev": "continuous",
        },
    ]

    with pytest.raises(ServiceError, match="start_state 未逐字承接上一镜 end_state"):
        shot_service._validate_extracted_continuity(raw_shots, repair=True)
    assert raw_shots[1]["transition_from_prev"] == "continuous"
    assert shot_service.list(str(chapter_dict["id"])) == []


def test_scene_shot_density_preserves_distinct_camera_cuts_when_over_target(
    lifecycle_services: LifecycleFixture,
) -> None:
    """超出密度目标时不能机械合并不同机位；保留镜头并返回复核警告。"""
    _, writing_service, asset_service, shot_service, project_dict, chapter_dict = lifecycle_services
    project_id = str(project_dict["id"])
    chapter_id = str(chapter_dict["id"])

    _ = asset_service.create(project_id, {"asset_type": "scene", "name": "顾工家门口"})
    _ = asset_service.create(project_id, {"asset_type": "character", "name": "苏棠"})
    _ = asset_service.create(project_id, {"asset_type": "character", "name": "顾工"})

    # 模拟用户场次 8：50 秒设定，9 条对白
    dialogue_list = [
        {"speaker": "苏棠", "text": f"对白第{i}句内容"}
        for i in range(1, 10)
    ]
    scene_data = {
        "scene_no": 1,
        "scene_name": "顾工家门口",
        "time_weather": "夜晚",
        "characters": ["苏棠", "顾工"],
        "objective": "讨论维修事宜",
        "action": "顾工与苏棠在门边交谈。",
        "dialogue": dialogue_list,
        "narration": [],
        "emotion": "平静",
        "transition_to_next": "转身离开",
        "source_refs": ["P001"],
        "target_duration_sec": 50,
        "props": [],
    }

    writing_service.update_screenplay(
        chapter_id,
        {
            "content": {
                "title": "测试剧本",
                "logline": "梗概",
                "scenes": [scene_data],
            },
            "status": "confirmed",
        },
    )

    # 模拟模型输出了 7 个分镜（超过 50 秒允许的 6 镜上限）
    raw_shots = []
    for i in range(1, 8):
        raw_shots.append(
            {
                "shot_no": i,
                "scene_no": 1,
                "scene_name": "顾工家门口",
                "character_names": ["苏棠", "顾工"],
                "start_state": f"状态{i}",
                "action": f"动作{i}",
                "end_state": f"结束{i}",
                "duration_sec": 7,
                "shot_type": "中景" if i % 2 == 1 else "近景",
                "camera_angle": "平视",
                "camera_move": "固定",
                "transition_from_prev": "scene_change" if i == 1 else "same_scene_cut",
                # 前 6 镜各分 1 句，第 7 镜分 3 句
                "dialogue": [dialogue_list[i - 1]] if i < 7 else dialogue_list[6:],
                "coverage_refs": [f"S1:D{i:02d}"],
            }
        )

    # 相邻镜头景别不同，不能为了压缩数量强制合并
    merged_shots, merge_notes = shot_service._auto_merge_dense_shots(raw_shots, scenes=[scene_data])
    assert len(merged_shots) == 7
    assert merge_notes == []

    warnings = shot_service._validate_scene_shot_density([scene_data], merged_shots)
    assert any("已保留全部分镜" in item["message"] for item in warnings)


def _consistency_screenplay(scene_name: str, props: list[str]) -> dict:
    """最小可确认剧本：单场、单角色，用于校验素材审计与分镜绑定的口径一致性。"""
    return {
        "title": "口径一致性",
        "logline": "校验素材审计与分镜绑定使用同一套名称规则",
        "scenes": [
            {
                "scene_no": 1,
                "scene_name": scene_name,
                "time_weather": "夜晚",
                "characters": ["林舟"],
                "source_refs": ["P001"],
                "objective": "确认素材绑定",
                "action": "林舟走进屋内站定。",
                "dialogue": [{"speaker": "林舟", "text": "到了。"}],
                "narration": [],
                "emotion": "平静",
                "transition_to_next": "次日清晨离开",
                "props": props,
            }
        ],
    }


def _consistency_shot(scene_name: str, prop_names: list[str]) -> dict:
    return {
        "shot_no": 1,
        "scene_no": 1,
        "scene_name": scene_name,
        "character_names": ["林舟"],
        "prop_names": prop_names,
        "duration_sec": 6,
        "start_state": "林舟站在门口。",
        "action": "林舟走进屋内站定。",
        "end_state": "林舟在屋内站定。",
        "next_hook": "林舟抬头。",
        "shot_type": "中景",
        "camera_angle": "平视",
        "camera_move": "固定",
        "narration": "",
        "image_prompt": "",
        "video_prompt": "",
        "negative_prompt": "",
        "frame_description": "林舟走进屋内站定。",
        "transition_from_prev": "scene_change",
    }


def test_scene_audit_and_shot_binding_agree_on_coarse_name_mismatch(
    lifecycle_services: LifecycleFixture,
) -> None:
    """粗粒度场景素材不得让素材审计假通过：审计与分镜绑定必须同时判定为未覆盖。

    回归：审计侧允许子串包含、分镜侧禁止，导致「素材审计 complete=True，
    分镜保存却报未匹配到场景素材」。
    """
    _, writing_service, asset_service, shot_service, project_dict, chapter_dict = (
        lifecycle_services
    )
    project_id, chapter_id = str(project_dict["id"]), str(chapter_dict["id"])
    writing_service.update_screenplay(
        chapter_id,
        {"content": _consistency_screenplay("苏棠公寓客厅", []), "status": "confirmed"},
    )
    asset_service.create(project_id, {"asset_type": "character", "name": "林舟"})
    asset_service.create(project_id, {"asset_type": "scene", "name": "苏棠公寓"})

    audit = asset_service.audit_screenplay_assets(chapter_id)
    lookup = shot_service._asset_lookup(project_id)["scene"]

    assert audit["complete"] is False
    assert [item["suggested_name"] for item in audit["missing_assets"]] == ["苏棠公寓客厅"]
    assert shot_service._resolve_scene_asset_id(lookup, "苏棠公寓客厅") is None


def test_scene_audit_and_shot_binding_agree_on_bracket_annotation(
    lifecycle_services: LifecycleFixture,
) -> None:
    """完整括号名称已登记为别名时，审计与分镜绑定必须同时判定为已覆盖。"""
    _, writing_service, asset_service, shot_service, project_dict, chapter_dict = (
        lifecycle_services
    )
    project_id, chapter_id = str(project_dict["id"]), str(chapter_dict["id"])
    writing_service.update_screenplay(
        chapter_id,
        {
            "content": _consistency_screenplay("公司走廊（尽头落地窗）", []),
            "status": "confirmed",
        },
    )
    asset_service.create(project_id, {"asset_type": "character", "name": "林舟"})
    corridor = asset_service.create(project_id, {
        "asset_type": "scene", "name": "公司走廊",
        "profile": {"aliases": ["公司走廊（尽头落地窗）"]},
    })

    audit = asset_service.audit_screenplay_assets(chapter_id)
    lookup = shot_service._asset_lookup(project_id)["scene"]

    assert audit["complete"] is True
    assert audit["bindings"]["scene"]["公司走廊（尽头落地窗）"] == corridor["id"]
    assert shot_service._resolve_scene_asset_id(lookup, "公司走廊（尽头落地窗）") == corridor["id"]


def test_registered_prop_binds_even_when_canonical_name_is_generic_word(
    lifecycle_services: LifecycleFixture,
) -> None:
    """素材库里的关键道具即使 canonical 名是通用词，也必须绑定到分镜。

    回归：`is_critical_prop("马克杯")` 为假，导致已建档的破冰信物在分镜保存阶段
    被静默丢弃，prop_ids 为空且不产生任何警告。
    """
    _, writing_service, asset_service, shot_service, project_dict, chapter_dict = (
        lifecycle_services
    )
    project_id, chapter_id = str(project_dict["id"]), str(chapter_dict["id"])
    writing_service.update_screenplay(
        chapter_id,
        {
            "content": _consistency_screenplay("客厅", ["顾珩的马克杯"]),
            "status": "confirmed",
        },
    )
    asset_service.create(project_id, {"asset_type": "character", "name": "林舟"})
    asset_service.create(project_id, {"asset_type": "scene", "name": "客厅"})
    mug = asset_service.create(
        project_id,
        {"asset_type": "prop", "name": "马克杯", "profile": {"aliases": ["顾珩的马克杯"]}},
    )

    result = shot_service._save_extracted(
        current_chapter=chapter_dict,
        source_type="screenplay",
        input_data={"scope": "all"},
        extracted_shots=[_consistency_shot("客厅", ["马克杯"])],
    )
    shot_data = shot_service.get(result["shot_ids"][0])

    assert shot_data["prop_ids"] == [mug["id"]]
    assert result["warnings"] == []


def test_unregistered_generic_prop_name_stays_silent(
    lifecycle_services: LifecycleFixture,
) -> None:
    """未建档的普通日常物品仍不告警、不绑定，避免把「手机」这类噪声报成缺失。"""
    _, writing_service, asset_service, shot_service, project_dict, chapter_dict = (
        lifecycle_services
    )
    project_id, chapter_id = str(project_dict["id"]), str(chapter_dict["id"])
    writing_service.update_screenplay(
        chapter_id,
        {"content": _consistency_screenplay("客厅", []), "status": "confirmed"},
    )
    asset_service.create(project_id, {"asset_type": "character", "name": "林舟"})
    asset_service.create(project_id, {"asset_type": "scene", "name": "客厅"})

    result = shot_service._save_extracted(
        current_chapter=chapter_dict,
        source_type="screenplay",
        input_data={"scope": "all"},
        extracted_shots=[_consistency_shot("客厅", ["手机", "青铜古剑"])],
    )
    shot_data = shot_service.get(result["shot_ids"][0])

    assert shot_data["prop_ids"] == []
    messages = [item["message"] for item in result["warnings"]]
    # 未建档的关键道具「青铜古剑」应告警，日常「手机」不应出现在告警里
    assert any("青铜古剑" in message for message in messages)
    assert not any("手机" in message for message in messages)


def test_asset_registry_includes_new_chapter_characters_and_props(
    lifecycle_services: LifecycleFixture,
) -> None:
    """第二章新登场的角色与关键信物必须进入喂给剧本的基准清单。

    回归：清单回退只在「该类型完全为空」时生效，素材库一旦非空，
    后续章节分析里的新角色/新信物永远进不了清单，剧本只能自创名字。
    """
    _, writing_service, asset_service, _, project_dict, _ = lifecycle_services
    project_id = str(project_dict["id"])
    asset_service.create(project_id, {"asset_type": "character", "name": "林舟"})
    asset_service.create(project_id, {"asset_type": "scene", "name": "苏棠公寓客厅"})
    asset_service.create(project_id, {"asset_type": "prop", "name": "青铜古剑"})

    registry = writing_service._project_asset_registry(
        project_id,
        analysis_content={
            "main_characters": ["林舟", "陆沉"],
            # 分析里的粗粒度地点不得混进已建档的细粒度场景清单
            "locations": ["苏棠公寓", "古玩市集"],
            "key_props": ["青铜古剑", "青玉命灯", "手机"],
        },
    )

    assert [item["name"] for item in registry["character"]] == ["林舟", "陆沉"]
    assert [item["name"] for item in registry["scene"]] == ["苏棠公寓客厅"]
    # 「手机」是日常物品，不进关键道具清单
    assert [item["name"] for item in registry["prop"]] == ["青铜古剑", "青玉命灯", "手机"]

def test_ambiguous_prop_name_is_reported_instead_of_silently_dropped(
    lifecycle_services: LifecycleFixture,
) -> None:
    """同一本体的多个归属道具并存时，分镜按本体名绑定必须告警而不是静默丢弃。

    回归：「马克杯」同时命中「顾珩的马克杯」与「苏棠的马克杯」，解析返回 None，
    而 `is_critical_prop("马克杯")` 为假又把警告吞掉，用户看不到绑定丢失。
    """
    _, writing_service, asset_service, shot_service, project_dict, chapter_dict = (
        lifecycle_services
    )
    project_id, chapter_id = str(project_dict["id"]), str(chapter_dict["id"])
    writing_service.update_screenplay(
        chapter_id,
        {"content": _consistency_screenplay("客厅", []), "status": "confirmed"},
    )
    asset_service.create(project_id, {"asset_type": "character", "name": "林舟"})
    asset_service.create(project_id, {"asset_type": "scene", "name": "客厅"})
    asset_service.create(project_id, {"asset_type": "prop", "name": "顾珩的马克杯"})
    asset_service.create(project_id, {"asset_type": "prop", "name": "苏棠的马克杯"})

    result = shot_service._save_extracted(
        current_chapter=chapter_dict,
        source_type="screenplay",
        input_data={"scope": "all"},
        extracted_shots=[_consistency_shot("客厅", ["马克杯"])],
    )
    shot_data = shot_service.get(result["shot_ids"][0])
    messages = [item["message"] for item in result["warnings"]]

    assert shot_data["prop_ids"] == []
    assert any(
        "马克杯" in message and "同时匹配多个素材" in message for message in messages
    )
    assert any(
        "顾珩的马克杯" in message and "苏棠的马克杯" in message for message in messages
    )

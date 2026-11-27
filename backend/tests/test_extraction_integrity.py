from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from typing import Any

import pytest

from app.schemas import ShotOutput, StoryReviewOutput
from app.services.errors import ServiceError
from app.services.shot_service import ShotService
from app.services.utils import json_dumps


def _scene(**changes: Any) -> dict[str, Any]:
    return {
        "scene_no": 1,
        "scene_name": "旧屋",
        "time_weather": "白天，晴",
        "characters": ["小明"],
        "props": [],
        "source_refs": ["P001"],
        "objective": "销毁密信",
        "action": "小明取出密信。小明烧毁密信。",
        "dialogue": [],
        "narration": [],
        "emotion": "坚定",
        "transition_to_next": "结束本场",
        "target_duration_sec": 30,
        **changes,
    }


def _shot(**changes: Any) -> dict[str, Any]:
    return {
        "shot_no": 1,
        "scene_no": 1,
        "scene_name": "旧屋",
        "character_names": ["小明"],
        "character_asset_ids": [],
        "prop_names": [],
        "prop_asset_ids": [],
        "coverage_refs": ["S1:A01", "S1:A02"],
        "positions": [],
        "start_state": "小明站在木桌旁。",
        "action": "小明取出密信。小明烧毁密信。",
        "expressions": [],
        "dialogue": [],
        "shot_type": "中景",
        "camera_angle": "平视",
        "camera_move": "固定",
        "duration_sec": 15,
        "end_state": "密信已烧成灰烬，小明双手空空。",
        "next_hook": "结束本场",
        "transition_from_prev": "scene_change",
        **changes,
    }


def _confirm(services: dict[str, Any], scene: dict[str, Any]) -> dict[str, Any]:
    return services["writing"].update_screenplay(
        services["chapter"]["id"],
        {"content": {"title": "密信", "logline": "追查密信", "scenes": [scene]},
         "status": "confirmed"},
    )


def _provider(monkeypatch: pytest.MonkeyPatch, services: dict[str, Any], shots, during=None):
    class Provider:
        async def generate_json(self, **values: Any):
            if values["schema"].__name__ == "StoryReviewOutput":
                return values["schema"].model_validate({
                    "checked_refs": [x["ref"] for x in json.loads(values["user_prompt"])["items"]],
                    "issues": [],
                })
            if during is not None:
                during()
            return values["schema"].model_validate({"shots": deepcopy(shots)})

    monkeypatch.setattr(
        services["shots"].providers, "resolve",
        lambda **_values: (Provider(), {"params": {}}),
    )


def _sequence_provider(
    monkeypatch: pytest.MonkeyPatch,
    services: dict[str, Any],
    outputs: list[list[dict[str, Any]]],
):
    class Provider:
        def __init__(self):
            self.calls: list[str] = []

        async def generate_json(self, **values: Any):
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=[],
                )
            self.calls.append(values["user_prompt"])
            index = min(len(self.calls) - 1, len(outputs) - 1)
            return values["schema"].model_validate({"shots": deepcopy(outputs[index])})

    provider = Provider()
    monkeypatch.setattr(
        services["shots"].providers, "resolve",
        lambda **_values: (provider, {"params": {}}),
    )
    return provider


def _run(services: dict[str, Any], queued: dict[str, Any] | None = None):
    chapter_id = services["chapter"]["id"]
    queued = queued or services["shots"].queue_extract(chapter_id, {})
    return asyncio.run(services["shots"].handle_extract({
        "chapter_id": chapter_id,
        "input_json": json_dumps(queued["input_data"]),
    }))


@pytest.mark.parametrize("refs", [[], ["S1:A01", "S1:A02"]])
def test_遗漏动作_不能靠补编号或虚报覆盖通过(
    extraction_chain_services, monkeypatch, refs,
):
    services = extraction_chain_services
    _confirm(services, _scene())
    _provider(monkeypatch, services, [_shot(action="小明站在原地。", coverage_refs=refs)])

    with pytest.raises(ServiceError, match="剧情覆盖"):
        _run(services)

    assert services["shots"].list(services["chapter"]["id"]) == []


def test_缺少引用但动作完整_按实际内容补齐覆盖(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    _confirm(services, _scene())
    _provider(monkeypatch, services, [_shot(coverage_refs=[])])

    result = _run(services)
    saved = services["shots"].get(result["shot_ids"][0])

    assert result["count"] == 1
    assert saved["action"] == _scene()["action"]
    assert "S1:A01" in saved["source_ref"]
    assert "S1:A02" in saved["source_ref"]


def test_长对白拆镜_后续离场始终排在全部对白之后(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    text = "必须听完全部经过才可以离开现场。" * 5
    dialogue = [{"speaker": "小明", "text": text}]
    _confirm(services, _scene(
        action="小明讲述经过。小明说完后离开。", dialogue=dialogue, target_duration_sec=120,
    ))
    _provider(monkeypatch, services, [
        _shot(action="小明讲述经过。", dialogue=dialogue, coverage_refs=["S1:A01"],
              end_state="小明站在木桌旁。"),
        _shot(shot_no=2, action="小明说完后离开。", coverage_refs=["S1:A02"],
              transition_from_prev="same_scene_cut"),
    ])

    result = _run(services)
    saved = [services["shots"].get(i) for i in result["shot_ids"]]

    assert saved[-1]["action"] == "小明说完后离开。"
    assert all(item["action"] == "小明讲述经过。" for item in saved[:-1])
    assert "".join(line["text"] for item in saved[:-1] for line in item["dialogue"]) == text


@pytest.mark.parametrize("names", [
    ("公司电梯厅", "公司电梯轿厢"),
    ("客厅", "李家客厅"),
    ("公司大堂", "公司大堂外"),
])
def test_不同视觉空间_独立建档并绑定(extraction_chain_services, names):
    services = extraction_chain_services
    assets = services["assets"]
    ids = [assets._upsert_extracted(
        services["project"], "scene", {"name": name, "layout": name},
    ) for name in names]

    assert ids[0] != ids[1]
    lookup = services["shots"]._asset_lookup(services["project"]["id"])["scene"]
    assert [services["shots"]._resolve_asset_name(lookup, name) for name in names] == ids


def test_道具持续出镜_每镜都绑定已建档素材(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    sword = services["assets"].create(services["project"]["id"], {
        "asset_type": "prop", "name": "青铜古剑", "importance": "core",
    })
    _confirm(services, _scene(
        action="小明拔出青铜古剑。小明举起青铜古剑。", props=["青铜古剑"],
    ))
    _provider(monkeypatch, services, [
        _shot(action="小明拔出青铜古剑。", prop_names=["青铜古剑"],
              coverage_refs=["S1:A01"]),
        _shot(shot_no=2, action="小明举起青铜古剑。", prop_names=[],
              coverage_refs=["S1:A02"], transition_from_prev="same_scene_cut"),
    ])

    result = _run(services)
    saved = [services["shots"].get(i) for i in result["shot_ids"]]

    assert [item["prop_ids"] for item in saved] == [[sword["id"]], [sword["id"]]]


def test_手机承载关键录音_剧本保留且审计不硬索要日常物件(extraction_chain_services):
    """剧本保留模型声明的道具，但审计不因「手机」这类日常物件硬阻断素材提取。

    回归防护：确认剧本里混入的一般性「手机」等日常物件不应再导致素材提取死锁
    （剧本多列杂物 → 素材模型拒绝建卡 → 审计要求素材 → 阻断）。
    """
    services = extraction_chain_services
    saved = _confirm(services, _scene(
        action="小明播放手机里的唯一录音，随后砸毁手机。", props=["手机"],
    ))
    audit = services["assets"].audit_screenplay_assets(services["chapter"]["id"])

    # 剧本保存不清洗模型声明的道具（保留剧情判断）
    assert saved["content"]["scenes"][0]["props"] == ["手机"]
    # 场景「旧屋」与角色「小明」已在 fixture 建档，「手机」属日常物件不再要求素材卡
    assert audit["complete"] is True
    assert audit["missing_assets"] == []


def test_模型明确报告关键手机缺失_保留自动补建请求(extraction_chain_services):
    services = extraction_chain_services
    missing = [{"asset_type": "prop", "suggested_name": "手机", "reason": "承载唯一录音"}]

    result = services["shots"]._collect_missing_assets(
        [{"missing_assets": missing}],
        services["shots"]._asset_lookup(services["project"]["id"]),
    )

    assert [item["suggested_name"] for item in result] == ["手机"]


def test_连续镜头物证复原_阻断并保留原转场标签():
    pair = [_shot(), _shot(shot_no=2, start_state="小明手持完整密信。",
                           transition_from_prev="continuous")]

    with pytest.raises(ServiceError, match="start_state"):
        ShotService._validate_extracted_continuity(pair, repair=True)

    assert pair[1]["transition_from_prev"] == "continuous"
    assert pair[1]["start_state"] == "小明手持完整密信。"


@pytest.mark.parametrize("when", ["queued", "generating"])
def test_提取期间人工编辑_拒绝覆盖并保留修改(extraction_chain_services, monkeypatch, when):
    services = extraction_chain_services
    _confirm(services, _scene())
    _provider(monkeypatch, services, [_shot()])
    original_id = _run(services)["shot_ids"][0]
    queued = services["shots"].queue_extract(services["chapter"]["id"], {})
    manual_action = "小明保留密信，这是人工修订。"

    def edit():
        services["shots"].update(original_id, {"action": manual_action})

    if when == "queued":
        edit()
    _provider(monkeypatch, services, [_shot()], during=edit if when == "generating" else None)

    with pytest.raises(ServiceError, match="分镜.*修改|分镜.*变化"):
        _run(services, queued)

    assert services["shots"].get(original_id)["action"] == manual_action


@pytest.mark.parametrize("target", ["assets", "shots"])
def test_原文改写但段落编号未变_过期确认剧本禁止提取(extraction_chain_services, target):
    services = extraction_chain_services
    _confirm(services, _scene())
    services["chapters"].update(services["chapter"]["id"], {
        "source_text": "小明没有销毁密信，而是把密信交给警方。",
    })

    assert services["writing"].get_screenplay(services["chapter"]["id"])["is_stale"] is True
    with pytest.raises(ServiceError, match="原文.*变化|剧本.*过期"):
        services[target].queue_extract(services["chapter"]["id"], {})


def test_分镜生成期间原文修改_拒绝保存旧版本(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    _confirm(services, _scene())
    queued = services["shots"].queue_extract(services["chapter"]["id"], {})
    _provider(monkeypatch, services, [_shot()], during=lambda: services["chapters"].update(
        services["chapter"]["id"], {"source_text": "小明把密信交给警方。"},
    ))

    with pytest.raises(ServiceError, match="原文.*变化|剧本.*过期"):
        _run(services, queued)

    assert services["shots"].list(services["chapter"]["id"]) == []


def test_重提取遗漏动作_保留原分镜内容和版本(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    _confirm(services, _scene())
    _provider(monkeypatch, services, [_shot()])
    shot_id = _run(services)["shot_ids"][0]
    original = services["shots"].get(shot_id)
    _provider(monkeypatch, services, [_shot(action="小明站在原地。")])

    with pytest.raises(ServiceError, match="剧情覆盖"):
        _run(services)

    current = services["shots"].get(shot_id)
    assert (current["action"], current["revision"]) == (original["action"], original["revision"])


def test_只保留逗号前动作_按确认剧本自动补全(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    _confirm(services, _scene(action="小明取出密信，将密信烧毁。"))
    provider = _sequence_provider(
        monkeypatch,
        services,
        [[_shot(action="小明取出密信。", coverage_refs=["S1:A01"])]],
    )

    result = _run(services)

    saved = services["shots"].get(result["shot_ids"][0])
    assert saved["action"] == "小明取出密信，将密信烧毁。"
    assert len(provider.calls) == 1
    assert any(
        "已按确认剧本补全动作原文" in item["message"]
        for item in result["warnings"]
    )


@pytest.mark.parametrize("success_on_attempt", [2, 3])
def test_剧情覆盖遗漏_定向修复后成功保存(
    extraction_chain_services, monkeypatch, success_on_attempt,
):
    services = extraction_chain_services
    action = "她低声念出那个名字，喉头动了一下。"
    _confirm(services, _scene(action=action))
    bad = _shot(action="她站在窗边。", coverage_refs=["S1:A01"])
    good = _shot(action=action, coverage_refs=["S1:A01"])
    outputs = [[bad], [bad], [good]] if success_on_attempt == 3 else [[bad], [good]]
    provider = _sequence_provider(monkeypatch, services, outputs)

    result = _run(services)

    saved = services["shots"].get(result["shot_ids"][0])
    assert saved["action"] == action
    assert len(provider.calls) == success_on_attempt
    if success_on_attempt == 3:
        assert "喉头动了一下" in provider.calls[1]
        assert "喉头动了一下" in provider.calls[2]
    else:
        assert "喉头动了一下" in provider.calls[1]


def test_剧情覆盖连续遗漏_达到上限仍报错且不保存(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    action = "她低声念出那个名字，喉头动了一下。"
    _confirm(services, _scene(action=action))
    bad = _shot(action="她站在窗边。", coverage_refs=["S1:A01"])
    provider = _sequence_provider(monkeypatch, services, [[bad]])

    with pytest.raises(ServiceError, match="剧情覆盖"):
        _run(services)

    assert len(provider.calls) == 3
    assert "喉头动了一下" in provider.calls[-1]
    assert services["shots"].list(services["chapter"]["id"]) == []


def test_动作前缀后已有其他剧情_不本地补全而是定向重试(
    extraction_chain_services, monkeypatch,
):
    services = extraction_chain_services
    action = "她低声念出那个名字，喉头动了一下。"
    _confirm(services, _scene(action=action))
    bad = _shot(
        action="她低声念出那个名字，随后转身离开。",
        coverage_refs=["S1:A01"],
    )
    good = _shot(action=action, coverage_refs=["S1:A01"])
    provider = _sequence_provider(monkeypatch, services, [[bad], [good]])

    result = _run(services)

    saved = services["shots"].get(result["shot_ids"][0])
    assert saved["action"] == action
    assert len(provider.calls) == 2
    assert "喉头动了一下" in provider.calls[1]


def test_动作原句按分句拆镜_完整引用可通过(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    _confirm(services, _scene(action="小明取出密信，将密信烧毁。"))
    _provider(monkeypatch, services, [
        _shot(action="小明取出密信。", coverage_refs=["S1:A01"]),
        _shot(shot_no=2, action="将密信烧毁。", coverage_refs=["S1:A01"],
              transition_from_prev="same_scene_cut"),
    ])

    assert _run(services)["count"] == 2


def test_过密镜头合并前有状态冲突_不能通过合并隐藏(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    _confirm(services, _scene(target_duration_sec=15))
    data = [_shot(shot_no=index, duration_sec=5) for index in range(1, 6)]
    data[1].update(start_state="小明手持完整密信。", transition_from_prev="continuous")
    _provider(monkeypatch, services, data)

    with pytest.raises(ServiceError, match="start_state"):
        _run(services)

    assert services["shots"].list(services["chapter"]["id"]) == []


def _character_payload() -> dict[str, Any]:
    return {
        "characters": [{
            "name": "小明", "appearance": "黑色短发，左眉浅疤", "costume": "灰色风衣",
            "prompt": "黑色短发、左眉浅疤、灰色风衣", "negative_prompt": "身份漂移",
            "consistency_keywords": ["左眉浅疤"], "composition": "白底角色设定图",
            "importance": "core",
        }],
        "scenes": [], "props": [],
    }


@pytest.mark.parametrize("phase", ["retry", "completion"])
def test_素材补建或重试期间原文修改_禁止保存旧素材(
    extraction_chain_services, monkeypatch, phase,
):
    services = extraction_chain_services
    confirmed = _confirm(services, _scene())
    assets = services["assets"]
    for item in assets.list(services["project"]["id"], "character"):
        assets.delete(item["id"])
    calls = []

    class Provider:
        async def generate_json(self, **values):
            calls.append(values)
            if phase == "retry" and len(calls) == 1:
                return values["schema"].model_validate(
                    {"characters": [], "scenes": [], "props": []}
                )
            services["chapters"].update(services["chapter"]["id"], {
                "source_text": "小明把密信交给警方。",
            })
            return values["schema"].model_validate(_character_payload())

    monkeypatch.setattr(assets.providers, "resolve", lambda **_values: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="原文已变化"):
        if phase == "completion":
            asyncio.run(assets.complete_missing(
                services["chapter"]["id"],
                [{"asset_type": "character", "suggested_name": "小明"}],
                expected_screenplay_signature=confirmed["own_signature"],
            ))
        else:
            queued = assets.queue_extract(services["chapter"]["id"], {"asset_types": ["character"]})
            asyncio.run(assets.handle_extract({
                "chapter_id": services["chapter"]["id"],
                "input_json": json_dumps(queued["input_data"]),
            }))

    assert len(calls) == (2 if phase == "retry" else 1)
    assert assets.list(services["project"]["id"], "character") == []


def _seed_continuous_scenes(services):
    content = {"title": "密信", "logline": "追查密信", "scenes": [
        _scene(scene_no=1), _scene(scene_no=2),
    ]}
    services["writing"].update_screenplay(services["chapter"]["id"], {
        "content": content, "status": "confirmed",
    })
    data = [_shot(), _shot(
        scene_no=2, shot_no=2, start_state=_shot()["end_state"],
        transition_from_prev="continuous",
    )]
    data = [ShotOutput.model_validate(item).model_dump(mode="json") for item in data]
    return services["shots"]._save_extracted(
        services["chapter"], "screenplay", {"scope": "all"}, data,
    )["shot_ids"]


@pytest.mark.parametrize("changed_scene", [1, 2])
def test_单场重提取破坏前后边界_阻断并保留原分镜(
    extraction_chain_services, monkeypatch, changed_scene,
):
    services = extraction_chain_services
    original_ids = _seed_continuous_scenes(services)
    generated = _shot()
    if changed_scene == 1:
        generated["end_state"] = "小明手持完整密信。"
    else:
        generated.update(start_state="小明手持完整密信。", transition_from_prev="continuous")
    _provider(monkeypatch, services, [generated])
    queued = services["shots"].queue_extract(services["chapter"]["id"], {
        "scope": "scene", "scene_no": changed_scene,
    })
    before = [services["shots"].get(i)["revision"] for i in original_ids]

    with pytest.raises(ServiceError, match="start_state"):
        _run(services, queued)

    assert [services["shots"].get(i)["revision"] for i in original_ids] == before


def test_单场首镜正确承接前场_保留连续转场(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    _seed_continuous_scenes(services)
    _provider(monkeypatch, services, [_shot(
        start_state=_shot()["end_state"], transition_from_prev="continuous",
    )])
    queued = services["shots"].queue_extract(services["chapter"]["id"], {
        "scope": "scene", "scene_no": 2,
    })

    result = _run(services, queued)

    assert services["shots"].get(result["shot_ids"][0])["transition_from_prev"] == "continuous"


def test_动作包含代词与连词拆镜_角色名替换与分镜承接可通过(extraction_chain_services, monkeypatch):
    services = extraction_chain_services
    action_text = (
        "群里又弹出新消息，他胸口起伏着深吸一口气，抓起手机狠狠往沙发上一摔，"
        "然后光着脚站起身，朝厨房走去。"
    )
    _confirm(services, _scene(
        characters=["小明"],
        action=action_text,
        target_duration_sec=30,
    ))
    _provider(monkeypatch, services, [
        _shot(
            character_names=["小明"],
            action="群里又弹出新消息，小明胸口起伏着深吸一口气，抓起手机狠狠往沙发上一摔。",
            coverage_refs=["S1:A01"],
            end_state="手机摔在沙发上，小明站在原地。",
        ),
        _shot(
            shot_no=2,
            character_names=["小明"],
            action="小明光着脚站起身，朝厨房走去。",
            coverage_refs=["S1:T01"],
            start_state="手机摔在沙发上，小明站在原地。",
            end_state="小明走进厨房。",
            transition_from_prev="continuous",
        ),
    ])

    result = _run(services)
    assert result["count"] == 2
    saved = [services["shots"].get(i) for i in result["shot_ids"]]
    assert "S1:A01" in saved[0]["source_ref"]
    assert "S1:A01" in saved[1]["source_ref"]


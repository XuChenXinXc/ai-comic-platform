from __future__ import annotations

import asyncio
import json
import math
from copy import deepcopy
from typing import Any

import pytest
from media_test_helpers import _shot_create
from sqlalchemy import update
from test_extraction_integrity import _character_payload, _confirm, _provider, _run, _scene, _shot

from app.models.tables import screenplay, shot
from app.schemas import (
    ScreenplayOutput,
    ShotOutput,
    ShotQualityFixOutput,
    StoryReviewOutput,
)
from app.services.errors import ServiceError
from app.services.shot_service import ShotService
from app.services.signature_service import calculate_signature
from app.services.utils import json_dumps


def test_原著事实遗漏_独立复核拒绝确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    calls = []

    class Reviewer:
        async def generate_json(self, **values):
            calls.append(values)
            if values["schema"] is ScreenplayOutput:
                return ScreenplayOutput.model_validate({
                    "title": "密信", "logline": "追查密信",
                    "scenes": [_scene(action="小明坐在原地。", source_refs=["P001"])],
                })
            return values["schema"].model_validate({
                "checked_refs": ["P001"], "issues": ["P001 的取信和烧信事件均未落实到剧本"],
            })

    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (Reviewer(), {"params": {}}))
    with pytest.raises(ServiceError, match="取信和烧信"):
        _confirm(s, _scene(action="小明坐在原地。", source_refs=[]))
    assert [item["schema"] for item in calls] == [
        StoryReviewOutput, ScreenplayOutput, ScreenplayOutput, ScreenplayOutput,
    ]
    assert s["chapter"]["source_text"] in calls[0]["user_prompt"]
    assert "小明坐在原地" in calls[0]["user_prompt"]
    assert s["writing"].get_screenplay(s["chapter"]["id"])["status"] != "confirmed"


def test_动作节拍倒序_保存前阻断(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _confirm(s, _scene())
    _provider(monkeypatch, s, [
        _shot(action="小明烧毁密信。", coverage_refs=["S1:A02"]),
        _shot(shot_no=2, action="小明取出密信。", coverage_refs=["S1:A01"],
              transition_from_prev="same_scene_cut"),
    ])
    with pytest.raises(ServiceError, match="顺序"):
        _run(s)
    assert s["shots"].list(s["chapter"]["id"]) == []


def test_长对白含不可逆动作_不允许机械复制动作(extraction_chain_services):
    s = extraction_chain_services
    data = _shot(action="小明烧毁密信。", dialogue=[{"speaker": "小明", "text": "经过" * 40}])
    with pytest.raises(ServiceError, match="重新.*拆镜|重新.*规划"):
        s["shots"]._split_dialogue_shot(data)


@pytest.mark.parametrize("state", [
    "青铜古剑不在画面内，小明两手空空。",
    "青铜古剑留在画外的桌上，小明走向门口。",
    "小明想起青铜古剑，画面只有他的脸。",
    "画面中没有青铜古剑，只有小明。",
])
def test_画外或只被提及的物品_不自动补入绑定(extraction_chain_services, state):
    s = extraction_chain_services
    s["assets"].create(s["project"]["id"], {
        "asset_type": "prop", "name": "青铜古剑", "importance": "core",
    })
    data = [_shot(action="小明看向门口。", start_state=state, end_state="小明站在门口。")]
    s["shots"]._synchronize_named_asset_mentions(data, s["shots"]._asset_lookup(s["project"]["id"]))
    assert data[0]["prop_names"] == []


@pytest.mark.parametrize("names", [
    ("公寓（客厅）", "公寓（厨房）"),
    ("写字楼（电梯厅）", "写字楼（电梯轿厢）"),
])
def test_括号中的空间信息_保留为独立素材(extraction_chain_services, names):
    s = extraction_chain_services
    ids = [s["assets"]._upsert_extracted(s["project"], "scene", {"name": n, "layout": n})
           for n in names]
    assert ids[0] != ids[1]
    lookup = s["shots"]._asset_lookup(s["project"]["id"])["scene"]
    assert [s["shots"]._resolve_asset_name(lookup, n) for n in names] == ids


@pytest.mark.parametrize("aliases", [[], ["王奶奶"]])
def test_补素材返回错误人物_不能强制改名入库(extraction_chain_services, monkeypatch, aliases):
    s = extraction_chain_services
    _confirm(s, _scene(characters=["小明", "王奶奶"]))
    bad = _character_payload()
    bad["characters"][0].update(
        name="维修工", appearance="年轻男性", costume="维修工制服", aliases=aliases,
    )

    class Provider:
        async def generate_json(self, **values):
            return values["schema"].model_validate(bad)

    monkeypatch.setattr(s["assets"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="名称|清单"):
        asyncio.run(s["assets"].complete_missing(s["chapter"]["id"], [
            {"asset_type": "character", "suggested_name": "王奶奶"},
        ]))
    assert [a["name"] for a in s["assets"].list(s["project"]["id"], "character")] == ["小明"]


def test_同场切镜物证复原_语义复核阻断(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _confirm(s, _scene(action="小明烧毁密信。小明看向门口。"))
    data = [
        _shot(action="小明烧毁密信。", coverage_refs=["S1:A01"]),
        _shot(shot_no=2, action="小明看向门口。", coverage_refs=["S1:A02"],
              start_state="小明手持完整密信。", transition_from_prev="same_scene_cut"),
    ]
    reviews = []

    class Provider:
        async def generate_json(self, **values):
            if values["schema"].__name__ == "StoryReviewOutput":
                reviews.append(values)
                refs = [x["ref"] for x in json.loads(values["user_prompt"])["items"]]
                issue = "shot:2 重复落实了剧本中只发生一次的烧毁密信动作；密信已烧毁却又完整出现。"
                return values["schema"].model_validate({
                    "checked_refs": refs,
                    "issues": [issue],
                    "findings": [{
                        "issue": issue,
                        "ref": "shot:2",
                        "scene_no": 1,
                        "kind": "continuity",
                        "severity": "error",
                        "source_quote": "小明烧毁密信。",
                        "screenplay_quote": "小明手持完整密信。",
                    }],
                })
            return values["schema"].model_validate({"shots": deepcopy(data)})

    monkeypatch.setattr(s["shots"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="重复落实|完整出现"):
        _run(s)
    assert len(reviews) == 2
    assert "same_scene_cut" in reviews[0]["user_prompt"]
    assert s["shots"].list(s["chapter"]["id"]) == []


def test_素材审计失败_回滚已确认素材的全部修改(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _confirm(s, _scene())
    existing = s["assets"].list(s["project"]["id"], "scene")[0]
    before = s["assets"].update(
        existing["id"], {"status": "confirmed", "profile": {"layout": "木屋"}},
    )
    payload = {"characters": [], "props": [], "scenes": [{
        "name": "旧屋", "layout": "石屋", "prompt": "石屋", "negative_prompt": "人物",
        "composition": "纯背景", "consistency_keywords": ["石墙"], "importance": "core",
        "scene_family": "旧宅", "family_anchor": False,
    }]}

    class Provider:
        async def generate_json(self, **values):
            return values["schema"].model_validate(payload)

    monkeypatch.setattr(s["assets"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    queued = s["assets"].queue_extract(s["chapter"]["id"], {"asset_types": ["scene"]})
    with pytest.raises(ServiceError, match="锚点"):
        asyncio.run(s["assets"].handle_extract({
            "chapter_id": s["chapter"]["id"], "input_json": json_dumps(queued["input_data"]),
        }))
    after = s["assets"].get(existing["id"])
    assert (after["profile"], after["revision"], after["own_signature"], after["status"]) == (
        before["profile"], before["revision"], before["own_signature"], before["status"],
    )


def _two_scenes(s, **second_changes):
    content = {"title": "两场", "logline": "两段剧情", "scenes": [
        _scene(scene_no=1), _scene(scene_no=2, **second_changes),
    ]}
    s["writing"].update_screenplay(s["chapter"]["id"], {"content": content, "status": "confirmed"})


def test_单场重提取_不被其他场次缺素材阻断(extraction_chain_services):
    s = extraction_chain_services
    _two_scenes(s, props=["青铜古剑"])
    queued = s["shots"].queue_extract(s["chapter"]["id"], {"scope": "scene", "scene_no": 1})
    assert queued["input_data"]["scene_no"] == 1
    with pytest.raises(ServiceError, match="青铜古剑"):
        s["shots"].queue_extract(s["chapter"]["id"], {"scope": "all"})


def test_首次补提取第一场_插入第二场之前(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _two_scenes(s)
    initial = ShotOutput.model_validate(_shot(scene_no=2)).model_dump(mode="json")
    s["shots"]._save_extracted(s["chapter"], "screenplay", {"scope": "all"}, [initial])
    _provider(monkeypatch, s, [_shot()])
    queued = s["shots"].queue_extract(s["chapter"]["id"], {"scope": "scene", "scene_no": 1})
    _run(s, queued)
    assert [x["scene_no"] for x in s["shots"].list(s["chapter"]["id"])] == [1, 2]


def test_含动作长对白重新规划_动作只发生一次且对白完整(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    text = "请完整记住事情经过并告诉警方。" * 3
    dialogue = [{"speaker": "小明", "text": text}]
    _confirm(s, _scene(action="小明烧毁密信。", dialogue=dialogue, target_duration_sec=30))
    initial = _shot(action="小明烧毁密信。", coverage_refs=["S1:A01"], dialogue=dialogue)
    split_at = len(text) // 2
    planned = [
        _shot(action="小明烧毁密信。", coverage_refs=["S1:A01", "S1:D01"],
              dialogue=[{"speaker": "小明", "text": text[:split_at]}]),
        _shot(shot_no=2, action="小明继续说话。", coverage_refs=["S1:D01"],
              start_state=initial["end_state"], end_state=initial["end_state"],
              dialogue=[{"speaker": "小明", "text": text[split_at:]}],
              transition_from_prev="continuous"),
    ]
    calls = []

    class Provider:
        async def generate_json(self, **values):
            if values["schema"].__name__ == "StoryReviewOutput":
                payload = json.loads(values["user_prompt"])
                return values["schema"].model_validate({
                    "checked_refs": [x["ref"] for x in payload["items"]], "issues": [],
                })
            calls.append(values)
            return values["schema"].model_validate({
                "shots": [initial] if len(calls) == 1 else planned,
            })

    monkeypatch.setattr(s["shots"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    result = _run(s)
    saved = [s["shots"].get(i) for i in result["shot_ids"]]
    assert len(calls) == 2
    assert "不可逆动作只能发生一次" in calls[1]["user_prompt"]
    assert [x["action"] for x in saved] == ["小明烧毁密信。", "小明继续说话。"]
    assert "".join(line["text"] for x in saved for line in x["dialogue"]) == text
    assert saved[1]["start_state"] == saved[0]["end_state"]


@pytest.mark.parametrize("succeed", [False, True])
def test_补素材请求期间_候选不提前提交(extraction_chain_services, monkeypatch, succeed):
    s = extraction_chain_services
    _confirm(s, _scene(characters=["小明", "王奶奶", "小红"]))
    first = _character_payload()
    first["characters"][0]["name"] = "王奶奶"
    second = _character_payload()
    second["characters"][0]["name"] = "小红"
    calls = []

    class Provider:
        async def generate_json(self, **values):
            calls.append(values)
            if len(calls) == 2:
                # 初次结果尚未完整，供应商请求期间其他读取方不能看到半提交素材。
                assert [x["name"] for x in s["assets"].list(s["project"]["id"], "character")] == [
                    "小明",
                ]
                assert "王奶奶" in values["user_prompt"]
                if not succeed:
                    raise RuntimeError("补建供应商失败")
            return values["schema"].model_validate(first if len(calls) == 1 else second)

    monkeypatch.setattr(s["assets"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    queued = s["assets"].queue_extract(s["chapter"]["id"], {"asset_types": ["character"]})
    job = {"chapter_id": s["chapter"]["id"], "input_json": json_dumps(queued["input_data"])}
    if succeed:
        result = asyncio.run(s["assets"].handle_extract(job))
        assert result["coverage_passed"] is True
        assert result["count"] == 2
    else:
        with pytest.raises(RuntimeError, match="补建供应商失败"):
            asyncio.run(s["assets"].handle_extract(job))
    assert len(calls) == 2
    expected = {"小明", "王奶奶", "小红"} if succeed else {"小明"}
    assert {x["name"] for x in s["assets"].list(s["project"]["id"], "character")} == expected


def test_重复确认同一剧本_复用有效签名且修改后重新复核(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    calls = []

    class Reviewer:
        async def generate_json(self, **values):
            calls.append(values)
            return values["schema"].model_validate({"checked_refs": ["P001"], "issues": []})

    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (Reviewer(), {"params": {}}))
    first = _confirm(s, _scene())
    second = _confirm(s, _scene())
    assert len(calls) == 1
    assert first["source_review_signature"] == second["source_review_signature"]
    assert second["requires_source_review"] is False
    third = _confirm(s, _scene(emotion="紧张"))
    assert len(calls) == 2
    assert third["source_review_signature"] != second["source_review_signature"]


@pytest.mark.parametrize("review_version", ["v2", "v3", "v4"])
def test_旧版复核签名_必须重新确认才能提取素材(extraction_chain_services, review_version):
    s = extraction_chain_services
    confirmed = _confirm(s, _scene())
    old_signature = calculate_signature(
        f"screenplay-source-review-{review_version}",
        confirmed["source_signature"], confirmed["own_signature"],
    )
    with s["database"].engine.begin() as connection:
        connection.execute(
            update(screenplay).where(screenplay.c.chapter_id == s["chapter"]["id"]).values(
                source_review_signature=old_signature,
            )
        )

    current = s["writing"].get_screenplay(s["chapter"]["id"])
    assert current["requires_source_review"] is True
    with pytest.raises(ServiceError, match="尚未完成原著剧情复核"):
        s["assets"].queue_extract(s["chapter"]["id"], {})


def test_剧情复核漏检段落_不允许确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services

    class Reviewer:
        async def generate_json(self, **values):
            return values["schema"].model_validate({"checked_refs": ["P999"], "issues": []})

    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (Reviewer(), {"params": {}}))
    with pytest.raises(ServiceError, match="未覆盖全部原文"):
        _confirm(s, _scene())
    assert s["writing"].get_screenplay(s["chapter"]["id"])["status"] != "confirmed"


def test_复核期间开始生成_不能把确认结果伪装成生成中成功(extraction_chain_services, monkeypatch):
    from app.models.tables import screenplay

    s = extraction_chain_services
    s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": {"title": "密信", "logline": "追查密信", "scenes": [_scene()]},
    })
    before = s["writing"].get_screenplay(s["chapter"]["id"])

    class Reviewer:
        async def generate_json(self, **values):
            s["writing"]._set_status(screenplay, s["chapter"]["id"], "generating")
            return values["schema"].model_validate({"checked_refs": ["P001"], "issues": []})

    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (Reviewer(), {"params": {}}))
    with pytest.raises(ServiceError, match="开始重新生成"):
        _confirm(s, _scene())
    after = s["writing"].get_screenplay(s["chapter"]["id"])
    assert after["revision"] == before["revision"]
    assert after["source_review_signature"] == ""


def test_分镜自动补场景缺少族锚点_回滚补建结果(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _confirm(s, _scene())
    before = {x["id"] for x in s["assets"].list(s["project"]["id"])}
    payload = {"characters": [], "props": [], "scenes": [{
        "name": "院子", "layout": "封闭院落", "prompt": "空院落", "negative_prompt": "人物",
        "composition": "纯背景", "consistency_keywords": ["石墙"], "importance": "core",
        "scene_family": "旧宅", "family_anchor": False,
    }]}

    class Provider:
        async def generate_json(self, **values):
            return values["schema"].model_validate(payload)

    monkeypatch.setattr(s["assets"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="锚点"):
        asyncio.run(s["assets"].complete_missing(s["chapter"]["id"], [
            {"asset_type": "scene", "suggested_name": "院子"},
        ]))
    assert {x["id"] for x in s["assets"].list(s["project"]["id"])} == before


@pytest.mark.parametrize("target", ["assets", "shots"])
def test_旧排队任务缺少剧本快照_不得绕过复核门禁(extraction_chain_services, target):
    s = extraction_chain_services
    _confirm(s, _scene())
    with pytest.raises(ServiceError, match="旧.*任务缺少确认剧本版本"):
        asyncio.run(s[target].handle_extract({
            "id": "legacy-queued-job", "chapter_id": s["chapter"]["id"],
            "input_json": json_dumps({"asset_types": ["character", "scene", "prop"]}),
        }))
    assert s["shots"].list(s["chapter"]["id"]) == []


def test_跨镜未建档道具自动补齐_消除复核自相矛盾误报(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _confirm(s, _scene(action="小明拿起手机查看。手机屏幕亮起。小明把手机摔在桌上。"))
    data = [
        _shot(action="小明拿起手机查看。", coverage_refs=["S1:A01"], prop_names=["手机"]),
        _shot(
            shot_no=2,
            action="手机屏幕亮起，新消息弹出。",
            coverage_refs=["S1:A02"],
            prop_names=[],
        ),
        _shot(
            shot_no=3,
            action="小明把手机摔在桌上。",
            coverage_refs=["S1:A03"],
            prop_names=["手机"],
        ),
    ]

    class Provider:
        async def generate_json(self, **values):
            if values["schema"].__name__ == "StoryReviewOutput":
                refs = [x["ref"] for x in json.loads(values["user_prompt"])["items"]]
                # 模拟复核模型针对 shot:2 抛出未登记道具的误报
                issue = "shot:2 的 prop_names 为空，但其 action 以手机为可见主体，未登记该道具。"
                return values["schema"].model_validate({
                    "checked_refs": refs,
                    "issues": [issue],
                    "findings": [{
                        "issue": issue,
                        "ref": "shot:2",
                        "scene_no": 1,
                        "kind": "prop",
                        "severity": "error",
                        "source_quote": "手机屏幕亮起。",
                        "screenplay_quote": "手机屏幕亮起，新消息弹出。",
                    }],
                })
            return values["schema"].model_validate({"shots": deepcopy(data)})

    monkeypatch.setattr(s["shots"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    result = _run(s)
    assert result["count"] == 3
    assert len(result["shot_ids"]) == 3


def test_末镜已演完场间衔接动作时_不再把transition倒灌进next_hook() -> None:
    """回归：如第10镜已演完取出玉佩与走向林风，不得再将 transition_to_next 塞回 next_hook。"""
    source_scene = {
        "scene_no": 1,
        "characters": ["苏月", "林风"],
        "narration": [],
        "transition_to_next": "苏月沉默片刻，从袖中取出一枚月白玉佩，走向林风。",
    }
    shots = [
        {
            "shot_no": 9,
            "action": "苏月抬手从袖中取出一枚月白玉佩。",
            "end_state": "苏月手持月白玉佩站在原地。",
            "narration": "",
            "next_hook": "苏月走向林风",
        },
        {
            "shot_no": 10,
            "action": "苏月走向林风。",
            "end_state": "苏月手持月白玉佩走到林风身前。",
            "narration": "",
            "next_hook": "准备将月白玉佩系上林风剑穗",
        },
    ]
    ShotService._synchronize_scene_story_fields(source_scene, shots)
    assert shots[-1]["next_hook"] == "准备将月白玉佩系上林风剑穗"

    # 若模型误把整句 transition_to_next 写进末镜 next_hook，也能自动剔除已演完动作并保留未演起点
    copied_shots = deepcopy(shots)
    copied_shots[-1]["next_hook"] = (
        "苏月沉默片刻，从袖中取出一枚月白玉佩，走向林风；准备将月白玉佩系上剑穗"
    )
    ShotService._synchronize_scene_story_fields(source_scene, copied_shots)
    assert copied_shots[-1]["next_hook"] == "准备将月白玉佩系上剑穗"

    # 若前序动作只演完前半句，仅补入未演完的后半句
    partial_shots = [deepcopy(shots[0])]
    partial_shots[0]["next_hook"] = ""
    ShotService._synchronize_scene_story_fields(source_scene, partial_shots)
    assert partial_shots[0]["next_hook"] == "走向林风"


def test_分镜复核仅写中文镜头号且含next_hook冲突时_准确命中场次并局部修通(
    extraction_chain_services, monkeypatch
):
    s = extraction_chain_services
    for asset_type, name in (("scene", "古松旁"), ("character", "苏月"), ("character", "林风")):
        s["assets"].create(s["project"]["id"], {"asset_type": asset_type, "name": name})
    content = {
        "title": "玉佩临别",
        "logline": "苏月临别赠佩",
        "scenes": [
            _scene(
                scene_no=1,
                scene_name="古松旁",
                characters=["苏月", "林风"],
                action="苏月抬头望向林风。",
                transition_to_next="苏月沉默片刻，从袖中取出一枚月白玉佩，走向林风。",
            ),
            _scene(
                scene_no=2,
                scene_name="古松旁",
                characters=["苏月", "林风"],
                action="苏月把月白玉佩系在林风剑穗上。",
                transition_to_next="林风御剑离去。",
            ),
        ],
    }
    s["writing"].update_screenplay(
        s["chapter"]["id"], {"content": content, "status": "confirmed"}
    )
    bad_scene1_shots = [
        _shot(
            shot_no=1,
            scene_no=1,
            scene_name="古松旁",
            character_names=["苏月", "林风"],
            action="苏月抬头望向林风。苏月沉默片刻，从袖中取出一枚月白玉佩，走向林风。",
            start_state="苏月站在松影旁。",
            end_state="苏月手持月白玉佩走到林风身前。",
            next_hook="苏月沉默片刻，从袖中取出一枚月白玉佩，走向林风。",
            coverage_refs=["S1:O01", "S1:A01", "S1:T01"],
        )
    ]
    scene2_shots = [
        _shot(
            shot_no=1,
            scene_no=2,
            scene_name="古松旁",
            character_names=["苏月", "林风"],
            action="苏月把月白玉佩系在林风剑穗上。",
            start_state="苏月手持月白玉佩走到林风身前。",
            end_state="月白玉佩已系在剑穗上。",
            next_hook="林风御剑离去。",
            transition_from_prev="continuous",
            coverage_refs=["S2:O01", "S2:A01", "S2:T01"],
        )
    ]
    prompts: list[str] = []
    review_calls = 0

    class Provider:
        async def generate_json(self, **values):
            nonlocal review_calls
            if values["schema"] is StoryReviewOutput:
                review_calls += 1
                payload = json.loads(values["user_prompt"])
                refs = [x["ref"] for x in payload["items"]]
                if review_calls == 1:
                    # 故意只在 issue 里写“镜头1”，测试结构化 finding + 中文镜头号双路定位
                    issue = "镜头1的 next_hook 重复了已发生的取玉佩和走向林风动作。"
                    return StoryReviewOutput.model_validate({
                        "checked_refs": refs,
                        "issues": [issue],
                        "findings": [{
                            "issue": issue,
                            "ref": "shot:1",
                            "scene_no": 1,
                            "kind": "continuity",
                            "severity": "error",
                            "source_quote": "苏月沉默片刻，从袖中取出一枚月白玉佩，走向林风。",
                            "screenplay_quote": "苏月沉默片刻，从袖中取出一枚月白玉佩，走向林风。",
                        }],
                    })
                return StoryReviewOutput(checked_refs=refs, issues=[], findings=[])
            prompts.append(values["user_prompt"])
            if "目标场次：2" in values["user_prompt"]:
                return values["schema"].model_validate({"shots": deepcopy(scene2_shots)})
            return values["schema"].model_validate({"shots": deepcopy(bad_scene1_shots)})

    monkeypatch.setattr(s["shots"].providers, "resolve", lambda **kw: (Provider(), {"params": {}}))
    result = _run(s)
    assert result["count"] == 2
    assert review_calls == 2
    assert any("【本批剧情复核问题】" in p and "末镜 next_hook" in p for p in prompts)
    assert any("目标场次：2" in p and "上一镜动作：" in p for p in prompts)
    saved = s["shots"].list(s["chapter"]["id"])
    assert "从袖中取出" not in saved[0]["next_hook"]
    assert saved[0]["next_hook"] == saved[0]["end_state"]


def _run_quality_fix(
    services: dict[str, Any], shots: ShotService, shot_ids: list[str]
) -> dict[str, Any]:
    """创建并同步执行单次质量修复后台任务。"""
    job = services["jobs"].create(
        project_id=services["project"]["id"],
        job_type="fix_shot_quality",
        target_type="project",
        target_id=services["project"]["id"],
        provider_kind="text",
        provider_id="mock-text",
        input_data={"ids": shot_ids, "params": {}},
    )
    raw_job = services["jobs"].repository.get(job["id"])
    assert raw_job is not None
    return asyncio.run(shots.handle_quality_fix(raw_job))


def test_一键修复拆分超长旁白并一次性清零全部质量警告(
    media_job_services, monkeypatch
):
    """超过 15 秒容量上限（52 有效字）的旁白应一次一键修复即自动拆镜清零警告。"""
    shots = ShotService(media_job_services["database"], media_job_services["jobs"])
    project_id = media_job_services["project"]["id"]
    chapter_id = media_job_services["chapter"]["id"]
    long_narration = (
        "夜色像一层厚重湿冷的墨布悄然垂落下来，陈默站在旧屋门槛前屏住呼吸听着风声。"
        "屋檐铜铃轻轻晃动了一声，将院落深处的回音拉得很长，仿佛暗处有什么东西正慢慢苏醒。"
    )
    assert ShotOutput.narration_char_count(long_narration) > 52
    created = shots.create(
        chapter_id,
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            duration_sec=15,
            action="陈默站在旧屋门口侧耳倾听夜色中的动静。",
            start_state="陈默站在旧屋门口。",
            end_state="陈默屏息听着屋檐铜铃回响。",
            image_prompt="陈默站在旧屋门口，夜色深沉。",
            video_prompt="0-7秒：陈默站在门前倾听夜风。\n7-15秒：画面推向檐下轻晃的铜铃。",
            narration=long_narration,
        ).model_dump(),
    )
    report_before = shots.quality_report(project_id)
    assert report_before["total"] == 1
    assert any("52 字" in w for w in report_before["items"][0]["warnings"])

    class ForbiddenProvider:
        async def generate_json(self, **values):
            raise AssertionError("纯超长旁白自动拆镜不应额外调用大模型")

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (ForbiddenProvider(), {"id": "mock-text", "params": {}}),
    )
    res = _run_quality_fix(media_job_services, shots, [created["id"]])
    assert res["fixed"] == 1
    assert res["skipped"] == 0
    assert res["failures"] == []
    assert shots.quality_report(project_id)["total"] == 0

    saved = shots.list(chapter_id)
    assert len(saved) == 2
    assert "".join(item["narration"] for item in saved) == long_narration
    assert all(
        ShotOutput.narration_char_count(item["narration"])
        <= ShotOutput.narration_capacity_for(item["duration_sec"])
        for item in saved
    )
    assert all(ShotService._shot_quality_warnings(item) == [] for item in saved)


def test_提取后处理支持中等旁白自动延长且不超限合并():
    """中等旁白在 15 秒内应自动延长并重排时间轴，密集合并不应制造超限旁白。"""
    medium_narration = (
        "夜风吹过寂静的青石街巷，陈默握紧衣袖停步观望，远处几盏孤灯在风里轻轻摇曳。"
    )
    chars = ShotOutput.narration_char_count(medium_narration)
    assert 21 < chars <= 52
    expected_duration = math.ceil(chars / ShotOutput.NARRATION_RATE_PER_SEC)

    extended = ShotService._auto_extend_narration_shots(
        [
            {
                "shot_no": 1,
                "duration_sec": 6,
                "narration": medium_narration,
                "action": "陈默沿着青石长街走过。",
                "start_state": "陈默走入街巷。",
                "end_state": "陈默停在灯影边缘。",
                "video_prompt": "0-6秒：陈默沿着长街缓慢走过。",
            }
        ]
    )
    assert extended[0]["duration_sec"] == expected_duration
    assert f"0-{expected_duration}秒" in extended[0]["video_prompt"]
    assert ShotService._shot_quality_warnings(extended[0]) == []

    # 两镜旁白合计超过 52 有效字时，不得盲目合并成一个超限镜头
    dense_shots = [
        {
            "shot_no": 1,
            "scene_no": 1,
            "duration_sec": 8,
            "narration": "夜风吹过寂静的青石街巷，陈默握紧衣袖停步观望远处灯火。",
            "action": "陈默走进长街。",
            "dialogue": [],
            "transition_from_prev": "scene_change",
        },
        {
            "shot_no": 2,
            "scene_no": 1,
            "duration_sec": 8,
            "narration": "远处几盏孤灯在冷风里轻轻摇曳，仿佛暗处有什么东西正慢慢苏醒。",
            "action": "陈默回头望向巷口。",
            "dialogue": [],
            "transition_from_prev": "continuous",
        },
    ]
    merged = ShotService._auto_merge_dense_shots(dense_shots)
    assert len(merged) == 2


def test_一键修复在模型仅改时长时自动同步时间轴并通过复核(
    media_job_services, monkeypatch
):
    """模型仅修改 duration_sec 未改 video_prompt 时，系统应自动缩放时间轴并一次修复通过。"""
    shots = ShotService(media_job_services["database"], media_job_services["jobs"])
    created = shots.create(
        media_job_services["chapter"]["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            duration_sec=6,
            action="陈默站在门边。",
            start_state="陈默站在门边。",
            end_state="陈默转身走向窗边。",
            image_prompt="陈默站在门边保持警惕。",
            video_prompt="0-6秒：陈默站在门边保持警惕。",
        ).model_dump(),
    )

    class DurationOnlyProvider:
        async def generate_json(self, **_values):
            return ShotQualityFixOutput.model_validate(
                {
                    "changed_fields": ["duration_sec", "end_state"],
                    "duration_sec": 8,
                    "end_state": "陈默站在门边保持警惕，准备转身。",
                    "reason": "补充余量并调整收尾衔接状态",
                }
            )

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (DurationOnlyProvider(), {"id": "mock-text", "params": {}}),
    )
    res = _run_quality_fix(media_job_services, shots, [created["id"]])
    assert res["fixed"] == 1
    assert res["failures"] == []
    updated = shots.get(created["id"])
    assert updated["duration_sec"] == 8
    assert "0-8秒" in updated["video_prompt"]
    assert ShotService._shot_quality_warnings(updated) == []


@pytest.mark.parametrize("succeed_second", [True, False])
def test_一键修复支持二次重修并在失败时不假报已修复(
    media_job_services, monkeypatch, succeed_second
):
    """首轮修复后仍存在质量警告时自动二次重修；仍未消除时计入 failures 且不假报 fixed。"""
    shots = ShotService(media_job_services["database"], media_job_services["jobs"])
    created = shots.create(
        media_job_services["chapter"]["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            duration_sec=6,
            action="陈默站在门边。",
            start_state="陈默站在门边。",
            end_state="陈默转身走向窗边。",
            image_prompt="陈默站在门边。",
            video_prompt="0-6秒：陈默站在门边。",
        ).model_dump(),
    )
    prompts: list[str] = []

    class RetryProvider:
        async def generate_json(self, **values):
            prompts.append(values["user_prompt"])
            if len(prompts) == 1:
                return ShotQualityFixOutput.model_validate(
                    {
                        "changed_fields": ["duration_sec"],
                        "duration_sec": 8,
                        "reason": "先尝试加长镜头时间",
                    }
                )
            if succeed_second:
                return ShotQualityFixOutput.model_validate(
                    {
                        "changed_fields": ["end_state"],
                        "end_state": "陈默站在门边，准备转身。",
                        "reason": "消除未展示的姿态收尾描述",
                    }
                )
            return ShotQualityFixOutput.model_validate(
                {
                    "changed_fields": ["duration_sec"],
                    "duration_sec": 9,
                    "reason": "仍只延长时长",
                }
            )

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (RetryProvider(), {"id": "mock-text", "params": {}}),
    )
    res = _run_quality_fix(media_job_services, shots, [created["id"]])
    assert len(prompts) == 2
    assert "上一轮修正尝试后仍未消除的问题" in prompts[1]
    if succeed_second:
        assert res["fixed"] == 1
        assert res["skipped"] == 0
        assert res["failures"] == []
        assert ShotService._shot_quality_warnings(shots.get(created["id"])) == []
    else:
        assert res["fixed"] == 0
        assert res["skipped"] == 1
        assert len(res["failures"]) == 1
        assert "自动修复未彻底消除问题" in res["failures"][0]["error"]
        assert "转身" in res["failures"][0]["error"]


def test_一键修复遇到不可拆分长对白409时保留真实报错信息(
    media_job_services, monkeypatch
):
    """长对白含不可重复动作触发 409 时，不得误报成并发冲突。"""
    shots = ShotService(media_job_services["database"], media_job_services["jobs"])
    created = shots.create(
        media_job_services["chapter"]["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            duration_sec=6,
            action="陈默烧毁密信。",
            start_state="陈默手持密信。",
            end_state="密信化作灰烬。",
            image_prompt="陈默在暗室烧毁密信。",
            video_prompt="0-6秒：陈默烧毁密信并开口说话。",
            dialogue=[],
        ).model_dump(),
    )
    with shots.database.engine.begin() as conn:
        conn.execute(
            update(shot)
            .where(shot.c.id == created["id"])
            .values(
                dialogue_json=json_dumps([{"speaker": "陈默", "text": "经过" * 40}])
            )
        )

    class UnusedProvider:
        async def generate_json(self, **_values):
            raise AssertionError("长对白阻断时不应调用大模型")

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (UnusedProvider(), {"id": "mock-text", "params": {}}),
    )
    res = _run_quality_fix(media_job_services, shots, [created["id"]])
    assert res["fixed"] == 0
    assert res["skipped"] == 1
    assert len(res["failures"]) == 1
    assert "其他请求" not in res["failures"][0]["error"]
    assert "拆" in res["failures"][0]["error"] or "动作" in res["failures"][0]["error"]

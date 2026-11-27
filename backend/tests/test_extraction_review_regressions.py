from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import pytest
from sqlalchemy import update
from test_extraction_integrity import _character_payload, _confirm, _provider, _run, _scene, _shot

from app.models.tables import screenplay
from app.schemas import ScreenplayOutput, ShotOutput, StoryReviewOutput
from app.services.errors import ServiceError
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
        _shot(shot_no=2, action="手机屏幕亮起，新消息弹出。", coverage_refs=["S1:A02"], prop_names=[]),
        _shot(shot_no=3, action="小明把手机摔在桌上。", coverage_refs=["S1:A03"], prop_names=["手机"]),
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

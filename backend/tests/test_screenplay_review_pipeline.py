from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import pytest
from test_extraction_integrity import _scene

from app.prompts import load_prompt
from app.providers.base import ProviderError
from app.schemas import NovelAnalysisOutput, ScreenplayScene, StoryReviewOutput
from app.services.errors import ServiceError
from app.services.writing_service import (
    _single_scene_issue_target,
    screenplay_source_passages,
    validate_screenplay_source_coverage,
)


def _content(**scene_values):
    return {"title": "密信", "logline": "小明处理密信", "scenes": [_scene(**scene_values)]}


def _provider(services, monkeypatch, *, reviews, repairs, generated=None, on_review=None):
    original, config = services["writing"]._provider(None)

    class Provider:
        def __init__(self):
            self.calls = []
            self.review_count = 0
            self.repair_count = 0

        async def generate_json(self, **values):
            self.calls.append(values)
            schema = values["schema"]
            if schema is NovelAnalysisOutput:
                return await original.generate_json(**values)
            if schema is StoryReviewOutput:
                index = self.review_count
                self.review_count += 1
                if on_review:
                    on_review(index)
                issues = reviews[min(index, len(reviews) - 1)]
                if isinstance(issues, Exception):
                    raise issues
                items = json.loads(values["user_prompt"])["items"]
                return schema(checked_refs=[item["ref"] for item in items], issues=issues)
            if values["system_prompt"] == load_prompt("screenplay"):
                return schema.model_validate(generated)
            if schema is ScreenplayScene:
                return schema.model_validate(generated["scenes"][0])
            index = self.repair_count
            self.repair_count += 1
            return schema.model_validate(repairs[min(index, len(repairs) - 1)])

    provider = Provider()
    monkeypatch.setattr(services["writing"], "_provider", lambda _id: (provider, config))
    return provider


@pytest.mark.parametrize("refs", [[], ["P001"], ["P001", "P999"]])
def test_覆盖引用错误_自动修正后确认(extraction_chain_services, monkeypatch, refs):
    s = extraction_chain_services
    s["chapters"].update(s["chapter"]["id"], {
        "source_text": "小明取出密信。" * 61 + "\n\n小明随后烧毁密信。",
    })
    fixed = _content(source_refs=["P001", "P002"])
    provider = _provider(s, monkeypatch, reviews=[[]], repairs=[fixed])
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(source_refs=refs), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["content"]["scenes"][0]["source_refs"] == ["P001", "P002"]
    assert saved["requires_source_review"] is False
    assert saved["repair_rounds"] == 1
    assert provider.review_count == 2


def test_剧情修正引入覆盖错误_继续修正并重新复核(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    provider = _provider(s, monkeypatch, reviews=[["P001 缺少烧信动作"], [], []], repairs=[
        _content(source_refs=["P999"]), _content(),
    ])
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(action="小明坐在原地。"), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["repair_rounds"] == 2
    assert provider.review_count == 3
    assert "不存在的原文段落" in provider.calls[3]["user_prompt"]
    assert "P001 缺少烧信动作" in provider.calls[3]["user_prompt"]


def test_空间修正仍有一处冲突_继续修正直到通过(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    bad = _content(action="小明从客厅走进厨房处理密信。")
    provider = _provider(s, monkeypatch, reviews=[[]], repairs=[bad, _content()])
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": bad, "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["repair_rounds"] == 2
    assert provider.review_count == 2
    assert provider.repair_count == 2


def test_修正后复核异常_保留修正稿与失败原因(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    fixed = _content()
    _provider(s, monkeypatch, reviews=[["P001 缺少烧信动作"], RuntimeError("复核服务离线")],
              repairs=[fixed])
    with pytest.raises(ServiceError, match="复核服务离线"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(action="小明坐在原地。"), "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["content"]["scenes"][0]["action"] == fixed["scenes"][0]["action"]
    assert "复核服务离线" in saved["error"]
    assert saved["requires_source_review"] is True


def test_已确认剧本重复确认遇到服务故障_保留原确认状态(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed",
    })
    provider = _provider(s, monkeypatch, reviews=[RuntimeError("复核服务离线")], repairs=[])

    repeated = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": confirmed["content"], "status": "confirmed",
        "expected_revision": confirmed["revision"],
    })

    current = s["writing"].get_screenplay(s["chapter"]["id"])
    assert repeated["status"] == "confirmed"
    assert provider.calls == []
    assert current["status"] == "confirmed"
    assert current["revision"] == confirmed["revision"]
    assert current["source_review_signature"] == confirmed["source_review_signature"]


def test_旧页面确认_拒绝覆盖较新版本(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    first = s["writing"].update_screenplay(s["chapter"]["id"], {"content": _content()})
    latest = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(action="小明取出密信，烧毁后收起灰烬。"),
    })
    provider = _provider(s, monkeypatch, reviews=[[]], repairs=[])
    with pytest.raises(ServiceError, match="版本"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": first["content"], "status": "confirmed",
            "expected_revision": first["revision"],
        })
    assert s["writing"].get_screenplay(s["chapter"]["id"])["content"] == latest["content"]
    assert provider.calls == []


def test_空原文且无引用_不能绕过复核确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    s["chapters"].update(s["chapter"]["id"], {"source_text": ""})
    provider = _provider(s, monkeypatch, reviews=[[]], repairs=[])
    with pytest.raises(ServiceError, match="小说原文为空"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(source_refs=[]), "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["source_review_signature"] == ""
    assert provider.calls == []


def test_修复调用瞬时失败_重试成功仍可确认(extraction_chain_services, monkeypatch):
    """修复调用遇到传输层瞬时失败时，同一轮重试不应白等一轮修正预算。"""
    s = extraction_chain_services
    calls = {"review": 0, "repair": 0}

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is StoryReviewOutput:
                calls["review"] += 1
                refs = [item["ref"] for item in json.loads(values["user_prompt"])["items"]]
                issues = ["P001 缺少烧信动作"] if calls["review"] == 1 else []
                return schema(checked_refs=refs, issues=issues)
            calls["repair"] += 1
            if calls["repair"] == 1:
                raise ProviderError("Provider 请求失败：SSLEOFError")
            return schema.model_validate(_content())

    provider = Provider()
    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (
        provider, {"adapter": "mock", "params": {}},
    ))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(action="小明坐在原地。"), "status": "confirmed",
    })

    assert saved["status"] == "confirmed"
    assert calls == {"review": 2, "repair": 2}
    assert saved["repair_rounds"] == 1


def test_复核调用瞬时失败_重试成功不中断确认(extraction_chain_services, monkeypatch):
    """复核调用偶发 SSL/代理断连时重试一次，不应直接判定复核失败。"""
    s = extraction_chain_services
    calls = {"review": 0}

    class Provider:
        async def generate_json(self, **values):
            calls["review"] += 1
            if calls["review"] == 1:
                raise ProviderError("Provider 请求失败：SSLEOFError")
            refs = [item["ref"] for item in json.loads(values["user_prompt"])["items"]]
            return StoryReviewOutput(checked_refs=refs, issues=[])

    provider = Provider()
    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (
        provider, {"adapter": "mock", "params": {}},
    ))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed",
    })

    assert saved["status"] == "confirmed"
    assert calls["review"] == 2


def test_复核调用持续失败_仍如实报错并保留待处理稿(extraction_chain_services, monkeypatch):
    """重试后仍失败时不得吞错：状态保持 ready 且错误信息可见。"""
    s = extraction_chain_services
    calls = {"review": 0}

    class Provider:
        async def generate_json(self, **_values):
            calls["review"] += 1
            raise ProviderError("Provider 请求失败：Unable to connect to proxy")

    provider = Provider()
    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (
        provider, {"adapter": "mock", "params": {}},
    ))
    with pytest.raises(ServiceError, match="Unable to connect to proxy"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(), "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["requires_source_review"] is True
    assert calls["review"] == 2


@pytest.mark.parametrize("scene_only", [False, True])
def test_提取遗漏事实_自动修正复核后才能就绪(extraction_chain_services, monkeypatch, scene_only):
    s = extraction_chain_services
    if scene_only:
        s["writing"].update_screenplay(s["chapter"]["id"], {"content": _content()})
    provider = _provider(s, monkeypatch, reviews=[["P001 缺少烧信动作"], []],
                         repairs=[_content()], generated=_content(action="小明坐在原地。"))
    queue = s["writing"].queue_screenplay_scene if scene_only else s["writing"].queue_screenplay
    handler = s["writing"].handle_screenplay_scene if scene_only else s["writing"].handle_screenplay
    job = queue(s["chapter"]["id"], {"scene_no": 1})
    job["input_json"] = job["input_data"]
    result = asyncio.run(handler(job))
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["content"]["scenes"][0]["action"] == _content()["scenes"][0]["action"]
    assert saved["requires_source_review"] is False
    assert result["repair_rounds"] == 1
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": saved["content"], "status": "confirmed",
    })
    assert confirmed["status"] == "confirmed"
    assert provider.review_count == 2


def test_提取复核通过后确认_复用未变化版本的复核结果(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    generated = _content()
    provider = _provider(
        s, monkeypatch,
        reviews=[[]], repairs=[], generated=generated,
    )
    job = s["writing"].queue_screenplay(s["chapter"]["id"], {})
    job["input_json"] = job["input_data"]
    asyncio.run(s["writing"].handle_screenplay(job))
    ready = s["writing"].get_screenplay(s["chapter"]["id"])
    assert ready["requires_source_review"] is False

    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": ready["content"], "status": "confirmed",
        "expected_revision": ready["revision"],
    })

    assert provider.review_count == 1
    assert provider.repair_count == 0
    assert confirmed["status"] == "confirmed"
    assert confirmed["content"]["scenes"][0]["action"] == _content()["scenes"][0]["action"]


def test_单个长自然段_拆成可逐段核对的编号():
    source = "小明取出密信，核对署名。" * 50 + "小明随后烧毁密信。"
    passages = screenplay_source_passages(source)

    assert len(passages) > 1
    assert max(len(item["text"]) for item in passages) <= 420
    assert "".join(item["text"] for item in passages) == source
    assert [item["source_ref"] for item in passages] == [
        f"P{index:03d}" for index in range(1, len(passages) + 1)
    ]
    issues = validate_screenplay_source_coverage(_content(source_refs=["P001"]), source)
    assert "P002" in "；".join(issues)


def test_原文换行格式变化_段落编号保持一致():
    source = "小明取出密信。\n\n小明烧毁密信。"

    assert screenplay_source_passages(source) == screenplay_source_passages(
        source.replace("\n", "\r\n")
    )


def test_确认剧本必填字段缺失_自动修正后复核确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    provider = _provider(s, monkeypatch, reviews=[[]], repairs=[_content()])

    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(time_weather=""), "status": "confirmed",
    })

    assert saved["status"] == "confirmed"
    assert saved["repair_rounds"] == 1
    assert saved["content"]["scenes"][0]["time_weather"] == _content()["scenes"][0]["time_weather"]
    assert provider.repair_count == 1
    assert provider.review_count == 1


def test_确认剧本结构修正失败_保留原版本且不确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    before = s["writing"].update_screenplay(s["chapter"]["id"], {"content": _content()})
    provider = _provider(s, monkeypatch, reviews=[[]], repairs=[_content(time_weather="")])

    with pytest.raises(ServiceError, match="time_weather"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(time_weather=""), "status": "confirmed",
            "expected_revision": before["revision"],
        })

    current = s["writing"].get_screenplay(s["chapter"]["id"])
    assert current["status"] == "ready"
    assert current["revision"] == before["revision"]
    assert current["content"] == before["content"]
    assert provider.repair_count == 1
    assert provider.review_count == 0


def test_长原文复核_分批覆盖全部段落后才确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    source = "小明取出密信并烧毁。" * 500
    s["chapters"].update(s["chapter"]["id"], {"source_text": source})
    refs = [item["source_ref"] for item in screenplay_source_passages(source)]
    assert len(refs) > 8
    reviewed_batches = []
    fixed = _content(source_refs=refs)

    class Reviewer:
        async def generate_json(self, **values):
            if values["schema"] is not StoryReviewOutput:
                return values["schema"].model_validate(fixed)
            payload = json.loads(values["user_prompt"])
            assert payload["all_source_refs"] == refs
            batch = [item["ref"] for item in payload["items"]]
            assert len(batch) <= 4
            reviewed_batches.append(batch)
            action = payload["screenplay"]["scenes"][0]["action"]
            issues = ["末段缺少烧毁密信动作"] if refs[-1] in batch and "烧毁" not in action else []
            return StoryReviewOutput(checked_refs=batch, issues=issues)

    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (Reviewer(), {"params": {}}))
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(source_refs=refs, action="小明取出密信。"), "status": "confirmed",
    })

    assert confirmed["status"] == "confirmed"
    assert confirmed["repair_rounds"] == 1
    assert confirmed["content"]["scenes"][0]["action"] == fixed["scenes"][0]["action"]
    assert [ref for batch in reviewed_batches for ref in batch] == refs + refs


def test_人物名混写别名说明_自动统一后才确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    bad_name = "小明/阿明（同一角色，原文前后姓名不一致）"
    bad = _content(
        characters=[bad_name], dialogue=[{"speaker": bad_name, "text": "我会处理密信。"}],
    )
    provider = _provider(s, monkeypatch, reviews=[[]], repairs=[_content()])

    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": bad, "status": "confirmed",
    })

    assert confirmed["status"] == "confirmed"
    assert confirmed["repair_rounds"] == 1
    assert confirmed["content"]["scenes"][0]["characters"] == ["小明"]
    assert provider.repair_count == 1


def test_真实供应商对白专审_补齐被合并问句的回答后确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    s["chapters"].update(s["chapter"]["id"], {
        "source_text": "小明问小红：‘密信要烧吗？’小红答：‘要烧。’随后小明烧毁密信。",
    })
    bad = _content(dialogue=[{"speaker": "小明", "text": "密信要烧吗？"}])
    fixed = _content(
        characters=["小明", "小红"], dialogue=[
            {"speaker": "小明", "text": "密信要烧吗？"},
            {"speaker": "小红", "text": "要烧。"},
        ],
    )
    review_prompts = []

    class Reviewer:
        async def generate_json(self, **values):
            if values["schema"] is StoryReviewOutput:
                review_prompts.append(values["system_prompt"])
                payload = json.loads(values["user_prompt"])
                refs = [item["ref"] for item in payload["items"]]
                assert payload["dialogue_target_refs"] == ["P001"]
                lines = payload["screenplay"]["scenes"][0]["dialogue"]
                issues = [] if any(item["text"] == "要烧。" for item in lines) else [
                    "P001 场次1遗漏小红回答‘要烧。’",
                ]
                return StoryReviewOutput(
                    checked_refs=refs, issues=issues, dialogue_checked_refs=refs,
                )
            return values["schema"].model_validate(fixed)

    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (
        Reviewer(), {"adapter": "openai_compatible", "params": {}},
    ))
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": bad, "status": "confirmed",
    })

    assert confirmed["status"] == "confirmed"
    assert confirmed["repair_rounds"] == 1
    assert confirmed["content"]["scenes"][0]["dialogue"][-1]["text"] == "要烧。"
    assert len(review_prompts) == 2
    assert all("同次输出的对白专项核对" in prompt for prompt in review_prompts)


def test_单场连续补齐_各轮仅修正目标场次(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    first = _scene(scene_no=1, action="小明取出密信。")
    second = _scene(scene_no=2, action="小明烧毁密信。", dialogue=[])
    bad = {"title": "密信", "logline": "小明处理密信", "scenes": [first, second]}
    corrected = {**second, "dialogue": [{"speaker": "小明", "text": "已经烧毁。"}]}

    class Reviewer:
        review_count = 0
        scene_repair_count = 0

        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is StoryReviewOutput:
                self.review_count += 1
                refs = [item["ref"] for item in json.loads(values["user_prompt"])["items"]]
                scenes = json.loads(values["user_prompt"])["screenplay"]["scenes"]
                issues = ["P001 场次2 缺少关键回应"] if not scenes[1]["dialogue"] else []
                return StoryReviewOutput(checked_refs=refs, issues=issues)
            if schema is ScreenplayScene:
                self.scene_repair_count += 1
                return schema.model_validate(second if self.scene_repair_count == 1 else corrected)
            return schema.model_validate(bad)

    provider = Reviewer()
    monkeypatch.setattr(s["writing"], "_provider", lambda _id: (
        provider, {"adapter": "mock", "params": {}},
    ))
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": bad, "status": "confirmed",
    })

    assert confirmed["status"] == "confirmed"
    assert confirmed["repair_rounds"] == 2
    assert provider.scene_repair_count == 2
    assert confirmed["content"]["scenes"][0]["action"] == first["action"]
    assert confirmed["content"]["scenes"][1]["dialogue"] == corrected["dialogue"]


@pytest.mark.parametrize(("issues", "expected"), [
    (["P001 场次2 缺少关键回应"], 2),
    (["场2至场9的人物称呼不一致"], None),
    (["P001 场次1、2 的对白说话人都与原文相反"], None),
    (["P001 场次1和2 的动作顺序需要一起调整"], None),
    (["P001 场次1, 2 缺少前后衔接"], None),
    (["场次2缺回答", "场次3缺回答"], None),
    (["P001 缺少关键回应"], None),
    (["P001 场次2需要拆成两个场次，保留进屋后的问答"], None),
    (["P001 场次2之后需要新增场次承接回忆"], None),
])
def test_单场定向修复判定_跨场或无场次时不收窄(issues, expected):
    assert _single_scene_issue_target(issues) == expected


def test_提取三轮仍有事实错误_保存问题稿并报告失败(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    bad = _content(action="小明坐在原地。")
    provider = _provider(s, monkeypatch, reviews=[["P001 缺少烧信动作"]],
                         repairs=[bad], generated=bad)
    job = s["writing"].queue_screenplay(s["chapter"]["id"], {})
    job["input_json"] = job["input_data"]
    with pytest.raises(ServiceError, match="缺少烧信"):
        asyncio.run(s["writing"].handle_screenplay(job))
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "failed"
    assert saved["content"]["scenes"][0]["action"] == bad["scenes"][0]["action"]
    assert "缺少烧信" in saved["error"]
    assert saved["source_review_signature"] == ""
    assert provider.repair_count == 3
    assert provider.review_count == 1


def test_修正期间人工编辑_失败草稿不得覆盖人工版本(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    manual = _content(action="小明取出密信，仔细看完再烧毁。")

    def edit(index):
        if index == 1:
            s["writing"].update_screenplay(s["chapter"]["id"], {"content": deepcopy(manual)})

    _provider(s, monkeypatch, reviews=[["P001 缺少烧信动作"]], repairs=[_content()],
              on_review=edit)
    with pytest.raises(ServiceError, match="已被编辑"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(action="小明坐在原地。"), "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["content"]["scenes"][0]["action"] == manual["scenes"][0]["action"]


def test_确认失败期间新建提取任务_不得被失败草稿挤掉(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    service = s["writing"]
    original_provider = service._provider
    before = service.update_screenplay(s["chapter"]["id"], {"content": _content()})
    queued = []

    def queue(index):
        if index == 0:
            queued.append(service.queue_screenplay(s["chapter"]["id"], {}))

    _provider(s, monkeypatch, reviews=[["P001 缺少烧信动作"]], repairs=[_content()],
              on_review=queue)
    with pytest.raises(ServiceError, match="开始重新生成"):
        service.update_screenplay(s["chapter"]["id"], {
            "content": _content(action="小明坐在原地。"), "status": "confirmed",
        })
    saved = service.get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "generating"
    assert saved["revision"] == before["revision"]
    assert saved["content"] == before["content"]
    monkeypatch.setattr(service, "_provider", original_provider)
    job = queued[0]
    job["input_json"] = job["input_data"]
    result = asyncio.run(service.handle_screenplay(job))
    assert "skipped" not in result
    assert service.get_screenplay(s["chapter"]["id"])["status"] == "ready"


def test_复核返回包含上下文多段编号超集_允许通过(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    calls = []

    class Provider:
        async def generate_json(self, **values):
            calls.append(values)
            schema = values["schema"]
            if schema is StoryReviewOutput:
                # 模型返回了本批 P001 外加上下文/全章的 P002, P003
                return StoryReviewOutput(checked_refs=["P001", "P002", "P003"], issues=[])
            return schema.model_validate(_content())

    monkeypatch.setattr(
        s["writing"],
        "_provider",
        lambda _id: (Provider(), {"adapter": "mock", "params": {}}),
    )
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["requires_source_review"] is False


def test_复核返回未带前导零段落号_归一化后允许通过(extraction_chain_services, monkeypatch):
    s = extraction_chain_services

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is StoryReviewOutput:
                # 模型返回了 "P1" 格式
                return StoryReviewOutput(checked_refs=["P1"], issues=[])
            return schema.model_validate(_content())

    monkeypatch.setattr(
        s["writing"],
        "_provider",
        lambda _id: (Provider(), {"adapter": "mock", "params": {}}),
    )
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["requires_source_review"] is False


def test_复核漏检段落经重试补全_确认成功(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    s["chapters"].update(s["chapter"]["id"], {
        "source_text": "小明取出密信。" * 61 + "\n\n小明随后烧毁密信。",
    })
    review_calls = 0

    class Provider:
        async def generate_json(self, **values):
            nonlocal review_calls
            schema = values["schema"]
            if schema is StoryReviewOutput:
                review_calls += 1
                if review_calls == 1:
                    # 首次调用只返回了 P001，漏掉了 P002
                    return StoryReviewOutput(checked_refs=["P001"], issues=[])
                # 重试调用补齐了 P002
                return StoryReviewOutput(checked_refs=["P002"], issues=[])
            return schema.model_validate(_content(source_refs=["P001", "P002"]))

    monkeypatch.setattr(
        s["writing"],
        "_provider",
        lambda _id: (Provider(), {"adapter": "mock", "params": {}}),
    )
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(source_refs=["P001", "P002"]), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["requires_source_review"] is False
    assert review_calls == 2


def test_跳过复核强制确认_直接置为confirmed(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    calls = []

    class Provider:
        async def generate_json(self, **values):
            calls.append(values)
            raise AssertionError("跳过复核时不应调用模型服务")

    monkeypatch.setattr(
        s["writing"],
        "_provider",
        lambda _id: (Provider(), {"adapter": "mock", "params": {}}),
    )
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed", "skip_review": True,
    })
    assert saved["status"] == "confirmed"
    assert saved["requires_source_review"] is False
    assert len(calls) == 0

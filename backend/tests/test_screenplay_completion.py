from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import pytest
from test_extraction_integrity import _scene

from app.prompts import load_prompt
from app.providers.base import ProviderError
from app.schemas import NovelAnalysisOutput, ScreenplayOutput, ScreenplayScene, StoryReviewOutput
from app.services.errors import ServiceError
from app.services.writing_service import screenplay_source_passages


def _content():
    return {
        "title": "密信", "logline": "取信后销毁密信",
        "scenes": [
            _scene(scene_no=1, action="小明取出密信。"),
            _scene(scene_no=2, action="小明确认落款是小红，收好作为证据的信封。"),
            _scene(scene_no=3, action="小明站在火盆前。"),
        ],
    }


def _section(prompt, name):
    return json.loads(prompt.split(f"【{name}】\n", 1)[1].split("\n\n【", 1)[0])


def test_长原文提取_逐批保留问答和末段并可确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    paragraphs = [
        f"第{index}处线索。" + "小明仔细核对信纸上的记号。" * 23
        + f"小明问：‘暗号{index}是什么？’小红答：‘回声{index}。’"
        for index in range(1, 10)
    ]
    source = "\n\n".join(paragraphs)
    s["chapters"].update(s["chapter"]["id"], {"source_text": source})
    passages = screenplay_source_passages(source)
    assert len(passages) == 9
    original, config = s["writing"]._provider(None)
    batches = []
    contexts = []

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is NovelAnalysisOutput:
                return await original.generate_json(**values)
            if schema is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return schema(checked_refs=[item["ref"] for item in payload["items"]], issues=[])
            assert values["system_prompt"] == load_prompt("screenplay")
            batch = _section(values["user_prompt"], "本批待提取原文")
            context = _section(values["user_prompt"], "分批衔接上下文")
            batches.append(batch)
            contexts.append(context)
            return ScreenplayOutput.model_validate({
                "title": "九封密信", "logline": "小明与小红依次核对九个暗号",
                "scenes": [
                    _scene(
                        scene_no=index, source_refs=[item["source_ref"]], action=item["text"],
                        dialogue=[
                            {"speaker": "小明", "text": f"暗号{item['source_ref']}是什么？"},
                            {"speaker": "小红", "text": f"回声{item['source_ref']}。"},
                        ],
                    )
                    for index, item in enumerate(batch, 1)
                ],
            })

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), config))
    queued = s["writing"].queue_screenplay(s["chapter"]["id"], {})
    queued["input_json"] = queued["input_data"]
    asyncio.run(s["writing"].handle_screenplay(queued))
    ready = s["writing"].get_screenplay(s["chapter"]["id"])

    assert [len(batch) for batch in batches] == [4, 4, 1]
    assert [item for batch in batches for item in batch] == passages
    assert contexts[0]["previous_scenes"] == []
    assert contexts[1]["previous_scenes"][-1]["source_refs"] == ["P004"]
    assert contexts[0]["next_passages"][0]["source_ref"] == "P005"
    assert contexts[2]["is_last_batch"] is True
    assert [scene["scene_no"] for scene in ready["content"]["scenes"]] == list(range(1, 10))
    assert [scene["action"] for scene in ready["content"]["scenes"]] == paragraphs
    assert [len(scene["dialogue"]) for scene in ready["content"]["scenes"]] == [2] * 9
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": ready["content"], "status": "confirmed", "expected_revision": ready["revision"],
    })
    assert confirmed["status"] == "confirmed"
    assert confirmed["content"] == ready["content"]


@pytest.mark.parametrize("targets", [[3], [1, 3]])
def test_确认补齐_首轮定向修复且保留无关场次(extraction_chain_services, monkeypatch, targets):
    s = extraction_chain_services
    content = _content()
    fixed = deepcopy(content)
    fixed["scenes"][0]["action"] = "小明取出密信并核对暗号。"
    fixed["scenes"][2]["action"] = "小明把密信放进火盆烧毁。"
    calls = []

    class Provider:
        async def generate_json(self, **values):
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                scenes = payload["screenplay"]["scenes"]
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=[
                        f"P001 场次{number}遗漏关键动作" for number in targets
                        if scenes[number - 1]["action"] != fixed["scenes"][number - 1]["action"]
                    ],
                )
            assert values["schema"] is ScreenplayScene, "局部问题不得触发整稿重写"
            assert values["system_prompt"] == load_prompt("screenplay_story_repair")
            number = targets[len(calls)]
            calls.append(values)
            return ScreenplayScene.model_validate(fixed["scenes"][number - 1])

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": content, "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["repair_rounds"] == 1
    expected = ScreenplayOutput.model_validate(content).model_dump(mode="json")
    for number in targets:
        expected["scenes"][number - 1] = ScreenplayScene.model_validate(
            fixed["scenes"][number - 1],
        ).model_dump(mode="json")
    assert saved["content"] == expected
    assert len(calls) == len(targets)


def test_分批复核_问答边界附带相邻原文(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    source = "\n\n".join("小明核对信纸上的记号。" * 32 for _ in range(5))
    s["chapters"].update(s["chapter"]["id"], {"source_text": source})
    passages = screenplay_source_passages(source)
    content = _content()
    content["scenes"][0]["source_refs"] = [item["source_ref"] for item in passages]
    payloads = []

    class Provider:
        async def generate_json(self, **values):
            payload = json.loads(values["user_prompt"])
            payloads.append(payload)
            return StoryReviewOutput(
                checked_refs=[item["ref"] for item in payload["items"]], issues=[],
            )

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": content, "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert [item["ref"] for item in payloads[0]["context_items"]] == ["P005"]
    assert [item["ref"] for item in payloads[1]["context_items"]] == ["P004"]
    assert [item["ref"] for item in payloads[1]["items"]] == ["P005"]


def test_多场补齐中模型失败_保留已修正场次且报告原因(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    content = _content()
    fixed_first = {**content["scenes"][0], "action": "小明取出密信并核对暗号。"}
    repair_calls = []

    class Provider:
        async def generate_json(self, **values):
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=["P001 场次1缺少核对暗号", "P001 场次3缺少烧信"],
                )
            assert values["schema"] is ScreenplayScene
            repair_calls.append(values)
            if len(repair_calls) == 1:
                return ScreenplayScene.model_validate(fixed_first)
            raise ProviderError("测试供应商连接已断开")

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="测试供应商连接已断开"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": content, "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["source_review_signature"] == ""
    assert saved["content"]["scenes"][0]["action"] == fixed_first["action"]
    assert saved["content"]["scenes"][1:] == ScreenplayOutput.model_validate(
        content,
    ).model_dump(mode="json")["scenes"][1:]


@pytest.mark.parametrize("stage", ["extract", "repair"])
def test_分批提取或逐场补齐中取消_停止后续调用并保留原稿(
    writing_job_services, monkeypatch, stage,
):
    s = writing_job_services
    service = s["writing"]
    if stage == "extract":
        source = "\n\n".join("小明核对信纸上的记号。" * 32 for _ in range(6))
        s["chapters"].update(s["chapter"]["id"], {"source_text": source})
    before = service.update_screenplay(s["chapter"]["id"], {"content": _content()})
    original, config = service._provider(None)
    queued = service.queue_screenplay(s["chapter"]["id"], {})
    calls_after_cancel = []
    cancelled = False
    repair_count = 0

    class Provider:
        async def generate_json(self, **values):
            nonlocal cancelled, repair_count
            if cancelled:
                calls_after_cancel.append(values["schema"])
            schema = values["schema"]
            if schema is NovelAnalysisOutput:
                return await original.generate_json(**values)
            if schema is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return schema(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=["P001 场次1缺少核对暗号", "P001 场次3缺少烧信"],
                )
            if (stage == "extract" and schema is ScreenplayOutput) or (
                stage == "repair" and schema is ScreenplayScene
            ):
                s["jobs"].cancel(queued["id"])
                cancelled = True
            if schema is ScreenplayScene:
                repair_count += 1
                return schema.model_validate(_content()["scenes"][0])
            return schema.model_validate(_content())

    monkeypatch.setattr(service, "_provider", lambda _: (Provider(), config))
    result = asyncio.run(service.handle_screenplay(s["repository"].require(queued["id"])))
    saved = service.get_screenplay(s["chapter"]["id"])
    assert cancelled is True
    assert result["skipped"] is True
    assert calls_after_cancel == []
    assert repair_count == (1 if stage == "repair" else 0)
    assert saved["content"] == before["content"]
    assert saved["revision"] == before["revision"]
    assert saved["status"] == "failed"
    assert s["repository"].require(queued["id"])["status"] == "cancelled"


def test_定向修复返回其他场次_拒绝替换且保留原稿(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    content = _content()

    class Provider:
        async def generate_json(self, **values):
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=["P001 场次3缺少烧信"],
                )
            return ScreenplayScene.model_validate(content["scenes"][0])

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="场次编号不匹配"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": content, "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["content"] == ScreenplayOutput.model_validate(content).model_dump(mode="json")


def test_整稿补齐调用失败_报告具体原因而非仅提示内容缺失(
    extraction_chain_services, monkeypatch,
):
    s = extraction_chain_services
    content = _content()
    calls = []

    class Provider:
        async def generate_json(self, **values):
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=["P001 缺少烧信后的新场次"],
                )
            calls.append(values["schema"])
            raise ProviderError("测试供应商连接已断开")

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="自动补齐未完成.*测试供应商连接已断开"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": content, "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["content"] == ScreenplayOutput.model_validate(content).model_dump(mode="json")
    assert calls == [ScreenplayOutput, ScreenplayOutput]

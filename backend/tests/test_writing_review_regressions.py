from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import pytest
from test_extraction_integrity import _scene
from test_writing_concurrency import _analysis_content

from app.prompts import load_prompt
from app.schemas import NovelAnalysisOutput, ScreenplayScene, StoryReviewOutput
from app.services.errors import ServiceError
from app.services.writing_service import screenplay_source_passages


def _content(**scene_values):
    return {"title": "密信", "logline": "销毁密信", "scenes": [_scene(**scene_values)]}


def _save_analysis(services, **changes):
    content = {**_analysis_content("小明处理密信"), "key_props": ["密信"], **changes}
    services["writing"].update_analysis(services["chapter"]["id"], {"content": content})


@pytest.mark.parametrize("repair_mode", ["story", "scene", "spatial", "regenerate"])
def test_尚未创建道具素材_所有修正入口保留本章分析基准(
    extraction_chain_services, monkeypatch, repair_mode,
):
    s = extraction_chain_services
    service = s["writing"]
    _save_analysis(s)
    content = _content(props=["密信"])
    service.update_screenplay(s["chapter"]["id"], {"content": content})
    prompts = []

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is StoryReviewOutput:
                refs = [item["ref"] for item in json.loads(values["user_prompt"])["items"]]
                return schema(checked_refs=refs, issues=[])
            prompts.append(values["user_prompt"])
            return schema.model_validate(
                content["scenes"][0] if schema is ScreenplayScene else content,
            )

    monkeypatch.setattr(service, "_provider", lambda _: (
        Provider(), {"id": "mock-text", "adapter": "mock", "params": {}},
    ))
    if repair_mode == "regenerate":
        queued = service.queue_screenplay_scene(s["chapter"]["id"], {"scene_no": 1})
        queued["input_json"] = queued["input_data"]
        asyncio.run(service.handle_screenplay_scene(queued))
    else:
        repair = {
            "story": service._repair_story_issues,
            "scene": service._repair_scene_story_issues,
            "spatial": service._repair_spatial_issues,
        }[repair_mode]
        asyncio.run(repair(
            chapter_record=s["chapter"], content=content, issues=["场次1需要修正"],
            **({"scene_no": 1} if repair_mode == "scene" else {}),
        ))
    assert len(prompts) == 1
    assert '"name":"密信"' in prompts[0]


def test_关键道具被修正稿删空_必须补回并复核才能确认(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _save_analysis(s)
    repaired = []

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is StoryReviewOutput:
                refs = [item["ref"] for item in json.loads(values["user_prompt"])["items"]]
                return schema(checked_refs=refs, issues=[])
            repaired.append(values["user_prompt"])
            return schema.model_validate(_content(props=["密信"]))

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(props=[]), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["content"]["scenes"][0]["props"] == ["密信"]
    assert saved["repair_rounds"] == 1
    assert "密信" in repaired[0]


def test_修正过程中丢掉关键道具_下一轮发现并补齐(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _save_analysis(s)
    reviews = []
    repairs = []

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                reviews.append(payload["screenplay"])
                return schema(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    issues=["P001 场次1遗漏烧信动作"] if len(reviews) == 1 else [],
                )
            repairs.append(values["user_prompt"])
            return schema.model_validate(_content(props=[] if len(repairs) == 1 else ["密信"]))

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(props=["密信"], action="小明取出密信。"), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["content"]["scenes"][0]["props"] == ["密信"]
    assert saved["repair_rounds"] == 2
    assert len(reviews) == 3
    assert "未在任何场次的 props 中落实" in repairs[1]


def test_关键道具始终缺失_不得确认且保留问题稿(extraction_chain_services):
    s = extraction_chain_services
    _save_analysis(s)
    with pytest.raises(ServiceError, match="关键道具「密信」") as exc:
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(props=[]), "status": "confirmed",
        })
    assert exc.value.status_code == 409
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["requires_source_review"] is True
    assert saved["source_review_signature"] == ""
    assert "关键道具「密信」" in saved["error"]


@pytest.mark.parametrize("analysis_kind", ["stale", "other_chapter", "legacy_name", "alias"])
def test_道具核对_不强加旧分析或错判已登记别名(extraction_chain_services, analysis_kind):
    s = extraction_chain_services
    props = []
    if analysis_kind == "stale":
        _save_analysis(s)
        s["chapters"].update(s["chapter"]["id"], {"source_text": "小明看着旧屋。"})
    elif analysis_kind == "other_chapter":
        other = s["chapters"].create(s["project"]["id"], {
            "title": "第二章", "source_text": "小明收到玉佩。",
        })
        _save_analysis({**s, "chapter": other}, key_props=["玉佩"])
        s["assets"].create(s["project"]["id"], {"asset_type": "prop", "name": "玉佩"})
    elif analysis_kind == "legacy_name":
        _save_analysis(s, key_props=["密信（已烧毁、作为唯一物证）"])
        props = ["密信"]
    else:
        _save_analysis(s)
        s["assets"].create(s["project"]["id"], {
            "asset_type": "prop", "name": "王家密函", "profile": {"aliases": ["密信"]},
        })
        props = ["王家密函"]
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(props=props), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["repair_rounds"] == 0
    assert saved["content"]["scenes"][0]["props"] == props


def test_原文已更新_修正提示不复用过期分析(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    _save_analysis(s)
    latest = s["chapters"].update(s["chapter"]["id"], {"source_text": "小明离开旧屋。"})
    prompts = []

    class Provider:
        async def generate_json(self, **values):
            prompts.append(values["user_prompt"])
            return values["schema"].model_validate(_content())

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    asyncio.run(s["writing"]._repair_story_issues(latest, _content(), ["场次1需修正"]))
    assert '"name":"密信"' not in prompts[0]


def test_多场并列问题_后续轮次仍修正整稿(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    first = _scene(scene_no=1, action="小明坐在旧屋。")
    second = _scene(scene_no=2, action="小明离开旧屋。")
    bad = {"title": "密信", "logline": "销毁密信", "scenes": [first, second]}
    fixed = deepcopy(bad)
    fixed["scenes"][0]["action"] = "小明取出密信。"
    fixed["scenes"][1]["action"] = "小明烧毁密信。"
    repair_schemas = []

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                refs = [item["ref"] for item in payload["items"]]
                actions = [item["action"] for item in payload["screenplay"]["scenes"]]
                issues = [] if actions == ["小明取出密信。", "小明烧毁密信。"] else [
                    "P001 场次1、2 分别缺少取出密信和烧毁密信的动作",
                ]
                return schema(checked_refs=refs, issues=issues)
            repair_schemas.append(schema)
            if schema is ScreenplayScene:
                return schema.model_validate(fixed["scenes"][0])
            return schema.model_validate(bad if len(repair_schemas) == 1 else fixed)

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": bad, "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["repair_rounds"] == 2
    assert [scene["action"] for scene in saved["content"]["scenes"]] == [
        "小明取出密信。", "小明烧毁密信。",
    ]
    assert ScreenplayScene not in repair_schemas


@pytest.mark.parametrize("stage", ["analysis", "screenplay", "review", "repair", "save"])
def test_提取期间取消_不再调用模型或写入剧本(writing_job_services, monkeypatch, stage):
    s = writing_job_services
    service = s["writing"]
    before = service.update_screenplay(s["chapter"]["id"], {"content": _content()})
    original, config = service._provider(None)
    calls_after_cancel = []
    cancelled = False
    task_id = ""

    def cancel():
        nonlocal cancelled
        s["jobs"].cancel(task_id)
        cancelled = True

    class Provider:
        async def generate_json(self, **values):
            if cancelled:
                calls_after_cancel.append(values["system_prompt"])
            schema = values["schema"]
            current_stage = (
                "analysis" if schema is NovelAnalysisOutput else
                "review" if schema is StoryReviewOutput else
                "screenplay" if values["system_prompt"] == load_prompt("screenplay") else "repair"
            )
            if current_stage == stage and not cancelled:
                cancel()
            if schema is NovelAnalysisOutput:
                return await original.generate_json(**values)
            if schema is StoryReviewOutput:
                refs = [item["ref"] for item in json.loads(values["user_prompt"])["items"]]
                return schema(
                    checked_refs=refs,
                    issues=["P001 缺少取信动作"] if stage == "repair" else [],
                )
            return schema.model_validate({**_content(), "title": "不应保存的生成结果"})

    monkeypatch.setattr(service, "_provider", lambda _: (Provider(), config))
    if stage == "save":
        original_save = service._save_content

        def save(**values):
            if values["table"].name == "screenplay":
                cancel()
            return original_save(**values)

        monkeypatch.setattr(service, "_save_content", save)
    queued = service.queue_screenplay(s["chapter"]["id"], {})
    task_id = queued["id"]
    s["repository"].set_status(task_id, "running")
    result = asyncio.run(service.handle_screenplay(s["repository"].require(task_id)))
    saved = service.get_screenplay(s["chapter"]["id"])
    assert cancelled is True
    assert result["skipped"] is True
    assert s["repository"].require(task_id)["status"] == "cancelled"
    assert saved["status"] == "failed"
    assert saved["revision"] == before["revision"]
    assert saved["content"] == before["content"]
    assert saved["error"] == "关联任务已取消"
    assert calls_after_cancel == []


@pytest.mark.parametrize("mode", ["analysis", "screenplay", "scene"])
@pytest.mark.parametrize("provider_fails", [False, True])
def test_取消后立即重提_旧任务返回或报错不影响新任务(
    writing_job_services, monkeypatch, mode, provider_fails,
):
    s = writing_job_services
    service = s["writing"]
    before = service.update_screenplay(s["chapter"]["id"], {"content": _content()})
    queue, handler = {
        "analysis": (service.queue_analysis, service.handle_analysis),
        "screenplay": (service.queue_screenplay, service.handle_screenplay),
        "scene": (service.queue_screenplay_scene, service.handle_screenplay_scene),
    }[mode]
    options = {"scene_no": 1} if mode == "scene" else {}
    original_resolve = service._provider
    original, config = original_resolve(None)
    queued = queue(s["chapter"]["id"], options)
    new_jobs = []
    calls = []

    class Provider:
        async def generate_json(self, **values):
            calls.append(values["schema"])
            s["jobs"].cancel(queued["id"])
            new_jobs.append(queue(s["chapter"]["id"], options))
            if provider_fails:
                raise RuntimeError("已取消请求的迟到异常")
            return await original.generate_json(**values)

    monkeypatch.setattr(service, "_provider", lambda _: (Provider(), config))
    s["repository"].set_status(queued["id"], "running")
    result = asyncio.run(handler(s["repository"].require(queued["id"])))
    assert result["skipped"] is True
    assert len(calls) == 1
    assert len(new_jobs) == 1
    assert s["repository"].require(queued["id"])["status"] == "cancelled"
    assert s["repository"].require(new_jobs[0]["id"])["status"] == "queued"
    getter = service.get_analysis if mode == "analysis" else service.get_screenplay
    assert getter(s["chapter"]["id"])["status"] == "generating"
    assert service.get_screenplay(s["chapter"]["id"])["content"] == before["content"]

    monkeypatch.setattr(service, "_provider", original_resolve)
    s["repository"].set_status(new_jobs[0]["id"], "running")
    result = asyncio.run(handler(s["repository"].require(new_jobs[0]["id"])))
    assert "skipped" not in result
    assert getter(s["chapter"]["id"])["status"] == "ready"


@pytest.mark.parametrize("manual_edit", [False, True])
def test_已取消任务迟到启动_不撤销新任务的生成状态(
    writing_job_services, monkeypatch, manual_edit,
):
    s = writing_job_services
    service = s["writing"]
    service.update_screenplay(s["chapter"]["id"], {"content": _content()})
    queued = service.queue_screenplay(s["chapter"]["id"], {})
    s["jobs"].cancel(queued["id"])
    newer = service.queue_screenplay(s["chapter"]["id"], {})
    if manual_edit:
        service.update_screenplay(s["chapter"]["id"], {"content": _content(emotion="紧张")})
    before = service.get_screenplay(s["chapter"]["id"])

    def unexpected_provider(_provider_id):
        pytest.fail("已取消任务不应调用供应商")

    monkeypatch.setattr(service, "_provider", unexpected_provider)
    result = asyncio.run(service.handle_screenplay(s["repository"].require(queued["id"])))
    assert result["skipped"] is True
    assert service.get_screenplay(s["chapter"]["id"]) == before
    assert service.get_analysis(s["chapter"]["id"])["status"] == "generating"
    assert s["repository"].require(newer["id"])["status"] == "queued"


@pytest.mark.parametrize("cancel_in_second_batch", [False, True])
def test_分批复核中取消_停止后续对白及段落复核(
    writing_job_services, monkeypatch, cancel_in_second_batch,
):
    s = writing_job_services
    service = s["writing"]
    source = '小明说：“烧掉。”随后取出密信烧毁。' * 200
    s["chapters"].update(s["chapter"]["id"], {"source_text": source})
    refs = [item["source_ref"] for item in screenplay_source_passages(source)]
    assert len(refs) > 4
    service.update_screenplay(s["chapter"]["id"], {"content": _content(source_refs=refs)})
    original, config = service._provider(None)
    queued = service.queue_screenplay(s["chapter"]["id"], {})
    review_calls = []

    class Provider:
        async def generate_json(self, **values):
            schema = values["schema"]
            if schema is NovelAnalysisOutput:
                return await original.generate_json(**values)
            if schema is StoryReviewOutput:
                review_calls.append(len(review_calls) + 1)
                if len(review_calls) == (2 if cancel_in_second_batch else 1):
                    s["jobs"].cancel(queued["id"])
                batch = [item["ref"] for item in json.loads(values["user_prompt"])["items"]]
                return schema(checked_refs=batch, issues=[], dialogue_checked_refs=batch)
            return schema.model_validate(_content(source_refs=refs))

    monkeypatch.setattr(service, "_provider", lambda _: (
        Provider(), {**config, "adapter": "openai_compatible"},
    ))
    result = asyncio.run(service.handle_screenplay(s["repository"].require(queued["id"])))
    assert result["skipped"] is True
    assert review_calls == ([1, 2] if cancel_in_second_batch else [1])
    assert service.get_screenplay(s["chapter"]["id"])["status"] == "failed"
    assert s["repository"].require(queued["id"])["status"] == "cancelled"

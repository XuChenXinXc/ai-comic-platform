from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import pytest
from test_screenplay_review_pipeline import _content, _provider

from app.schemas import ScreenplayOutput, StoryReviewOutput
from app.services.errors import ServiceError
from app.services.writing_service import screenplay_source_passages


def test_复核通过后原样保存与确认_不重复调用模型(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    first = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed",
    })
    provider = _provider(s, monkeypatch, reviews=[RuntimeError("不得重复调用")], repairs=[])
    ready = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": first["content"], "status": "ready", "expected_revision": first["revision"],
    })
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": ready["content"], "status": "confirmed", "expected_revision": ready["revision"],
    })
    assert confirmed["status"] == "confirmed"
    assert confirmed["source_review_signature"] == first["source_review_signature"]
    assert provider.calls == []


@pytest.mark.parametrize("change", ["source", "screenplay"])
def test_复核通过后原文或剧本变化_必须重新复核(extraction_chain_services, monkeypatch, change):
    s = extraction_chain_services
    confirmed = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed",
    })
    content = deepcopy(confirmed["content"])
    if change == "source":
        s["chapters"].update(s["chapter"]["id"], {"source_text": "小明收到密信后藏起密信。"})
    else:
        content["scenes"][0]["action"] = "小明藏起密信。"
    provider = _provider(s, monkeypatch, reviews=[RuntimeError("复核服务离线")], repairs=[])
    with pytest.raises(ServiceError, match="复核服务离线"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": content, "status": "confirmed", "expected_revision": confirmed["revision"],
        })
    assert provider.review_count == 2
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["requires_source_review"] is True


def test_修复持续退化_保留问题较少的版本并回传修订号(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    versions = {
        "初稿": ["P001 缺取信", "P001 缺烧信"],
        "较好稿": ["P001 缺烧信"],
        "退化稿": ["P001 缺取信", "P001 缺烧信", "P001 错误增加情节"],
    }
    repairs = []

    class Provider:
        async def generate_json(self, **values):
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                action = payload["screenplay"]["scenes"][0]["action"]
                return StoryReviewOutput(checked_refs=["P001"], issues=versions[action])
            repairs.append(values["user_prompt"])
            return ScreenplayOutput.model_validate(_content(
                action="较好稿" if len(repairs) == 1 else "退化稿",
            ))

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="已保留此前较好的版本") as exc:
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(action="初稿"), "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["status"] == "ready"
    assert saved["content"]["scenes"][0]["action"] == "较好稿"
    assert "候选稿已被拒绝" in repairs[-1]
    assert exc.value.data["saved_screenplay"]["revision"] == saved["revision"]
    assert saved["source_review_signature"] == ""


def test_已修复事实换措辞再次回退_按原文证据拒绝退化稿(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    repair_count = 0

    class Provider:
        async def generate_json(self, **values):
            nonlocal repair_count
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                action = payload["screenplay"]["scenes"][0]["action"]
                findings = []
                for token, quote, issue in (
                    ("取出", "小明取出密信", "P001 场次1 " + (
                        "缺少取信动作" if repair_count == 0 else "尚未落实取出密信的事实"
                    )),
                    ("烧毁", "随后烧毁密信", "P001 场次1 缺少烧信动作"),
                ):
                    if token not in action:
                        findings.append({
                            "issue": issue, "ref": "P001", "scene_no": 1, "kind": "missing",
                            "severity": "error", "source_quote": quote, "screenplay_quote": "",
                        })
                return StoryReviewOutput.model_validate({
                    "checked_refs": ["P001"], "issues": [item["issue"] for item in findings],
                    "findings": findings,
                }, context={"screenplay_review": payload})
            repair_count += 1
            return ScreenplayOutput.model_validate(_content(action=(
                "小明取出密信。" if repair_count == 1 else "小明烧毁密信。"
            )))

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    with pytest.raises(ServiceError, match="已解决的问题回退"):
        s["writing"].update_screenplay(s["chapter"]["id"], {
            "content": _content(action="小明坐在原地。"), "status": "confirmed",
        })
    saved = s["writing"].get_screenplay(s["chapter"]["id"])
    assert saved["content"]["scenes"][0]["action"] == "小明取出密信。"
    assert saved["status"] == "ready"
    assert saved["requires_source_review"] is True


def test_复核仅有有证据的不确定建议_不触发剧情重写(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    issue = "P001 场次1 可以调整文风"
    calls = []

    class Provider:
        async def generate_json(self, **values):
            calls.append(values)
            assert values["schema"] is StoryReviewOutput
            payload = json.loads(values["user_prompt"])
            return StoryReviewOutput.model_validate({
                "checked_refs": ["P001"], "issues": [issue], "findings": [{
                    "issue": issue, "ref": "P001", "scene_no": 1, "kind": "style",
                    "severity": "warning", "source_quote": "小明取出密信",
                    "screenplay_quote": "小明取出密信",
                }],
            }, context={"screenplay_review": payload})

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (Provider(), {"params": {}}))
    saved = s["writing"].update_screenplay(s["chapter"]["id"], {
        "content": _content(), "status": "confirmed",
    })
    assert saved["status"] == "confirmed"
    assert saved["repair_rounds"] == 0
    assert len(calls) == 1


def test_相同剧本复用分批复核_远端场次修改仍完整复检(extraction_chain_services, monkeypatch):
    s = extraction_chain_services
    source = "\n\n".join((f"小明在第{index}处核对密信。" * 30) for index in range(1, 10))
    s["chapters"].update(s["chapter"]["id"], {"source_text": source})
    chapter = s["writing"]._chapter(s["chapter"]["id"])
    passages = screenplay_source_passages(source)
    assert len(passages) == 9
    content = _content()
    content["scenes"] = [
        {**content["scenes"][0], "scene_no": index, "source_refs": [item["source_ref"]]}
        for index, item in enumerate(passages, 1)
    ]
    calls = []

    class Provider:
        async def generate_json(self, **values):
            payload = json.loads(values["user_prompt"])
            calls.append(payload["target_refs"])
            return StoryReviewOutput(checked_refs=payload["target_refs"], issues=[])

    monkeypatch.setattr(s["writing"], "_provider", lambda _: (
        Provider(), {"params": {}, "adapter": "mock"},
    ))
    cache = {}
    assert asyncio.run(s["writing"]._fetch_source_review_issues(
        chapter, content, review_cache=cache,
    )) == []
    assert len(calls) == 3
    assert asyncio.run(s["writing"]._fetch_source_review_issues(
        chapter, content, review_cache=cache,
    )) == []
    assert len(calls) == 3
    content["scenes"][0]["action"] = "小明核对第一处密信后收好。"
    assert asyncio.run(s["writing"]._fetch_source_review_issues(
        chapter, content, review_cache=cache,
    )) == []
    assert len(calls) == 6
    assert calls[3:] == [["P001", "P002", "P003", "P004"],
                         ["P005", "P006", "P007", "P008"], ["P009"]]

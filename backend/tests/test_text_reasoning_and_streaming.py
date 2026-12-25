from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
import requests
from pydantic import BaseModel, Field, ValidationError
from test_text_provider_compatibility import _provider

from app import schemas
from app.providers.base import ProviderError
from app.providers.text import OpenAICompatibleTextProvider
from app.providers.text import openai_compatible as text_adapter
from app.providers.text.parameters import schema_instructions
from app.schemas import ProviderConfig, StoryReviewOutput


@pytest.mark.parametrize(("schema_name", "effort", "tokens"), [
    ("NovelAnalysisOutput", "high", 8192),
    ("ScreenplayOutput", "high", 16384),
    ("ScreenplayScene", "high", 8192),
    ("StoryReviewOutput", "high", 8192),
    ("AssetExtractionOutput", "low", 16384),
    ("AssetPromptOutput", "medium", 8192),
    ("ShotExtractionOutput", "none", 16384),
    ("ShotBeatPlanOutput", "low", 12288),
    ("ShotStagingOutput", "medium", 8192),
    ("ShotReviewPatchOutput", "high", 8192),
    ("ShotImagePromptOutput", "medium", 8192),
    ("ShotVideoPromptOutput", "high", 8192),
    ("ShotDirectorPlanOutput", "high", 8192),
    ("ShotVideoPromptOptimizeOutput", "medium", 8192),
    ("ShotContinuityPairOutput", "high", 8192),
    ("BatchRefinedPromptsOutput", "medium", 16384),
    ("ShotQualityFixOutput", "high", 8192),
    ("KeyframeQaOutput", "high", 8192),
])
def test_各文字任务_发送对应思考强度与输出预算(monkeypatch, schema_name, effort, tokens):
    provider = _provider()
    payloads = []

    async def request(*_args, **kwargs):
        payloads.append(kwargs["json"])
        return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider, "_request_json", request)
    asyncio.run(provider._complete([], getattr(schemas, schema_name), {}))
    assert payloads[0]["reasoning_effort"] == effort
    assert payloads[0]["max_tokens"] == tokens


def test_任务显式参数_覆盖接口默认且不发送两种预算(monkeypatch):
    provider = _provider()
    provider.config.params = {"reasoning_effort": "low", "max_tokens": 32768}
    payloads = []

    async def request(*_args, **kwargs):
        payloads.append(kwargs["json"])
        return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider, "_request_json", request)
    asyncio.run(provider._complete([], schemas.ScreenplayOutput, {
        "reasoning_effort": "high", "max_completion_tokens": 24576,
    }))
    assert payloads[0]["reasoning_effort"] == "high"
    assert payloads[0]["max_completion_tokens"] == 24576
    assert "max_tokens" not in payloads[0]


class _Answer(BaseModel):
    answer: str


def test_JSON修复_保留显式预算和思考强度(monkeypatch):
    provider = _provider()
    provider.config.params = {"max_completion_tokens": 32768, "reasoning_effort": "medium"}
    payloads = []

    async def request(*_args, **kwargs):
        payloads.append(kwargs["json"].copy())
        content = '{"answer":' if len(payloads) == 1 else '{"answer":"完整答案"}'
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider, "_request_json", request)
    result = asyncio.run(provider.generate_json(
        system_prompt="返回完整答案", user_prompt="测试", schema=_Answer, params={},
    ))
    assert result.answer == "完整答案"
    assert [item["max_completion_tokens"] for item in payloads] == [32768, 32768]
    assert [item["reasoning_effort"] for item in payloads] == ["medium", "medium"]
    assert all("max_tokens" not in item for item in payloads)


class _StreamResponse:
    headers = {"Content-Type": "text/event-stream"}

    def __init__(self, events, error=None):
        self.events, self.error, self.closed = events, error, False

    def iter_lines(self):
        for event in self.events:
            if isinstance(event, bytes):
                yield event
            else:
                yield b"data: " + json.dumps(event, ensure_ascii=False).encode("utf-8")
        if self.error:
            raise self.error

    def close(self):
        self.closed = True


def _delta(content=None, finish_reason=None, **values):
    return {"choices": [{
        "index": 0, "delta": {"content": content, **values}, "finish_reason": finish_reason,
    }]}


def test_流式思考与正文_收齐结束标记后才返回且不泄露思考内容(monkeypatch):
    provider = OpenAICompatibleTextProvider(ProviderConfig(
        id="stream", kind="text", adapter="openai_compatible",
        base_url="https://api.deepinfra.com/v1", model="deepseek-test", max_retries=0,
        params={"supports_vision": True},
    ))
    response = _StreamResponse([
        b": keep-alive", _delta(reasoning_content="内部思考"),
        _delta('{"answer":"完'), _delta('整答案"}'),
        _delta(finish_reason="stop"), b"data: [DONE]",
    ])
    requests_sent = []

    def request(*_args, **kwargs):
        requests_sent.append(kwargs)
        return response

    monkeypatch.setattr(provider, "_request", request)
    result = asyncio.run(provider.generate_json(
        system_prompt="测试", user_prompt="测试", schema=_Answer, params={},
    ))
    assert result.answer == "完整答案"
    assert requests_sent[0]["stream"] is True
    assert requests_sent[0]["json"]["stream"] is True
    assert "supports_vision" not in requests_sent[0]["json"]
    assert response.closed is True


@pytest.mark.parametrize(("events", "error", "message"), [
    ([_delta('{"answer":"部分"}')], None, "未正常结束"),
    ([_delta('{"answer":"部分"}'), b"data: [DONE]"], None, "未正常结束"),
    ([b"data: malformed"], None, "格式错误"),
    ([{"error": {"message": "上游故障"}}], None, "报告错误"),
    ([_delta('{"answer":"部分"}')], requests.ConnectionError(), "响应中断"),
    ([_delta('{"answer":"部分"}', "length"), b"data: [DONE]"], None, "输出被截断"),
])
def test_流式响应不完整_报错且拒绝部分结果(monkeypatch, events, error, message):
    provider = _provider()
    provider.config.max_retries = 0
    response = _StreamResponse(events, error)
    monkeypatch.setattr(provider, "_request", lambda *_args, **_kwargs: response)
    with pytest.raises(ProviderError, match=message):
        asyncio.run(provider.generate_json(
            system_prompt="测试", user_prompt="测试", schema=_Answer, params={"stream": True},
        ))
    assert response.closed is True


@pytest.mark.parametrize(("finish_reason", "message"), [
    ("length", "输出被截断"), ("content_filter", "未正常完成"),
    ("error", "未正常完成"), ("cancelled", "未正常完成"),
])
def test_非空正文仍标记未完成_不得因JSON合法而接受(monkeypatch, finish_reason, message):
    provider = _provider()
    provider.config.max_retries = 0

    async def request(*_args, **_kwargs):
        return {"choices": [{
            "message": {"content": '{"answer":"仅完成前半部分"}'}, "finish_reason": finish_reason,
        }]}

    monkeypatch.setattr(provider, "_request_json", request)
    with pytest.raises(ProviderError, match=message):
        asyncio.run(provider.generate_json(
            system_prompt="测试", user_prompt="测试", schema=_Answer, params={},
        ))


@pytest.mark.parametrize("raw", [
    '[{"answer":"已完成第一条"},',
    '{"answer":"已有正文","missing":[{"key":"仅一项"},',
])
def test_外层JSON截断_不得提取完整内层对象冒充全部结果(raw):
    with pytest.raises(json.JSONDecodeError):
        OpenAICompatibleTextProvider._parse_json(raw)


def _review_payload():
    return {
        "items": [{"ref": "P001", "text": "小明取出密信，随后烧毁密信。"}],
        "target_refs": ["P001"],
        "screenplay": {"scenes": [{"scene_no": 1, "action": "小明坐在原地。"}]},
    }


def _finding(**changes):
    return {
        "issue": "P001 场次1 缺少烧信动作", "ref": "P001", "scene_no": 1,
        "kind": "missing", "severity": "error", "source_quote": "随后烧毁密信",
        "screenplay_quote": "", **changes,
    }


@pytest.mark.parametrize(("changes", "message"), [
    ({"source_quote": "小明从未见过密信"}, "逐字引用"),
    ({"scene_no": 99}, "不存在的场次"),
    ({"ref": "P999"}, "真实段落"),
    ({"kind": "style"}, "只能标记为 warning"),
    ({"kind": "uncertain"}, "只能标记为 warning"),
    ({"kind": "contradiction"}, "必须提供"),
    ({"kind": "speaker", "screenplay_quote": "小明说他烧毁了信"}, "实际内容"),
])
def test_复核证据无效_拒绝据此修改剧本(changes, message):
    with pytest.raises(ValidationError, match=message):
        StoryReviewOutput.model_validate({
            "checked_refs": ["P001"], "issues": [_finding()["issue"]],
            "findings": [_finding(**changes)],
        }, context={"screenplay_review": _review_payload()})


def test_真实复核返回无证据结论_反馈原因后重新生成完整复核(monkeypatch):
    provider = _provider()
    payloads = []

    async def request(*_args, **kwargs):
        payloads.append(kwargs["json"])
        result = {"checked_refs": ["P001"], "issues": [_finding()["issue"]]}
        if len(payloads) == 2:
            result["findings"] = [_finding()]
        return {"choices": [{
            "message": {"content": json.dumps(result, ensure_ascii=False)}, "finish_reason": "stop",
        }]}

    monkeypatch.setattr(provider, "_request_json", request)
    result = asyncio.run(provider.generate_json(
        system_prompt="对照原文检查", user_prompt=json.dumps(_review_payload(), ensure_ascii=False),
        schema=StoryReviewOutput, params={},
    ))
    assert result.findings[0].source_quote == "随后烧毁密信"
    assert len(payloads) == 2
    assert "不能用无证据的判断修改剧本" in payloads[1]["messages"][-1]["content"]


@pytest.mark.parametrize(
    ("field", "screenplay_quote", "kind"),
    [
        ("prop_names", '"prop_names": ["马克杯"]', "prop"),
        ("character_names", 'character_names: ["苏棠"]', "identity"),
        ("action", "苏棠取出玻璃杯。", "continuity"),
    ],
)
def test_分镜复核_镜头字段原文可作为逐字引文(field, screenplay_quote, kind):
    payload = {
        "screenplay": {"scenes": [{"scene_no": 1, "action": "苏棠取出玻璃杯。"}]},
        "items": [{"ref": "shot:1", "shot": {
            "scene_no": 1,
            "action": "苏棠取出玻璃杯。",
            "prop_names": ["马克杯"],
            "character_names": ["苏棠"],
        }}],
    }
    issue = f"镜头1的 {field} 有问题。"

    output = StoryReviewOutput.model_validate({
        "checked_refs": ["shot:1"],
        "issues": [issue],
        "findings": [{
            "issue": issue,
            "ref": "shot:1",
            "scene_no": 1,
            "kind": kind,
            "severity": "error",
            "source_quote": "苏棠取出玻璃杯。",
            "screenplay_quote": screenplay_quote,
        }],
    }, context={"shot_review": payload})

    assert output.findings[0].screenplay_quote == screenplay_quote


def test_分镜复核证据失败_修复提示要求复制镜头字段(monkeypatch):
    provider = _provider()
    payload = {
        "screenplay": {"scenes": [{"scene_no": 1, "action": "苏棠取出玻璃杯。"}]},
        "items": [{"ref": "shot:1", "shot": {
            "scene_no": 1,
            "action": "苏棠取出玻璃杯。",
            "prop_names": ["马克杯"],
        }}],
    }
    issue = "镜头1的 prop_names 含马克杯，但动作只使用玻璃杯。"
    invalid = {
        "checked_refs": ["shot:1"],
        "issues": [issue],
        "findings": [{
            "issue": issue,
            "ref": "shot:1",
            "scene_no": 1,
            "kind": "prop",
            "severity": "error",
            "source_quote": "苏棠取出玻璃杯。",
            "screenplay_quote": "马克杯无因出现",
        }],
    }
    valid = deepcopy(invalid)
    valid["findings"][0]["screenplay_quote"] = '"prop_names": ["马克杯"]'
    payloads = []

    async def request(*_args, **kwargs):
        payloads.append(kwargs["json"])
        result = invalid if len(payloads) == 1 else valid
        return {"choices": [{
            "message": {"content": json.dumps(result, ensure_ascii=False)},
            "finish_reason": "stop",
        }]}

    monkeypatch.setattr(provider, "_request_json", request)
    result = asyncio.run(provider.generate_json(
        system_prompt="分镜复核",
        user_prompt=json.dumps(payload, ensure_ascii=False),
        schema=StoryReviewOutput,
        params={},
    ))

    assert result.findings[0].screenplay_quote == '"prop_names": ["马克杯"]'
    assert len(payloads) == 2
    repair_prompt = payloads[1]["messages"][-1]["content"]
    assert "prop_names" in repair_prompt
    assert "逐字复制" in repair_prompt


def test_压缩Schema_保留标题字段约束与默认值数据():
    class Document(BaseModel):
        title: str = Field(min_length=3)
        metadata: dict = {"title": "默认标题"}

    compact = json.loads(schema_instructions(Document))
    assert "title" not in compact
    assert compact["properties"]["title"]["minLength"] == 3
    assert compact["properties"]["metadata"]["default"] == {"title": "默认标题"}
    assert compact["required"] == ["title"]
    assert len(schema_instructions(Document)) < len(json.dumps(Document.model_json_schema()))


def test_合并复核缺少对白凭据_不得仅凭剧情覆盖通过(monkeypatch):
    provider = _provider()
    payload = _review_payload()
    payload["dialogue_target_refs"] = ["P001"]
    responses = []

    async def request(*_args, **kwargs):
        responses.append(kwargs["json"])
        result = {"checked_refs": ["P001"], "issues": []}
        if len(responses) == 2:
            result["dialogue_checked_refs"] = ["P001"]
        return {"choices": [{
            "message": {"content": json.dumps(result)}, "finish_reason": "stop",
        }]}

    monkeypatch.setattr(provider, "_request_json", request)
    result = asyncio.run(provider.generate_json(
        system_prompt="剧情和对白同时核对", user_prompt=json.dumps(payload),
        schema=StoryReviewOutput, params={},
    ))
    assert result.dialogue_checked_refs == ["P001"]
    assert len(responses) == 2
    assert "对白专项核对必须逐段完成" in responses[1]["messages"][-1]["content"]


def test_慢请求日志_记录耗时而不记录正文或敏感扩展字段(monkeypatch, caplog):
    provider = _provider()
    times = iter([0, 35])
    monkeypatch.setattr(text_adapter, "time", SimpleNamespace(perf_counter=lambda: next(times)))

    async def request(*_args, **_kwargs):
        return {"choices": [{
            "message": {"content": '{"answer":"私有小说正文"}'}, "finish_reason": "stop",
        }], "usage": {"total_tokens": 100, "private": "不应进入日志的密钥"}}

    monkeypatch.setattr(provider, "_request_json", request)
    asyncio.run(provider.generate_json(
        system_prompt="不得记录的系统提示", user_prompt="不得记录的用户正文",
        schema=_Answer, params={},
    ))
    assert "elapsed=35.00s" in caplog.text
    assert "total_tokens" in caplog.text
    assert "私有小说正文" not in caplog.text
    assert "不得记录的系统提示" not in caplog.text
    assert "不得记录的用户正文" not in caplog.text
    assert "不应进入日志的密钥" not in caplog.text


def test_官方DeepSeek非思考提取_使用原生关闭字段(monkeypatch):
    provider = _provider()
    provider.config.base_url = "https://api.deepseek.com/v1"
    payloads = []

    async def request(*_args, **kwargs):
        payloads.append(kwargs["json"])
        return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider, "_request_json", request)
    asyncio.run(provider._complete([], schemas.ShotExtractionOutput, {"stream": False}))
    assert payloads[0]["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in payloads[0]


@pytest.mark.parametrize(
    "transport_exc",
    [
        requests.exceptions.SSLError(
            "HTTPSConnectionPool(host='api.openkodo.ai', port=443): Max retries exceeded "
            "(Caused by SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] "
            "EOF occurred in violation of protocol (_ssl.c:1006)')))"
        ),
        requests.exceptions.ProxyError("Unable to connect to proxy"),
        requests.exceptions.ConnectTimeout("connect timed out"),
        requests.exceptions.ChunkedEncodingError("Connection broken"),
    ],
)
def test_文字模型传输层瞬时故障_按max_retries重试并恢复(monkeypatch, transport_exc):
    provider = OpenAICompatibleTextProvider(
        ProviderConfig(
            id="text-openkodo",
            kind="text",
            adapter="openai_compatible",
            base_url="https://api.openkodo.ai/v1",
            model="deepseek-v4.1-flash-1214",
            max_retries=2,
            params={"supports_vision": True},
        )
    )
    ok = requests.Response()
    ok.status_code = 200
    ok._content = json.dumps(
        {"choices": [{"message": {"content": '{"answer":"ok"}'}, "finish_reason": "stop"}]}
    ).encode("utf-8")
    ok.headers["Content-Type"] = "application/json"
    calls = 0

    def fake_request(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise transport_exc
        return ok

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(requests, "request", fake_request)
    monkeypatch.setattr(text_adapter.asyncio, "sleep", no_sleep)

    result = asyncio.run(
        provider.generate_json(
            system_prompt="测试", user_prompt="测试", schema=_Answer, params={},
        )
    )
    assert result.answer == "ok"
    assert calls == 2


def test_文字模型显式禁用retry_unsafe_methods时_不重试SSLError(monkeypatch):
    provider = OpenAICompatibleTextProvider(
        ProviderConfig(
            id="text-no-retry",
            kind="text",
            adapter="openai_compatible",
            base_url="https://api.openkodo.ai/v1",
            model="deepseek-v4.1-flash-1214",
            max_retries=2,
            params={"retry_unsafe_methods": False},
        )
    )
    calls = 0

    def fake_request(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise requests.exceptions.SSLError("SSLEOFError UNEXPECTED_EOF_WHILE_READING")

    monkeypatch.setattr(requests, "request", fake_request)
    with pytest.raises(ProviderError, match="UNEXPECTED_EOF_WHILE_READING"):
        asyncio.run(provider._complete([], _Answer, {}))
    assert calls == 1


def test_文字模型显式启用retry_unsafe_methods时_不与基类叠加双重重试(monkeypatch):
    provider = OpenAICompatibleTextProvider(
        ProviderConfig(
            id="text-explicit-retry",
            kind="text",
            adapter="openai_compatible",
            base_url="https://api.openkodo.ai/v1",
            model="deepseek-v4.1-flash-1214",
            max_retries=2,
            params={"retry_unsafe_methods": True},
        )
    )
    calls = 0

    def fake_request(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise requests.exceptions.SSLError("SSLEOFError UNEXPECTED_EOF_WHILE_READING")

    monkeypatch.setattr(requests, "request", fake_request)
    monkeypatch.setattr("app.providers.base.time.sleep", lambda _s: None)
    with pytest.raises(ProviderError, match="UNEXPECTED_EOF_WHILE_READING"):
        asyncio.run(provider._complete([], _Answer, {}))
    assert calls == 3


@pytest.mark.parametrize(
    "non_retryable_exc",
    [
        requests.exceptions.ReadTimeout("read timed out"),
        requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED: self-signed certificate"),
    ],
)
def test_文字模型非瞬时传输异常_不自动重试(monkeypatch, non_retryable_exc):
    provider = OpenAICompatibleTextProvider(
        ProviderConfig(
            id="text-non-retry",
            kind="text",
            adapter="openai_compatible",
            base_url="https://api.openkodo.ai/v1",
            model="deepseek-v4.1-flash-1214",
            max_retries=2,
        )
    )
    calls = 0

    def fake_request(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise non_retryable_exc

    monkeypatch.setattr(requests, "request", fake_request)
    with pytest.raises(ProviderError):
        asyncio.run(provider._complete([], _Answer, {}))
    assert calls == 1


def test_文字模型HTTP503网关异常_未显式开启retry_unsafe_methods时不自动重试(monkeypatch):
    provider = OpenAICompatibleTextProvider(
        ProviderConfig(
            id="text-503",
            kind="text",
            adapter="openai_compatible",
            base_url="https://api.openkodo.ai/v1",
            model="deepseek-v4.1-flash-1214",
            max_retries=2,
        )
    )
    failure = requests.Response()
    failure.status_code = 503
    failure.url = "https://api.openkodo.ai/v1/chat/completions"
    failure._content = b'{"error":{"message":"service busy"}}'
    failure.headers["Content-Type"] = "application/json"
    calls = 0

    def fake_request(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return failure

    monkeypatch.setattr(requests, "request", fake_request)
    with pytest.raises(ProviderError, match="HTTP 503"):
        asyncio.run(provider._complete([], _Answer, {}))
    assert calls == 1

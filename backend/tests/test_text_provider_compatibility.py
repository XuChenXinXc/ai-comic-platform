import asyncio
import json
from typing import Any

import pytest

from app.providers.text import OpenAICompatibleTextProvider
from app.schemas import (
    AssetExtractionOutput,
    AssetPromptOutput,
    BatchRefinedPromptsOutput,
    NovelAnalysisOutput,
    ProviderConfig,
    ScreenplayOutput,
)


def _provider() -> OpenAICompatibleTextProvider:
    return OpenAICompatibleTextProvider(
        ProviderConfig(
            id="text-real",
            kind="text",
            adapter="openai_compatible",
            base_url="https://example.invalid/v1",
            model="test-model",
        )
    )


def _response(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {"content": json.dumps(payload, ensure_ascii=False)},
                "finish_reason": "stop",
            }
        ]
    }


def _analysis_payload() -> dict[str, Any]:
    return {
        "summary": "林舟在雨中走进钟表店。",
        "genre": "情感悬疑",
        "time_period": "现代都市",
        "locations": ["青石巷"],
        "worldview": "时间与修复",
        "main_characters": ["林舟"],
        "character_relations": [],
        "core_conflict": "林舟面对父亲留下的真相。",
        "plot_structure": {"beginning": "相遇"},
        "emotion_curve": [],
        "foreshadowing": "钟表同时响起的诡异现象",
        "visualizable_content": ["钟表店"],
        "hard_to_visualize": [],
        "production_risks": [],
    }


def test_openai_compatible_normalizes_singleton_list_field_without_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider()
    calls: list[dict[str, Any]] = []

    async def fake_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["json"])
        return _response(_analysis_payload())

    monkeypatch.setattr(provider, "_request_json", fake_request)

    result = asyncio.run(
        provider.generate_json(
            system_prompt="分析小说",
            user_prompt="本章正文",
            schema=NovelAnalysisOutput,
            params={},
        )
    )

    assert result.foreshadowing == ["钟表同时响起的诡异现象"]
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("schema", "payload", "field", "expected"),
    [
        (
            AssetPromptOutput,
            {
                "prompt": "角色正面设定图",
                "negative_prompt": "模糊",
                "consistency_keywords": "黑色短发",
                "composition": "居中",
            },
            "consistency_keywords",
            ["黑色短发"],
        ),
        (
            BatchRefinedPromptsOutput,
            {"prompts": "镜头缓慢推进，人物停下观察。"},
            "prompts",
            ["镜头缓慢推进，人物停下观察。"],
        ),
    ],
)
def test_openai_compatible_normalizes_singleton_list_fields_for_other_steps(
    monkeypatch: pytest.MonkeyPatch,
    schema: type[Any],
    payload: dict[str, Any],
    field: str,
    expected: list[str],
) -> None:
    provider = _provider()

    async def fake_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return _response(payload)

    monkeypatch.setattr(provider, "_request_json", fake_request)

    result = asyncio.run(
        provider.generate_json(
            system_prompt="生成结构化结果",
            user_prompt="测试输入",
            schema=schema,
            params={},
        )
    )

    assert getattr(result, field) == expected


def test_openai_compatible_normalizes_single_scene_object_for_screenplay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider()
    payload = {
        "title": "钟表店",
        "logline": "林舟在钟表店发现父亲留下的录音。",
        "scenes": {
            "scene_no": 1,
            "scene_name": "青石巷钟表店",
            "time_weather": "傍晚，雨",
            "characters": ["林舟"],
            "objective": "寻找录音",
            "action": "林舟推门进入钟表店。",
            "dialogue": {"character": "林舟", "line": "有人吗？"},
            "narration": "雨声掩住了门轴声。",
            "emotion": "疑惑",
            "transition_to_next": "镜头切向柜台上的录音机。",
        },
    }

    async def fake_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return _response(payload)

    monkeypatch.setattr(provider, "_request_json", fake_request)

    result = asyncio.run(
        provider.generate_json(
            system_prompt="生成剧本",
            user_prompt="测试输入",
            schema=ScreenplayOutput,
            params={},
        )
    )

    assert len(result.scenes) == 1
    assert result.scenes[0].dialogue[0].speaker == "林舟"
    assert result.scenes[0].dialogue[0].text == "有人吗？"


def test_openai_compatible_extracts_string_segments_from_content_parts() -> None:
    payload = {"prompt": "清晰主体", "negative_prompt": "模糊"}

    result = OpenAICompatibleTextProvider._extract_content(
        {
            "choices": [
                {
                    "message": {
                        "content": [json.dumps(payload, ensure_ascii=False)],
                    }
                }
            ]
        }
    )

    assert result == json.dumps(payload, ensure_ascii=False)


def test_openai_compatible_parses_json_with_unescaped_control_characters() -> None:
    raw_with_control_chars = (
        '{\n'
        '  "summary": "室内设计师苏棠因频繁改\n稿对严苛的甲方顾工心生怨念。",\n'
        '  "genre": "都市职场 / 甜宠轻喜",\n'
        '  "time_period": "现代",\n'
        '  "locations": ["苏棠家", "公寓走廊"],\n'
        '  "worldview": "现代都市快节奏职场与紧密邻里环境。",\n'
        '  "main_characters": ["苏棠", "顾珩"],\n'
        '  "character_relations": [],\n'
        '  "core_conflict": "甲乙方职场矛盾与邻里身份的碰撞。",\n'
        '  "plot_structure": {"beginning": "改稿崩溃"},\n'
        '  "emotion_curve": [],\n'
        '  "foreshadowing": [],\n'
        '  "visualizable_content": ["深夜走廊"],\n'
        '  "hard_to_visualize": [],\n'
        '  "production_risks": []\n'
        '}'
    )
    parsed = OpenAICompatibleTextProvider._parse_json(raw_with_control_chars)
    assert parsed["summary"] == "室内设计师苏棠因频繁改\n稿对严苛的甲方顾工心生怨念。"
    assert parsed["genre"] == "都市职场 / 甜宠轻喜"


def test_openai_compatible_normalizes_keys_with_spaces_or_extra_whitespace() -> None:
    raw_payload = {
        "summary": "苏棠与顾珩的故事",
        "genre ": "都市言情 / 职场轻喜",
        "time_period": "现代都市 ",
        "locations": ["苏棠家", "公寓走廊"],
        " worldview": "当代高压职场环境",
        "main_characters": ["苏棠", "顾珩"],
        "character_ relations": [{"characters": ["苏棠", "顾珩"], "relation": "甲乙方"}],
        "key_props": [],
        "core_conflict": "职场矛盾",
        "plot_structure": {},
        "emotion_curve": [],
        "foreshadowing ": ["顾珩初次登门送外卖"],
        "visualizable_content": [],
        "hard_to_visualize": [],
        "production_risks": [],
    }

    normalized = OpenAICompatibleTextProvider._normalize_value(raw_payload, NovelAnalysisOutput)
    result = NovelAnalysisOutput.model_validate(normalized)

    assert result.genre == "都市言情 / 职场轻喜"
    assert result.worldview == "当代高压职场环境"
    assert result.foreshadowing == ["顾珩初次登门送外卖"]
    assert result.character_relations == [{"characters": ["苏棠", "顾珩"], "relation": "甲乙方"}]


def test_解析JSON_拒绝用半截字符串补成剧本() -> None:
    # 模拟模型输出在半截被截断（字符串未闭合、数组与大括号未闭合）
    truncated = (
        '{\n'
        '  "title": "隔壁邻居是甲方",\n'
        '  "logline": "职场拉锯故事",\n'
        '  "scenes": [\n'
        '    {\n'
        '      "scene_no": 1,\n'
        '      "scene_name": "苏棠家公寓客厅",\n'
        '      "action": "昏暗的客厅里，苏棠胸口剧烈起伏，双'
    )
    with pytest.raises(json.JSONDecodeError, match="Unterminated string"):
        OpenAICompatibleTextProvider._parse_json(truncated)


def test_openai_compatible_defaults_max_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()
    captured_payload = {}

    async def fake_request_json(method, path, **kwargs):
        nonlocal captured_payload
        captured_payload = kwargs.get("json", {})
        return _response(_analysis_payload())

    monkeypatch.setattr(provider, "_request_json", fake_request_json)
    asyncio.run(
        provider.generate_json(
            system_prompt="测试",
            user_prompt="测试",
            schema=NovelAnalysisOutput,
            params={},
        )
    )
    assert captured_payload.get("max_tokens") == 8192


@pytest.mark.parametrize(
    ("raw", "expected_key", "expected_val"),
    [
        (
            '```json {"name": "苏棠", "desc": "温婉清秀',
            "desc",
            "温婉清秀",
        ),
        (
            '{"name": "苏棠", "desc": "温婉清秀\\',
            "desc",
            "温婉清秀",
        ),
        (
            '{"name": "苏棠", "incomplete_key',
            "name",
            "苏棠",
        ),
        (
            '{"name": "苏棠", "appearance":',
            "appearance",
            "",
        ),
        (
            '{"name": "苏棠", }',
            "name",
            "苏棠",
        ),
        (
            '{"characters": [{"name": "苏棠"},',
            "characters",
            [{"name": "苏棠"}],
        ),
        (
            '```json {"name": "苏棠"}```',
            "name",
            "苏棠",
        ),
    ],
)
def test_解析JSON_仅兼容完整包裹与尾逗号而拒绝截断(
    raw: str, expected_key: str, expected_val: Any
) -> None:
    if raw not in ('{"name": "苏棠", }', '```json {"name": "苏棠"}```'):
        with pytest.raises(json.JSONDecodeError):
            OpenAICompatibleTextProvider._parse_json(raw)
    else:
        parsed = OpenAICompatibleTextProvider._parse_json(raw)
        assert parsed[expected_key] == expected_val


def test_openai_compatible_normalize_value_strips_strings_and_defaults_missing_lists() -> None:
    raw = {
        "characters": [
            {
                "prompt": "主角设定",
                "negative_prompt": "低画质",
                "consistency_keywords": ["黑发"],
                "composition": "居中",
                "name": "苏棠",
                "appearance": "清秀纤细",
                "importance": "\ncore\n",
            }
        ],
        # scenes and props omitted
    }
    normalized = OpenAICompatibleTextProvider._normalize_value(raw, AssetExtractionOutput)
    output = AssetExtractionOutput.model_validate(normalized)
    assert output.characters[0].name == "苏棠"
    assert output.characters[0].importance == "core"
    assert output.scenes == []
    assert output.props == []

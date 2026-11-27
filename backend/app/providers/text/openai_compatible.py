from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin
from urllib.parse import urlsplit

import requests
from pydantic import BaseModel, ValidationError

from app.schemas import ProviderConfig, StoryReviewOutput
from app.services.utils import utc_now

from ..base import HttpProviderBase, ProviderError, compress_reference_image
from .parameters import schema_instructions, text_task_params

logger = logging.getLogger(__name__)


def _error_types(exc: BaseException) -> str:
    types = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        types.append(type(exc).__name__)
        exc = exc.__cause__ or exc.__context__
    return ">".join(types)


class OpenAICompatibleTextProvider(HttpProviderBase):
    def __init__(self, config: ProviderConfig) -> None:
        super().__init__(config)

    @property
    def supports_vision(self) -> bool:
        """Provider 参数 supports_vision 为真时允许图片输入（视觉质检）。"""
        return str(self.config.params.get("supports_vision") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    async def generate_vision_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        images: list[Any],
        schema: type[BaseModel],
        params: dict[str, Any],
    ) -> BaseModel:
        """带图片输入的结构化生成（OpenAI 视觉格式）。

        images 为本地图片路径（Path）列表，压缩为 JPEG base64 data URL 后
        作为 image_url 内容块附加到用户消息，复用 generate_json 的 JSON
        修复流程。
        """
        from pathlib import Path

        content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for image in images:
            path = image if isinstance(image, Path) else Path(str(image))
            if not path.is_file():
                raise ProviderError(f"视觉输入图片不存在：{path}")
            encoded = base64.b64encode(
                compress_reference_image(path, max_side=1536)
            ).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                }
            )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ]
        repair_instruction = "上一次输出无法通过校验。请只返回修复后的完整 JSON 对象。"
        raw = await self._complete(
            messages,
            schema,
            params,
            json_response=True,
        )
        try:
            return self._validate_output(schema, raw, None)
        except (ValidationError, ValueError, json.JSONDecodeError) as first_error:
            repair_messages = [
                *messages,
                {"role": "assistant", "content": raw},
                {
                    "role": "user",
                    "content": f"{repair_instruction}\n校验错误：{first_error}",
                },
            ]
            repaired = await self._complete(
                repair_messages,
                schema,
                params,
                json_response=True,
            )
            try:
                return self._validate_output(schema, repaired, None)
            except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                summary = repaired.strip().replace("\n", " ")[:500]
                raise ProviderError(
                    f"文字 Provider 的视觉质检输出修复失败：{exc}；响应摘要：{summary}"
                ) from exc

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[BaseModel],
        params: dict[str, Any],
    ) -> BaseModel:
        plain_text_field = getattr(schema, "plain_text_output_field", None)
        validation_context = None
        if schema is StoryReviewOutput:
            review_payload = json.loads(user_prompt)
            if "target_refs" in review_payload:
                validation_context = {"screenplay_review": review_payload}
            elif review_payload.get("items") and all(
                str(item.get("ref", "")).startswith("shot:") for item in review_payload["items"]
            ):
                validation_context = {"shot_review": review_payload}
        if isinstance(plain_text_field, str):
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            repair_instruction = (
                "上一次输出无法通过校验。请只返回修复后的一句纯文本，"
                "不要输出 JSON、Markdown、标题或解释。"
            )
        else:
            plain_text_field = None
            messages = [
                {
                    "role": "system",
                    "content": (
                        f"{system_prompt}\n\n"
                        "只返回一个符合下列 JSON Schema 的 JSON 对象，不要输出 Markdown：\n"
                        f"{schema_instructions(schema)}"
                    ),
                },
                {"role": "user", "content": user_prompt},
            ]
            repair_instruction = "上一次输出无法通过校验。请只返回修复后的完整 JSON 对象。"
            if (
                schema is StoryReviewOutput
                and validation_context
                and "shot_review" in validation_context
            ):
                repair_instruction = (
                    "上一次分镜复核输出未通过证据校验。请只返回修复后的完整 JSON 对象。"
                    "【特别提醒】：screenplay_quote 绝对禁止包含你自己的问题分析或总结文字"
                    "（严禁写“镜头X的 prop_names 含XX”、“character_names 只有XX”这类话）！"
                    "必须只能是镜头本身的纯字段值，如直接填写 \"马克杯\"、\"苏棠\"、\"谢谢。\"，"
                    "或者严格带有字段名的 JSON 原文如 '\"prop_names\": [\"马克杯\"]'。"
                    "source_quote 必须从对应场次原文逐字复制。找不到逐字证据就删除该 "
                    "issue/finding，不要伪造。"
                )
        raw = await self._complete(
            messages,
            schema,
            params,
            json_response=plain_text_field is None,
        )
        try:
            return self._validate_output(
                schema, raw, plain_text_field, context=validation_context,
            )
        except (ValidationError, ValueError, json.JSONDecodeError) as first_error:
            repair_params = text_task_params(schema, self.config.params, params)
            repair_messages = [
                *messages,
                {"role": "assistant", "content": raw},
                {
                    "role": "user",
                    "content": f"{repair_instruction}\n校验错误：{first_error}",
                },
            ]
            repaired = await self._complete(
                repair_messages,
                schema,
                repair_params,
                json_response=plain_text_field is None,
            )
            try:
                return self._validate_output(
                    schema, repaired, plain_text_field, context=validation_context,
                )
            except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                summary = repaired.strip().replace("\n", " ")[:500]
                output_type = "纯文本" if plain_text_field else "结构化"
                raise ProviderError(
                    f"文字 Provider 的{output_type}输出修复失败：{exc}；响应摘要：{summary}"
                ) from exc

    async def _complete(
        self,
        messages: list[dict[str, Any]],
        schema: type[BaseModel],
        params: dict[str, Any],
        *,
        json_response: bool = True,
    ) -> str:
        options = text_task_params(schema, self.config.params, params)
        chat_path = str(options.pop("chat_path", "chat/completions"))
        model = str(options.pop("model", self.config.model))
        if (
            urlsplit(self.config.base_url).hostname == "api.deepseek.com"
            and options.get("reasoning_effort") == "none"
        ):
            options.pop("reasoning_effort")
            options.setdefault("thinking", {"type": "disabled"})
        headers = self._headers(options)
        headers.setdefault("Content-Type", "application/json")
        response_format = options.pop("response_format", {"type": "json_object"})
        # 请求行为控制键不进请求体，但要保留给 _request：
        # verify_ssl=False 必须继续生效（此前被 pop 后恒 True，自签证书渠道
        # 无法关闭校验）；retry_unsafe_methods 同理。
        control_options: dict[str, Any] = {}
        for control_key in ("headers", "verify_ssl", "retry_unsafe_methods", "supports_vision"):
            if control_key in options:
                control_options[control_key] = options.pop(control_key)
        payload: dict[str, Any] = {"model": model, "messages": messages, **options}
        if "max_tokens" not in payload and "max_completion_tokens" not in payload:
            payload["max_tokens"] = 8192
        if json_response and response_format:
            payload["response_format"] = response_format
        # 已知渠道使用流式传输，思考期间持续读取数据，沿用原有读取超时。
        use_stream = bool(payload.get("stream", False))
        if "stream" not in payload:
            use_stream = urlsplit(self.config.base_url).hostname in {
                "api.deepinfra.com", "api.deepseek.com",
            }
        if use_stream:
            payload["stream"] = True
        attempts = self.config.max_retries + 1
        last_reason = ""
        finish_reason = ""
        for attempt in range(attempts):
            started = time.perf_counter()
            try:
                if use_stream:
                    response = await asyncio.to_thread(
                        self._stream_response, chat_path, control_options, headers, payload,
                    )
                else:
                    response = await self._request_json(
                        "POST", chat_path, options=control_options,
                        headers=headers, json=payload,
                    )
            except ProviderError as exc:
                logger.warning(
                    "文字模型请求失败 at=%s stage=%s model=%s effort=%s elapsed=%.2fs cause=%s",
                    utc_now(), schema.__name__, model, payload.get("reasoning_effort"),
                    time.perf_counter() - started, _error_types(exc),
                )
                if "max_completion_tokens" in str(exc) and "max_tokens" in payload:
                    payload["max_completion_tokens"] = payload.pop("max_tokens")
                    continue
                raise
            extraction_error = ""
            try:
                content = self._extract_content(response)
            except ProviderError as exc:
                extraction_error = str(exc)
                content = ""
            finish_reason = self._finish_reason(response)
            elapsed = time.perf_counter() - started
            if elapsed >= 30:
                usage_metrics = response.get("usage")
                if not isinstance(usage_metrics, dict):
                    usage_metrics = {}
                logger.warning(
                    "文字模型慢请求 at=%s stage=%s model=%s effort=%s elapsed=%.2fs "
                    "timing=%s output_chars=%d finish=%s attempt=%d format_repair=%s usage=%s",
                    utc_now(), schema.__name__, model, payload.get("reasoning_effort"), elapsed,
                    response.get("_timing", {}), len(content), finish_reason, attempt + 1,
                    any(item.get("role") == "assistant" for item in messages),
                    {key: value for key, value in usage_metrics.items()
                     if key in {"prompt_tokens", "completion_tokens", "total_tokens"}
                     and isinstance(value, int)},
                )
            if content.strip():
                if finish_reason == "length":
                    if attempt < attempts - 1:
                        self._grow_output_budget(payload)
                        await asyncio.sleep(min(2**attempt * 0.5, 2))
                        continue
                    raise ProviderError(
                        "文字 Provider 输出被截断（finish_reason=length），未采用不完整内容；"
                        "请减少单次输出范围或检查输出预算"
                    )
                if finish_reason in {"content_filter", "error", "cancelled"}:
                    raise ProviderError(
                        f"文字 Provider 未正常完成（finish_reason={finish_reason}），未采用部分内容"
                    )
                return content
            last_reason = extraction_error or (
                f"返回空内容（finish_reason={finish_reason or '未知'}）"
            )
            if extraction_error and finish_reason:
                last_reason += f"（finish_reason={finish_reason}）"
            # 推理模型的思维链与正文共享单次输出预算，思维链吃满时正文为空
            # 且 finish_reason=length（DeepSeek 已知模式）：扩容后重试。
            if finish_reason == "length" and attempt < attempts - 1:
                self._grow_output_budget(payload)
                last_reason += "；已提高 max_tokens 重试"
            # 部分推理模型在长 prompt + json_object 组合下会返回空 content；
            # 后续尝试去掉 response_format（提示词本身已要求 JSON 输出）
            if json_response and payload.get("response_format"):
                payload.pop("response_format", None)
                last_reason += "；已尝试去掉 response_format"
            if attempt < attempts - 1:
                await asyncio.sleep(min(2**attempt * 0.5, 2))
        if finish_reason == "length":
            last_reason += "；模型输出预算被耗尽，可提高 Provider 配置中的 max_tokens 或更换模型"
        raise ProviderError(f"文字 Provider 返回空内容（已重试 {attempts} 次）：{last_reason}")

    def _stream_response(
        self, path: str, options: dict[str, Any], headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """收齐 SSE 正文后再校验；连接中断、缺少结束标记时不接受部分内容。"""
        started = time.perf_counter()
        response = self._request(
            "POST", self._url(path), options=options,
            headers=headers, json=payload, stream=True,
        )
        chunks: list[str] = []
        finish_reason = ""
        completed = False
        first_token = first_content = None
        usage: dict[str, Any] = {}
        try:
            if "text/event-stream" not in response.headers.get("Content-Type", ""):
                result = response.json()
                if not isinstance(result, dict):
                    raise ProviderError("文字 Provider 响应必须是 JSON 对象")
                return result
            for line in response.iter_lines():
                if not line or not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    completed = True
                    break
                event = json.loads(data)
                if not isinstance(event, dict):
                    raise ValueError("流式事件必须是对象")
                if event.get("error"):
                    raise ProviderError("文字 Provider 流式响应报告错误，未采用部分内容")
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                choices = event.get("choices") or []
                if not isinstance(choices, list):
                    raise ValueError("流式 choices 必须是数组")
                for choice in choices:
                    if not isinstance(choice, dict):
                        raise ValueError("流式 choice 必须是对象")
                    if choice.get("index", 0) != 0:
                        continue
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, dict):
                        raise ValueError("流式 delta 必须是对象")
                    content = delta.get("content")
                    if first_token is None and (content or delta.get("reasoning_content")):
                        first_token = round(time.perf_counter() - started, 3)
                    if first_content is None and content:
                        first_content = round(time.perf_counter() - started, 3)
                    if isinstance(content, str):
                        chunks.append(content)
                    elif isinstance(content, list):
                        chunks.extend(
                            item["text"] for item in content
                            if isinstance(item, dict) and isinstance(item.get("text"), str)
                        )
                    finish_reason = choice.get("finish_reason") or finish_reason
            if not completed or not finish_reason:
                raise ProviderError("文字 Provider 流式响应未正常结束，未采用部分内容")
        except (requests.RequestException, ValueError) as exc:
            logger.warning(
                "文字模型流式读取失败 elapsed=%.2fs first_token=%s first_content=%s cause=%s",
                time.perf_counter() - started, first_token, first_content,
                _error_types(exc),
            )
            raise ProviderError("文字 Provider 流式响应中断或格式错误，未采用部分内容") from exc
        finally:
            response.close()
        return {"_timing": {"first_token_sec": first_token, "first_content_sec": first_content},
                "usage": usage, "choices": [{
            "message": {"content": "".join(chunks)}, "finish_reason": finish_reason,
        }]}

    @staticmethod
    def _grow_output_budget(payload: dict[str, Any]) -> None:
        """扩大单次输出预算后重试（正文截断或思维链吃满预算时使用）。"""
        if "max_tokens" in payload:
            payload["max_tokens"] = min(int(payload["max_tokens"]) * 2, 65536)
        elif "max_completion_tokens" in payload:
            payload["max_completion_tokens"] = min(
                int(payload["max_completion_tokens"]) * 2, 65536
            )

    @classmethod
    def _validate_output(
        cls,
        schema: type[BaseModel],
        raw: str,
        plain_text_field: str | None,
        *, context: dict[str, Any] | None = None,
    ) -> BaseModel:
        if plain_text_field is not None:
            value = {plain_text_field: cls._parse_plain_text(raw, plain_text_field)}
        else:
            value = cls._parse_json(raw)
            value = cls._normalize_value(value, schema)
        return schema.model_validate(value, context=context)

    @classmethod
    def _normalize_dict_keys(
        cls, value: dict[str, Any], model: type[BaseModel] | None = None
    ) -> dict[str, Any]:
        cleaned_fields = (
            {re.sub(r"[\s_]+", "", fname).lower(): fname for fname in model.model_fields}
            if model is not None
            else {}
        )
        normalized: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(k, str):
                cleaned = re.sub(r"[\s_]+", "", k).lower()
                target_key = cleaned_fields.get(cleaned, k.strip())
                normalized[target_key] = v
            else:
                normalized[k] = v
        return normalized

    @classmethod
    def _normalize_value(cls, value: Any, annotation: Any) -> Any:
        if value is None:
            if cls._list_item_annotation(annotation) is not None:
                return []
            return None
        item_annotation = cls._list_item_annotation(annotation)
        if item_annotation is not None:
            values = value if isinstance(value, list) else [value]
            return [cls._normalize_value(item, item_annotation) for item in values]
        model = cls._model_annotation(annotation)
        if model is not None and isinstance(value, dict):
            normalized = cls._normalize_dict_keys(value, model)
            for field_name, field in model.model_fields.items():
                if field_name in normalized:
                    normalized[field_name] = cls._normalize_value(
                        normalized[field_name], field.annotation
                    )
                elif (
                    cls._list_item_annotation(field.annotation) is not None
                    and field.is_required()
                ):
                    normalized[field_name] = []
            return normalized
        if isinstance(value, dict):
            return {
                (k.strip() if isinstance(k, str) else k): cls._normalize_value(v, Any)
                for k, v in value.items()
            }
        if cls._is_text_annotation(annotation) and not isinstance(value, str):
            return cls._readable_text(value)
        literal_args = cls._literal_annotation(annotation)
        if literal_args is not None and isinstance(value, str):
            lookup = {re.sub(r"[\s_]+", "", str(a)).lower(): a for a in literal_args}
            canonical = re.sub(r"[\s_]+", "", value).lower()
            if canonical in lookup:
                return lookup[canonical]
        if isinstance(value, str):
            return value.strip()
        return value

    @classmethod
    def _literal_annotation(cls, annotation: Any) -> tuple[Any, ...] | None:
        origin = get_origin(annotation)
        if origin is Literal:
            return get_args(annotation)
        if origin is Annotated:
            args = get_args(annotation)
            return cls._literal_annotation(args[0]) if args else None
        if origin in (Union, UnionType):
            for item in get_args(annotation):
                lits = cls._literal_annotation(item)
                if lits is not None:
                    return lits
        return None

    @classmethod
    def _list_item_annotation(cls, annotation: Any) -> Any | None:
        origin = get_origin(annotation)
        if origin is list:
            args = get_args(annotation)
            return args[0] if args else Any
        if origin in (Union, UnionType):
            for item in get_args(annotation):
                item_annotation = cls._list_item_annotation(item)
                if item_annotation is not None:
                    return item_annotation
        return None

    @classmethod
    def _model_annotation(cls, annotation: Any) -> type[BaseModel] | None:
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return annotation
        origin = get_origin(annotation)
        if origin is Annotated:
            args = get_args(annotation)
            return cls._model_annotation(args[0]) if args else None
        if origin in (Union, UnionType):
            for item in get_args(annotation):
                model = cls._model_annotation(item)
                if model is not None:
                    return model
        return None

    @classmethod
    def _is_text_annotation(cls, annotation: Any) -> bool:
        if annotation is str:
            return True
        origin = get_origin(annotation)
        if origin is Annotated:
            args = get_args(annotation)
            return bool(args) and cls._is_text_annotation(args[0])
        if origin in (Union, UnionType):
            return any(cls._is_text_annotation(item) for item in get_args(annotation))
        return False

    @classmethod
    def _readable_text(cls, value: Any) -> str:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, list):
            return "、".join(filter(None, (cls._readable_text(item) for item in value)))
        if isinstance(value, dict):
            for key in ("summary", "description", "text", "value", "content", "line"):
                if key in value and (text := cls._readable_text(value[key])):
                    return text
            return "；".join(
                f"{key}：{text}"
                for key, item in value.items()
                if (text := cls._readable_text(item))
            )
        return str(value or "").strip()

    @staticmethod
    def _parse_plain_text(raw: str, field_name: str) -> str:
        text = raw.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            parsed = json.loads(text, strict=False)
        except json.JSONDecodeError:
            return text
        if isinstance(parsed, str):
            return parsed.strip()
        if isinstance(parsed, dict) and isinstance(parsed.get(field_name), str):
            return parsed[field_name].strip()
        return text

    @staticmethod
    def _extract_content(response: dict[str, Any]) -> str:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError("OpenAI-compatible 响应缺少 choices[0].message.content")
        message = choices[0].get("message")
        if not isinstance(message, dict) or "content" not in message:
            raise ProviderError("OpenAI-compatible 响应缺少 choices[0].message.content")
        content = message["content"]
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            return "".join(parts)
        if isinstance(content, dict):
            for key in ("text", "content"):
                if isinstance(content.get(key), str):
                    return content[key]
        raise ProviderError("OpenAI-compatible content 类型无效")

    @staticmethod
    def _finish_reason(response: dict[str, Any]) -> str:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return ""
        return str(choices[0].get("finish_reason") or "")

    @staticmethod
    def _parse_json(raw: str) -> Any:
        text = raw.strip()
        text = re.sub(r"^\s*```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
        try:
            return json.loads(text, strict=False)
        except json.JSONDecodeError as exc:
            start = text.find("{")
            end = text.rfind("}")
            candidate = text
            if start >= 0 and end > start and not text.startswith(("{", "[")):
                candidate = text[start : end + 1]
                try:
                    return json.loads(candidate, strict=False)
                except json.JSONDecodeError:
                    pass
            # 只移除字符串外的尾逗号，不补写字段、字符串或缺失的闭合括号。
            cleaned: list[str] = []
            in_string = escaped = False
            for index, char in enumerate(candidate):
                if not in_string and char == "," and candidate[index + 1:].lstrip().startswith(
                    ("}", "]"),
                ):
                    continue
                cleaned.append(char)
                if escaped:
                    escaped = False
                elif char == "\\" and in_string:
                    escaped = True
                elif char == '"':
                    in_string = not in_string
            try:
                return json.loads("".join(cleaned), strict=False)
            except json.JSONDecodeError:
                pass
            raise exc

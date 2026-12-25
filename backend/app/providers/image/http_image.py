from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from app.schemas import ProviderConfig, ProviderPollResult, ProviderSubmission

from ..base import (
    HttpProviderBase,
    ProviderError,
    compress_reference_image,
    extract_path,
    normalize_provider_status,
    reference_jpeg_part,
)

logger = logging.getLogger(__name__)

# 像素尺寸换算比例时的容差：3840x2160 -> 16:9 的实际比值与标准值存在舍入差。
_SIZE_RATIO_TOLERANCE = 0.02

# B-M8：图片协议控制字段清单（参照视频适配器的 _VIDEO_PROTOCOL_CONTROL_FIELDS）。
# 这些键只驱动 Provider 行为（提交路径、轮询、参考图编码方式、TLS/重试开关等），
# 绝不能混进发往上游的 JSON/multipart 载荷；per-request params 透传前统一过滤。
_IMAGE_PROTOCOL_CONTROL_FIELDS = [
    "protocol",
    "submit_path",
    "submit_method",
    "edit_path",
    "poll_path",
    "poll_method",
    "poll_payload",
    "poll_task_id_field",
    "task_id_path",
    "submit_status_path",
    "status_path",
    "result_url_path",
    "result_base64_path",
    "error_path",
    "message_path",
    "prompt_field",
    "negative_prompt_field",
    "model_field",
    "size_field",
    "references_field",
    "reference_mode",
    "reference_file_field",
    "reference_anchor_style",
    "reference_data_url",
    "multipart_data_fields",
    "send_negative_prompt",
    "send_empty_negative_prompt",
    "max_reference_files",
    "supports_negative_prompt",
    "supported_sizes",
    "mode",
    "completed_values",
    "failed_values",
    "default_params",
    "payload",
    "headers",
    "verify_ssl",
    "retry_unsafe_methods",
    "test_path",
    "test_method",
    "ignored_payload_fields",
]


class HttpImageProvider(HttpProviderBase):
    def __init__(self, config: ProviderConfig) -> None:
        super().__init__(config)

    def _is_gpt_image_model(self) -> bool:
        """gpt-image 系列（gpt-image-2 / gpt-image-2.5-sunburst 等渠道变体）共用适配。

        渠道会在同一协议下上线衍生模型名（如 x5m5x 的 gpt-image-2.5-sunburst），
        精确匹配 "gpt-image-2" 会让新模型落回通用默认值（result.url 解析路径），
        导致响应里明明有 data[0].url 却报「结果不包含下载地址或文件内容」。
        """
        return self.config.model.strip().lower().startswith("gpt-image")

    def _options(self) -> dict[str, Any]:
        options = dict(self.config.params)
        # 未识别的图片模型也要有通用 OpenAI 兼容提交路径，避免 submit_path
        # 为空时把请求直接打到 base_url（网关返回 Invalid URL (POST /v1)）。
        options.setdefault("submit_path", "images/generations")
        if self._is_gpt_image_model():
            # POST 提交允许重试：供应商瞬时错误（5xx/断连/限流）可自动重试，
            # 与 Provider 配置的 max_retries 配合；用户 params 显式传值可覆盖。
            options.setdefault("retry_unsafe_methods", True)
            options.setdefault("send_negative_prompt", False)
            options.setdefault("max_reference_files", 16)
            if self._uses_apib_protocol(options):
                options.setdefault("submit_path", "images/generations")
                options.setdefault("poll_path", "tasks/{task_id}")
                options.setdefault("mode", "async")
                options.setdefault("task_id_path", "data.0.task_id")
                options.setdefault("submit_status_path", "data.0.status")
                options.setdefault("status_path", "data.status")
                options.setdefault("result_url_path", "data.result.images.0.url.0")
                options.setdefault("error_path", "data.error")
                options.setdefault("references_field", "image_urls")
                options.setdefault("reference_data_url", True)
                options["default_params"] = {
                    # 按 apib GPT-Image-2 文档：n + resolution 控制输出档位，size 传比例
                    "resolution": "2k",
                    "n": 1,
                    **dict(options.get("default_params", {})),
                }
            elif self._uses_x5m5x_image_protocol(options):
                # x5m5x / JBB / 天悦：文生图走 images/generations JSON，
                # 图生图必须走 multipart images/edits（重复 image 字段），
                # 不支持 reference_images(data URL) JSON 字段和 quality=high；
                # size 只接受比例写法（如 16:9），像素尺寸会被 400 拒绝。
                options.setdefault("submit_path", "images/generations")
                options.setdefault("edit_path", "images/edits")
                options.setdefault("reference_mode", "multipart")
                options.setdefault("reference_file_field", "image")
                # 该网关按“图片1/图片2”引用上传顺序，需把平台内部的 @ImageN 锚点
                # 转成它认识的写法，否则参考图不会被模型使用。
                options.setdefault("reference_anchor_style", "chinese")
                options.setdefault("multipart_data_fields", [
                    "model",
                    "prompt",
                    "size",
                    "response_format",
                    "output_format",
                ])
                options.setdefault("mode", "sync")
                options.setdefault("result_url_path", "data.0.url")
                options["default_params"] = {
                    "response_format": "url",
                    "output_format": "png",
                    **dict(options.get("default_params", {})),
                }
            else:
                options.setdefault("submit_path", "images/generations")
                options.setdefault("edit_path", "images/edits")
                # rjk66 / x6m6x 等 OpenAI 兼容中转实测只认
                # images/generations + reference_images(data URL)，
                # multipart images/edits 会返回 HTTP 400 failed to parse request body。
                # 需要 multipart 的渠道可在 Provider params 显式配置
                # reference_mode=multipart 覆盖。
                options.setdefault("reference_mode", "json")
                options.setdefault("references_field", "reference_images")
                options.setdefault("reference_data_url", True)
                options.setdefault("mode", "sync")
                options.setdefault("result_url_path", "data.0.url")
                options.setdefault("result_base64_path", "data.0.b64_json")
                options["default_params"] = {
                    "quality": "high",
                    **dict(options.get("default_params", {})),
                }
        return options

    def _uses_apib_protocol(self, options: dict[str, Any]) -> bool:
        protocol = str(options.get("protocol", "")).strip().lower()
        if protocol:
            return protocol in {"apib", "apimart"}
        hostname = (urlsplit(self.config.base_url).hostname or "").lower()
        return hostname in {"api.apib.ai", "api.apimart.ai"}

    def _uses_x5m5x_image_protocol(self, options: dict[str, Any]) -> bool:
        """x5m5x 与 JBB 共用同一下游网关，图片接口协议与 OpenAI 标准略有差异。"""
        protocol = str(options.get("protocol", "")).strip().lower()
        if protocol:
            return protocol in {"x5m5x", "jbb"}
        hostname = (urlsplit(self.config.base_url).hostname or "").lower()
        return hostname in {
            "api.x5m5x.com",
            "us-api.x5m5x.com",
            "cn.jbbt.cc",
            "api.tianyue.xyz",
        }

    async def submit(
        self,
        *,
        prompt: str,
        negative_prompt: str,
        reference_files: list[Path],
        params: dict[str, Any],
    ) -> ProviderSubmission:
        options = self._options()
        self._validate_request(negative_prompt, reference_files, params, options)
        multipart_references = bool(
            reference_files and str(options.get("reference_mode", "")).lower() == "multipart"
        )
        payload = dict(options.get("payload", {}))
        payload.update(options.get("default_params", {}))
        # B-M8：过滤 per-request params 中的协议控制字段（headers/verify_ssl/
        # retry_unsafe_methods/submit_path 等），只让业务载荷进入请求体；
        # 控制键清单可通过 params.ignored_payload_fields 覆盖（与视频适配器
        # 的机制一致）。
        filtered_params = dict(params)
        for field in options.get("ignored_payload_fields", _IMAGE_PROTOCOL_CONTROL_FIELDS):
            filtered_params.pop(str(field), None)
        payload.update(filtered_params)
        effective_prompt = prompt
        anchor_style = str(options.get("reference_anchor_style") or "").strip().lower()
        if reference_files and anchor_style == "chinese":
            effective_prompt = re.sub(r"@Image(\d+)", r"图片\1", prompt)
        elif reference_files and anchor_style == "english":
            effective_prompt = re.sub(r"@Image(\d+)", r"image \1", prompt)
        payload[str(options.get("prompt_field", "prompt"))] = effective_prompt
        if options.get("send_negative_prompt", True) and (
            negative_prompt or options.get("send_empty_negative_prompt", False)
        ):
            payload[str(options.get("negative_prompt_field", "negative_prompt"))] = negative_prompt
        if (
            not multipart_references
            and self._is_gpt_image_model()
            and not self._uses_apib_protocol(options)
        ):
            payload.setdefault("response_format", "url")
        if multipart_references:
            payload.setdefault("n", 1)
        if reference_files and not multipart_references:
            payload[str(options.get("references_field", "reference_images"))] = [
                await asyncio.to_thread(self._encode_reference, path, options)
                for path in reference_files
            ]
        if self.config.model:
            payload.setdefault(str(options.get("model_field", "model")), self.config.model)
        if self._uses_apib_protocol(options) or self._uses_x5m5x_image_protocol(options):
            size_field = str(options.get("size_field", "size"))
            if payload.get(size_field):
                payload[size_field] = self._apib_size_ratio(str(payload[size_field]))
        if multipart_references:
            response = await self._request_multipart_json(
                payload,
                reference_files,
                options,
            )
        else:
            headers = self._headers(options)
            headers.setdefault("Content-Type", "application/json")
            response = await self._request_json(
                str(options.get("submit_method", "POST")),
                str(options.get("submit_path", "")),
                options=options,
                headers=headers,
                json=payload,
            )
        task_id = str(extract_path(response, str(options.get("task_id_path", "task_id")), "") or "")
        mode = str(options.get("mode", "sync"))
        status = self._status(
            response,
            default="completed" if mode == "sync" else "",
            options=options,
            path_key="submit_status_path",
        )
        if status == "failed":
            error_raw = extract_path(response, str(options.get("error_path", "error")), "")
            message_raw = extract_path(response, str(options.get("message_path", "message")), "")
            detail = str(error_raw or message_raw or "图片生成提交被上游拒绝")[:300]
            raise ProviderError(f"图片 Provider 提交失败：{detail}")
        result = self._result_values(response, options)
        if mode == "async" and not task_id:
            raise ProviderError("异步图片接口响应缺少 task_id")
        return ProviderSubmission(
            task_id=task_id,
            status=status,
            result={**result, "raw": response},
            message=str(
                extract_path(
                    response,
                    str(options.get("message_path", "message")),
                    "",
                )
                or ""
            ),
        )

    @staticmethod
    def _apib_size_ratio(size: str) -> str:
        """apib 文档 size 传比例（16:9 / 3:2 等），像素尺寸自动换算成比例。"""
        if ":" in size:
            return size
        try:
            width_text, height_text = size.lower().split("x")
            ratio = int(width_text) / int(height_text)
        except (ValueError, ZeroDivisionError):
            # 尺寸不是可换算的像素写法时原样透传，但留下日志便于排查
            # 「为什么这个尺寸没有被换算成比例」。
            logger.warning("无法把尺寸换算为比例，按原值透传：%s", size)
            return size
        for label, value in (
            ("16:9", 16 / 9),
            ("3:2", 3 / 2),
            ("1:1", 1.0),
            ("2:3", 2 / 3),
            ("9:16", 9 / 16),
        ):
            if abs(ratio - value) < _SIZE_RATIO_TOLERANCE:
                return label
        return size

    async def _request_multipart_json(
        self,
        payload: dict[str, Any],
        reference_files: list[Path],
        options: dict[str, Any],
    ) -> dict[str, Any]:
        def request() -> dict[str, Any]:
            files = []
            field = str(options.get("reference_file_field", "image[]"))
            for path in reference_files:
                if not path.is_file() or path.stat().st_size <= 0:
                    raise ProviderError(f"参考图不存在或为空：{path}")
                files.append((field, reference_jpeg_part(path)))
            headers = {
                name: value
                for name, value in self._headers(options).items()
                if name.lower() != "content-type"
            }
            response = self._request(
                str(options.get("submit_method", "POST")),
                self._url(str(options.get("edit_path", "images/edits"))),
                options=options,
                headers=headers,
                data={
                    str(name): self._multipart_value(value)
                    for name, value in payload.items()
                    if value is not None
                    and (
                        not options.get("multipart_data_fields")
                        or str(name) in options["multipart_data_fields"]
                    )
                },
                files=files,
            )
            try:
                result = response.json()
            except requests.JSONDecodeError as exc:
                raise ProviderError("Provider 返回的不是 JSON") from exc
            if not isinstance(result, dict):
                raise ProviderError("Provider JSON 响应必须是对象")
            return result

        return await asyncio.to_thread(request)

    @staticmethod
    def _multipart_value(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, dict | list):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    @staticmethod
    def _safe_task_segment(task_id: str) -> str:
        """任务 ID 拼进同源相对 URL 前做字符白名单过滤（服务端字符串不可信）。"""
        segment = re.sub(r"[^A-Za-z0-9_-]", "", str(task_id or ""))
        if not segment:
            raise ProviderError("Provider 返回的任务 ID 不包含合法的 URL 字符")
        return segment

    @staticmethod
    def _render_poll_path(template: str, task_id: str) -> str:
        """安全渲染轮询路径模板：只替换 {task_id}。

        原实现用 str.format，模板多写一个占位符就会抛 KeyError（500）；
        这里把未知占位符转成明确的 ProviderError（配置错误）。
        """
        path = str(template).replace("{task_id}", task_id)
        if "{" in path or "}" in path:
            raise ProviderError(f"poll_path 模板包含不支持的占位符：{template}")
        return path

    async def poll(self, task_id: str) -> ProviderPollResult:
        options = self._options()
        safe_task_id = self._safe_task_segment(task_id)
        path = self._render_poll_path(
            options.get("poll_path", "tasks/{task_id}"),
            safe_task_id,
        )
        method = str(options.get("poll_method", "GET"))
        kwargs: dict[str, Any] = {"headers": self._headers(options)}
        if method.upper() != "GET":
            payload = dict(options.get("poll_payload", {}))
            payload[str(options.get("poll_task_id_field", "task_id"))] = task_id
            kwargs["json"] = payload
        response = await self._request_json(
            method,
            path,
            options=options,
            **kwargs,
        )
        result = self._result_values(response, options)
        return ProviderPollResult(
            task_id=task_id,
            status=self._status(response, options=options),
            result_url=result["result_url"],
            content_base64=result["content_base64"],
            data={"raw": response},
            error=str(extract_path(response, str(options.get("error_path", "error")), "") or ""),
        )

    async def download(self, result: ProviderPollResult, target: Path) -> Path:
        return await self._download_poll_result(result, target)

    def _status(
        self,
        response: dict[str, Any],
        default: str = "",
        *,
        options: dict[str, Any] | None = None,
        path_key: str = "status_path",
    ) -> str:
        options = options or self._options()
        status_path = options.get(path_key, options.get("status_path", "status"))
        raw = extract_path(response, str(status_path), default)
        if not raw and default:
            return default
        return normalize_provider_status(
            raw,
            completed_values=list(options.get("completed_values", [])) or None,
            failed_values=list(options.get("failed_values", [])) or None,
        )

    @staticmethod
    def _result_values(
        response: dict[str, Any],
        options: dict[str, Any],
    ) -> dict[str, str]:
        raw_url = extract_path(
            response,
            str(options.get("result_url_path", "result.url")),
            "",
        )
        raw_base64 = extract_path(
            response,
            str(options.get("result_base64_path", "result.base64")),
            "",
        )
        return {
            "result_url": "" if raw_url is None else str(raw_url),
            "content_base64": "" if raw_base64 is None else str(raw_base64),
        }

    @staticmethod
    def _encode_reference(path: Path, options: dict[str, Any]) -> str:
        if not path.is_file() or path.stat().st_size <= 0:
            raise ProviderError(f"参考图不存在或为空：{path}")
        encoded = base64.b64encode(compress_reference_image(path)).decode("ascii")
        if options.get("reference_data_url", False):
            return f"data:image/jpeg;base64,{encoded}"
        return encoded

    @staticmethod
    def _validate_request(
        negative_prompt: str,
        reference_files: list[Path],
        params: dict[str, Any],
        options: dict[str, Any],
    ) -> None:
        maximum = options.get("max_reference_files")
        if maximum is not None and len(reference_files) > int(maximum):
            raise ProviderError(f"参考图数量不能超过 {maximum}")
        if negative_prompt and options.get("supports_negative_prompt") is False:
            raise ProviderError("当前图片 Provider 不支持负向提示词")
        supported_sizes = options.get("supported_sizes")
        size = params.get(str(options.get("size_field", "size")))
        if supported_sizes and size and size not in supported_sizes:
            raise ProviderError(f"当前图片 Provider 不支持尺寸：{size}")

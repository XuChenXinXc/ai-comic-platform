"""OpenAI TTS Provider

支持 OpenAI TTS API 和兼容接口（如 deepseek、volcengine 等）。
"""

import asyncio
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

from app.providers.base import (
    ProviderError,
    post_with_redirect_guard,
    validate_custom_headers,
    validate_provider_base_url,
    validate_provider_base_url_network,
)
from app.schemas import ProviderConfig
from app.services.constants import MAX_AUDIO_SIZE
from app.services.utils import sanitize_error_message


def _read_bounded_audio_bytes(response: requests.Response, max_bytes: int) -> bytes:
    """流式读取响应体并严格限制体积，防止恶意外站或故障接口触发 OOM。"""
    raw_len = response.headers.get("Content-Length")
    if raw_len is not None:
        try:
            if int(raw_len) > max_bytes:
                raise ProviderError(
                    f"TTS 返回音频超过大小上限（{raw_len} > {max_bytes} 字节）"
                )
        except ValueError:
            pass
    if getattr(response, "raw", None) is not None and callable(
        getattr(response, "iter_content", None)
    ):
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ProviderError(
                    f"TTS 返回音频超过大小上限（>{max_bytes} 字节）"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    content = response.content
    if len(content) > max_bytes:
        raise ProviderError(
            f"TTS 返回音频超过大小上限（{len(content)} > {max_bytes} 字节）"
        )
    return content


def _error_message(payload: Any, fallback: str) -> str:
    """从 Provider 错误体提取并脱敏文本；错误体可能是任意结构，逐层防御。"""
    raw = fallback
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            raw = str(error.get("message") or error.get("detail") or error)
        elif isinstance(error, str) and error:
            raw = error
        else:
            message = payload.get("message") or payload.get("detail")
            if isinstance(message, str) and message:
                raw = message
            else:
                raw = str(payload)
    elif isinstance(payload, str) and payload:
        raw = payload
    return sanitize_error_message(raw, max_length=500)


def _append_url_path(base_url: str, suffix: str) -> str:
    """保留 base_url 已有查询参数（如 Azure api-version）并在路径末尾追加子路径。"""
    parsed = urlsplit(base_url)
    path = f"{parsed.path.rstrip('/')}/{suffix.lstrip('/')}"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


class OpenAITTSProvider:
    """OpenAI TTS API 兼容 Provider"""

    def __init__(self, config: ProviderConfig, api_key: str) -> None:
        self.config = config
        self.api_key = api_key
        # B-H/TTS：构造时校验 base_url，与 HttpProviderBase 一致，
        # 拒绝 userinfo / 敏感查询参数等不安全配置，并拒绝内网地址。
        validate_provider_base_url(config.base_url)
        validate_provider_base_url_network(config.base_url)
        self.base_url = config.base_url.rstrip("/") if config.base_url else "https://api.openai.com/v1"
        self.model = config.model or "tts-1"
        self.timeout = config.timeout_sec or 120
        self.custom_headers = validate_custom_headers(config.params)

    async def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        params: dict[str, Any],
    ) -> bytes:
        """
        生成语音音频

        Args:
            text: 要合成的文本
            voice_id: 音色 ID（如 alloy, echo, fable, onyx, nova, shimmer）
            params: 额外参数（如 speed: 0.25-4.0）

        Returns:
            音频二进制数据（MP3 格式）
        """
        if not text.strip():
            raise ProviderError("文本内容为空")

        merged_params = {**self.config.params, **(params or {})}
        url = _append_url_path(self.base_url, "audio/speech")
        headers = {
            key: value
            for key, value in self.custom_headers.items()
            if key.lower() != "content-type"
        }
        headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "input": text,
            "voice": voice_id or "alloy",
            "response_format": merged_params.get("response_format", "mp3"),
        }

        # 可选参数（语速 speed 与语气表演指令 instructions）
        if "speed" in merged_params:
            try:
                speed = float(merged_params["speed"])
            except (TypeError, ValueError) as exc:
                raise ProviderError("TTS speed 参数必须是数字") from exc
            if not 0.25 <= speed <= 4.0:
                raise ProviderError("TTS speed 参数必须在 0.25 到 4.0 之间")
            payload["speed"] = speed
        instructions = str(merged_params.get("instructions") or "").strip()
        if instructions:
            payload["instructions"] = instructions

        verify_ssl = bool(merged_params.get("verify_ssl", True))
        try:
            response = await asyncio.to_thread(
                post_with_redirect_guard,
                url,
                headers=headers,
                json=payload,
                timeout=self.timeout,
                verify=verify_ssl,
                stream=True,
            )
            try:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if (
                    "audio" not in content_type.lower()
                    and "octet-stream" not in content_type.lower()
                ):
                    try:
                        error_data = response.json()
                    except (ValueError, KeyError, requests.RequestException):
                        error_data = None
                    fallback = f"非音频数据（{content_type}）"
                    raise ProviderError(
                        f"TTS 生成失败：{_error_message(error_data, fallback)}"
                    )

                content = await asyncio.to_thread(
                    _read_bounded_audio_bytes, response, MAX_AUDIO_SIZE
                )
                if not content:
                    raise ProviderError("TTS 返回空音频数据")
                return content
            finally:
                close_fn = getattr(response, "close", None)
                if callable(close_fn):
                    close_fn()

        except requests.HTTPError as exc:
            try:
                error_payload = exc.response.json() if exc.response is not None else None
            except (ValueError, KeyError, requests.RequestException):
                error_payload = None
            try:
                fallback = (
                    exc.response.text[:200]
                    if exc.response is not None and exc.response.text
                    else str(exc)
                )
            except requests.RequestException:
                fallback = str(exc)
            raise ProviderError(
                f"TTS API 请求失败：{_error_message(error_payload, fallback)}"
            ) from exc
        except requests.RequestException as exc:
            raise ProviderError(f"TTS 网络请求失败：{sanitize_error_message(exc)}") from exc

    def supports_voice(self, voice_id: str) -> bool:
        """是否支持指定音色。

        兼容接口（deepseek/volcengine 等）的音色由渠道决定，无法在本地枚举，
        因此只拒绝空音色；具体可用性由渠道返回错误说明。
        """
        return bool(str(voice_id or "").strip())

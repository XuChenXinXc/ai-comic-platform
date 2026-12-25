"""HTTP TTS Provider

支持通用的 HTTP TTS API 接口。
"""

import asyncio
from typing import Any

import requests

from app.providers.base import (
    ProviderConfigurationError,
    ProviderError,
    post_with_redirect_guard,
    resolve_provider_url,
    validate_custom_headers,
    validate_provider_base_url,
    validate_provider_base_url_network,
)
from app.providers.tts.openai_tts import _error_message, _read_bounded_audio_bytes
from app.schemas import ProviderConfig
from app.services.constants import MAX_AUDIO_SIZE
from app.services.utils import sanitize_error_message


class HttpTTSProvider:
    """通用 HTTP TTS Provider"""

    def __init__(self, config: ProviderConfig, api_key: str) -> None:
        self.config = config
        self.api_key = api_key
        if not config.base_url:
            raise ProviderConfigurationError("HTTP TTS Provider 必须配置 base_url")
        # B-H/TTS：构造时校验 base_url（拒绝 userinfo / 敏感查询参数 / 内网地址）。
        validate_provider_base_url(config.base_url)
        validate_provider_base_url_network(config.base_url)
        self.base_url = config.base_url.rstrip("/")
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
        调用通用 HTTP TTS API 生成语音

        默认请求格式（可通过 params 自定义）：
        POST {base_url}/tts
        Headers:
            Authorization: Bearer {api_key}
            Content-Type: application/json
        Body:
            {
                "text": "要合成的文本",
                "voice": "音色ID",
                ...其他参数
            }

        返回: 音频字节流（MP3/WAV 等）
        """
        if not str(text or "").strip():
            raise ProviderError("文本内容为空")
        merged_params = {**self.config.params, **(params or {})}
        try:
            endpoint = str(merged_params.get("endpoint", "/tts") or "/tts")
            url = resolve_provider_url(self.base_url, endpoint)

            headers = {
                key: value
                for key, value in self.custom_headers.items()
                if key.lower() != "content-type"
            }
            headers["Content-Type"] = "application/json"
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            # 构建请求体：endpoint 与客户端控制键/测试探测键不进入请求体。
            ignored_keys = {
                "endpoint",
                "verify_ssl",
                "headers",
                "test_path",
                "test_method",
                "retry_unsafe_methods",
            }
            body = {
                "text": text,
                "voice": voice_id,
                **{
                    key: value
                    for key, value in merged_params.items()
                    if key not in ignored_keys
                },
            }

            verify_ssl = bool(merged_params.get("verify_ssl", True))
            response = await asyncio.to_thread(
                post_with_redirect_guard,
                url,
                json=body,
                headers=headers,
                timeout=self.timeout,
                verify=verify_ssl,
                stream=True,
            )
            try:
                response.raise_for_status()

                content_type = response.headers.get("Content-Type", "")
                if not any(
                    audio_type in content_type.lower()
                    for audio_type in [
                        "audio",
                        "mpeg",
                        "mp3",
                        "wav",
                        "ogg",
                        "flac",
                        "aac",
                        "m4a",
                        "octet-stream",
                    ]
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
                f"HTTP TTS API 请求失败：{_error_message(error_payload, fallback)}"
            ) from exc
        except requests.RequestException as exc:
            raise ProviderError(f"HTTP TTS 网络请求失败：{sanitize_error_message(exc)}") from exc

    def supports_voice(self, voice_id: str) -> bool:
        """HTTP TTS Provider 假设支持所有音色（由实际 API 决定）"""
        return True

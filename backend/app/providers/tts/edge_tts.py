"""
Edge TTS Provider

使用微软 Edge 的 TTS 服务，完全免费。
无需 API Key，直接可用。
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

try:
    import edge_tts
    EDGE_TTS_AVAILABLE = True
except ImportError:  # pragma: no cover - 可选依赖缺失时走免费降级
    edge_tts = None  # type: ignore[assignment]
    EDGE_TTS_AVAILABLE = False


async def _generate_tts(text: str, voice: str, output_path: Path) -> None:
    """异步生成 TTS 音频"""
    if not EDGE_TTS_AVAILABLE or edge_tts is None:
        from app.providers.base import ProviderError

        raise ProviderError("Edge TTS 未安装，请运行: pip install edge-tts")
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(output_path))


async def list_voices() -> list[dict[str, str]]:
    """
    获取所有可用的声音列表

    Returns:
        声音列表，每个元素包含 Name, ShortName, Gender, Locale 等信息
    """
    if not EDGE_TTS_AVAILABLE or edge_tts is None:
        return []

    voices = await edge_tts.list_voices()
    # 只返回中文声音
    return [
        {
            "name": v["ShortName"],
            "display_name": v["FriendlyName"],
            "gender": v["Gender"],
            "locale": v["Locale"],
        }
        for v in voices
        if v["Locale"].startswith("zh-")
    ]


# 预定义的常用中文声音
COMMON_VOICES = [
    {
        "name": "zh-CN-XiaoxiaoNeural",
        "display_name": "晓晓 - 温柔女声",
        "gender": "Female",
        "description": "温柔、亲切，适合旁白、温柔女性角色",
    },
    {
        "name": "zh-CN-XiaoyiNeural",
        "display_name": "晓伊 - 活泼女声",
        "gender": "Female",
        "description": "活泼、可爱，适合少女、活力角色",
    },
    {
        "name": "zh-CN-YunjianNeural",
        "display_name": "云健 - 沉稳男声",
        "gender": "Male",
        "description": "沉稳、成熟，适合成熟男性、权威角色",
    },
    {
        "name": "zh-CN-YunxiNeural",
        "display_name": "云希 - 阳光男声",
        "gender": "Male",
        "description": "阳光、开朗，适合年轻男性、活力角色",
    },
    {
        "name": "zh-CN-YunxiaNeural",
        "display_name": "云霞 - 知性男声",
        "gender": "Male",
        "description": "知性、专业，适合解说、正式场合",
    },
    {
        "name": "zh-CN-YunyangNeural",
        "display_name": "云扬 - 专业男声",
        "gender": "Male",
        "description": "专业、稳重，适合新闻播报、正式场合",
    },
    {
        "name": "zh-CN-liaoning-XiaobeiNeural",
        "display_name": "晓北 - 东北女声",
        "gender": "Female",
        "description": "东北口音，活泼、幽默",
    },
    {
        "name": "zh-CN-shaanxi-XiaoniNeural",
        "display_name": "晓妮 - 陕西女声",
        "gender": "Female",
        "description": "陕西口音，朴实、亲切",
    },
    {
        "name": "zh-HK-HiuMaanNeural",
        "display_name": "曉曼 - 粤语女声",
        "gender": "Female",
        "description": "粤语，温柔、优雅",
    },
    {
        "name": "zh-HK-WanLungNeural",
        "display_name": "雲龍 - 粤语男声",
        "gender": "Male",
        "description": "粤语，沉稳、成熟",
    },
    {
        "name": "zh-TW-HsiaoChenNeural",
        "display_name": "曉臻 - 台湾女声",
        "gender": "Female",
        "description": "台湾口音，温柔、亲切",
    },
    {
        "name": "zh-TW-YunJheNeural",
        "display_name": "雲哲 - 台湾男声",
        "gender": "Male",
        "description": "台湾口音，稳重、专业",
    },
]


class EdgeTTSProvider:
    """Edge TTS 的 registry 包装：免费、无需 API Key，按预置中文音色合成。

    只做最小 Provider 协议适配（synthesize/supports_voice），实际生成复用
    模块级 _generate_tts；audio_service 的 edge-tts: 直连路径保持不变。
    """

    def __init__(self, config: Any, api_key: str = "") -> None:
        self.config = config
        self.api_key = api_key
        self._voices = {voice["name"] for voice in COMMON_VOICES}

    async def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        params: dict[str, Any],
    ) -> bytes:
        from app.providers.base import ProviderError

        content = str(text or "").strip()
        if not content:
            raise ProviderError("文本内容为空")
        voice = str(voice_id or "").strip() or "zh-CN-XiaoxiaoNeural"
        if voice not in self._voices:
            raise ProviderError(f"不支持的 Edge TTS 音色：{voice}")
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as temp_file:
            temp_path = Path(temp_file.name)
        try:
            await _generate_tts(content, voice, temp_path)
            return temp_path.read_bytes()
        finally:
            temp_path.unlink(missing_ok=True)

    def supports_voice(self, voice_id: str) -> bool:
        """仅支持预置中文音色清单。"""
        return str(voice_id or "").strip() in self._voices

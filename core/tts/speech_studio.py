"""Local Speech Studio OpenAI-compatible TTS adapter, shared by chat and ASMR."""

import json
import logging
import math
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from config.config_utils import get_api_key, get_text_message
from core.tts.base import TTSEngine

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config/tts_config.json"
logger = logging.getLogger(__name__)
MODEL_ENGINES = {
    "tts-1": "higgs",
    "tts-1-hd": "higgs",
    "gpt-4o-mini-tts": "higgs",
    "higgs": "higgs",
    "drama3": "drama3",
}
FORMATS = {"mp3", "wav", "flac", "ogg"}


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))["engines"]["speech_studio"]


def local_base_url(config: dict) -> str:
    url = config["base_url"].rstrip("/")
    parsed = urlsplit(url)
    try:
        loopback = parsed.hostname == "localhost" or ip_address(parsed.hostname or "").is_loopback
        valid_port = parsed.port is None or 1 <= parsed.port <= 65535
    except ValueError:
        loopback, valid_port = False, False
    if (
        parsed.scheme not in {"http", "https"}
        or not loopback
        or not valid_port
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/") != "/v1"
    ):
        raise ValueError("Speech Studio 地址须为本机的 /v1 Base URL。")
    return url


def speech_payload(
    config: dict,
    text: str,
    *,
    voice: str | None = None,
    model: str | None = None,
    fmt: str | None = None,
    speed: float | None = None,
    instructions: str | None = None,
    whisper: bool = False,
) -> dict:
    if not config["enabled"]:
        raise ValueError("Speech Studio 尚未启用。")
    model = model or config["model"]
    if model not in MODEL_ENGINES:
        raise ValueError("Speech Studio 配音模型请选择 Higgs 或 Drama 3。")
    voice = (voice if voice is not None else config["voice"]).strip()
    if not voice:
        raise ValueError("请先配置 Speech Studio 声音库中的声音名称。")
    if not text.strip():
        raise ValueError("配音台词不能为空。")
    fmt = fmt or config["format"]
    if fmt not in FORMATS:
        raise ValueError("Speech Studio 请使用 mp3、wav、flac 或 ogg 格式。")
    speed = config["speed"] if speed is None else speed
    if not isinstance(speed, (int, float)) or not math.isfinite(speed) or not 0.25 <= speed <= 4:
        raise ValueError("Speech Studio 语速须在 0.25–4 之间。")
    direction = config["instructions"] if instructions is None else instructions
    if whisper:
        prefix = config["whisper_prefixes"][MODEL_ENGINES[model]]
        text = f"{prefix} {text.strip()}"
        direction = " ".join(value for value in [config["whisper_instructions"], direction] if value)
    payload = {"model": model, "voice": voice, "input": text, "response_format": fmt, "speed": speed}
    if direction:
        payload["instructions"] = direction
    return payload


def authorization() -> dict:
    key = get_api_key("SPEECH_STUDIO_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


async def synthesize_audio(text: str, *, config: dict | None = None, **overrides) -> bytes:
    config = config if config is not None else load_config()
    base = local_base_url(config)
    payload = speech_payload(config, text, **overrides)
    timeout = aiohttp.ClientTimeout(total=config["timeout_seconds"])
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                base + "/audio/speech", json=payload, headers=authorization(), allow_redirects=False
            ) as response:
                if response.status != 200:
                    try:
                        detail = (await response.content.read(4096)).decode("utf-8", errors="replace")
                    except (TimeoutError, aiohttp.ClientError):
                        detail = ""
                    try:
                        parsed = json.loads(detail)
                        error = parsed.get("error") if isinstance(parsed, dict) else None
                        if isinstance(error, dict) and isinstance(error.get("message"), str):
                            detail = error["message"]
                    except ValueError:
                        pass
                    if "unsupported shape" in detail:
                        raise ValueError(
                            "Speech Studio 的 Drama 3 模型加载失败（unsupported shape），请检查工作室引擎与模型版本。"
                        )
                    if "阻止导出" in detail or "runaway" in detail:
                        raise ValueError(get_text_message("asmr", "studio_quality_failed"))
                    # Do not return remote error bodies, which may echo headers or private text.
                    raise ValueError(f"Speech Studio 返回 HTTP {response.status}；请检查声音参考台词、引擎和密钥。")
                chunks = []
                size = 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > config["max_audio_bytes"]:
                        raise ValueError("Speech Studio 音频超过大小限制。")
                    chunks.append(chunk)
                audio = b"".join(chunks)
                if not audio or not response.headers.get("Content-Type", "").startswith(
                    ("audio/", "application/octet-stream")
                ):
                    raise ValueError("Speech Studio 未返回有效音频。")
                return audio
    except (TimeoutError, aiohttp.ClientError) as exc:
        raise ValueError("无法连接 Speech Studio 或生成超时，请确认本地工作室已启动。") from exc


async def studio_status() -> dict:
    config = load_config()
    base = local_base_url(config)
    status = {
        "enabled": config["enabled"],
        "configured": bool(config["voice"].strip()),
        "model": config["model"],
        "voice": config["voice"],
        "online": False,
        "voices": [],
        "models": [],
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get(base + "/models", headers=authorization(), allow_redirects=False) as response:
                if response.status != 200:
                    return status
                status["models"] = [item["id"] for item in (await response.json()).get("data", [])]
                status["online"] = True
            # Speech Studio's own voice-library route, used only for discovery.
            async with session.get(
                base.removesuffix("/v1") + "/voices", headers=authorization(), allow_redirects=False
            ) as response:
                if response.status == 200:
                    status["voices"] = [
                        {"name": item["name"], "has_transcript": bool(item.get("transcript"))}
                        for item in (await response.json()).get("voices", [])
                    ]
    except (TimeoutError, aiohttp.ClientError, ValueError, KeyError):
        pass
    return status


class SpeechStudioEngine(TTSEngine):
    """Adapter for the TTS registry and M-Link callers."""

    def __init__(self):
        super().__init__("speech_studio")
        self._config = None

    def initialize(self, config: dict) -> bool:
        try:
            self._config = {**load_config(), **config}
            local_base_url(self._config)
            self.is_initialized = bool(self._config["enabled"])
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("Speech Studio configuration unavailable: %s", type(exc).__name__)
            self.is_initialized = False
        return self.is_initialized

    async def synthesize(self, text: str, output_format: str = "mp3", **kwargs) -> bytes:
        return await synthesize_audio(text, config=self._config, fmt=output_format, **kwargs)

    async def synthesize_to_file(self, text: str, output_path: str, output_format: str = "mp3", **kwargs) -> str:
        data = await self.synthesize(text, output_format, **kwargs)
        Path(output_path).write_bytes(data)
        return output_path

    def get_supported_formats(self) -> list:
        return sorted(FORMATS)

    def get_voice_list(self) -> list:
        config = self._config or load_config()
        return [config["voice"]] if config["voice"] else []

"""ASMR rendering with explicit local/cloud adapters and reusable clip contracts."""

import asyncio
import copy
import hashlib
import io
import json
import logging
import re
import secrets
import struct
import wave
from threading import Lock
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import aiohttp
import numpy as np

from config.config_utils import get_api_key, get_text, get_text_message
from core.asmr.audio import MixClip, control_detail, decode_audio, mix_clips, procedural_effect
from core.asmr.hrtf import hrtf_status, load_hrtf
from core.asmr.models import (
    ASMRClip, ASMRComparisonFeedback, ASMRComparisonRequest, ASMRFeedback, ASMRFeedbackMark,
    ASMRRequest, ASMRSessionRequest, ASMRSampleMetadata,
)
from core.asmr.speech import speech_segments
from core.asmr.quality import ANALYSIS_VERSION, analyze_wav

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)


def load_config() -> dict:
    config = json.loads((ROOT / "config/tts_config.json").read_text(encoding="utf-8"))["asmr"]
    if config["sample_rate"] not in {16000, 22050, 24000, 44100, 48000}:
        raise ValueError("ASMR 采样率配置无效。")
    if not 1 <= config["max_duration_seconds"] <= 300 or not 1 <= config["max_clips"] <= 24:
        raise ValueError("ASMR 时长或片段数配置无效。")
    if not 0 < config["peak_ceiling"] <= 1 or not 0 <= config["master_gain"] <= 1:
        raise ValueError("ASMR 音量配置无效。")
    if not 0 <= config["fade_seconds"] <= 1 or not 1 <= config["max_audio_bytes"] <= 64 * 1024 * 1024:
        raise ValueError("ASMR 音频限制配置无效。")
    if config.get("output_subtype", "PCM_16") not in {"PCM_16", "PCM_24"} or config.get("peak_oversample", 4) not in {
        1,
        4,
    }:
        raise ValueError(get_text_message("asmr", "invalid_quality"))
    near = config.get("near_ear")
    if near is not None:
        bounds = {
            "max_itd_ms": (0, 1), "lateral_strength": (0, 0.95),
            "shadow_cutoff_hz": (200, 7000), "shadow_mix": (0, 1),
            "far_gain": (0.1, 1), "crossing_retreat": (0, 1),
            "approach_seconds": (0, 3), "withdraw_seconds": (0, 3),
        }
        if not isinstance(near, dict) or any(
            not isinstance(near.get(key), (int, float)) or not low <= near[key] <= high
            for key, (low, high) in bounds.items()
        ):
            raise ValueError(get_text_message("asmr", "invalid_spatial"))
    speech = config.get("speech")
    if speech is not None and (
        not isinstance(speech, dict)
        or not isinstance(speech.get("sentence_boundaries"), str)
        or not speech["sentence_boundaries"]
        or not isinstance(speech.get("closing_quotes"), str)
        or not speech["closing_quotes"]
        or not isinstance(speech.get("max_segments"), int)
        or not 1 <= speech["max_segments"] <= 24
        or not isinstance(speech.get("max_total_segments"), int)
        or not 1 <= speech["max_total_segments"] <= 48
        or not isinstance(speech.get("join_fade_seconds"), (int, float))
        or not 0 <= speech["join_fade_seconds"] <= 0.05
        or not isinstance(speech.get("cache_enabled", True), bool)
    ):
        raise ValueError(get_text_message("asmr", "missing_speech_config"))
    for section, bounds in {
        "detail_control": {"cutoff_hz": (1500, 7000), "threshold_dbfs": (-60, -12),
                           "ratio_threshold": (0.1, 0.95), "max_reduction_db": (0, 6),
                           "window_seconds": (0.001, 0.1), "smooth_seconds": (0.001, 0.1)},
        "gestures": {"min_pause_seconds": (0, 5), "max_pause_seconds": (0, 5)},
    }.items():
        values = config.get(section)
        if values is not None and (not isinstance(values, dict) or any(
            not isinstance(values.get(key), (int, float)) or not low <= values[key] <= high
            for key, (low, high) in bounds.items()
        )):
            raise ValueError(f"ASMR {section} 配置无效。")
    if config.get("gestures", {}).get("min_pause_seconds", 0) > config.get("gestures", {}).get("max_pause_seconds", 0):
        raise ValueError("动作间隔配置无效。")
    if speech and not 0.1 <= speech.get("min_motion_gap_seconds", 0.25) <= 2:
        raise ValueError("句间换耳间隔配置无效。")
    return config


class ASMRService:
    def __init__(self, config: dict | None = None):
        self._config_override = copy.deepcopy(config)
        self._busy = asyncio.Lock()
        self._speech_cache_stats: dict | None = None
        self._speech_segment_info: list[dict] | None = None
        self._feedback_lock = Lock()
        self._quality_lock = Lock()
        self._effect_source_usage: dict = {}
        self._sessions: dict[str, dict] = {}
        self._session_tasks: dict[str, asyncio.Task] = {}
        self._session_cancel: dict[str, asyncio.Event] = {}
        self._active_session_id: str | None = None

    def config(self) -> dict:
        return copy.deepcopy(self._config_override) if self._config_override is not None else load_config()

    @staticmethod
    def storage(config: dict) -> Path:
        path = Path(config["storage_dir"])
        return path if path.is_absolute() else ROOT / path

    def capabilities(self) -> dict:
        from core.tts.speech_studio import load_config as load_studio_config

        config = self.config()
        studio = load_studio_config()
        key_set = bool(get_api_key("ELEVENLABS_API_KEY"))
        voice_set = bool(config["elevenlabs"]["voice_id"] or get_api_key("MIYA_ASMR_ELEVENLABS_VOICE_ID"))
        samples = []
        directory = self.storage(config) / "samples"
        if directory.exists():
            for path in sorted(directory.glob("*.wav")):
                if not re.fullmatch(r"[\w-]{1,80}", path.stem) or path.is_symlink():
                    continue
                metadata = {"title": path.stem}
                try:
                    metadata.update(json.loads(path.with_suffix(".json").read_text(encoding="utf-8")))
                except (OSError, ValueError, KeyError):
                    pass
                samples.append(
                    {
                        "id": path.stem,
                        **{
                            key: metadata[key]
                            for key in ("title", "sample_rate", "channels", "subtype", "duration_seconds",
                                        "material", "action", "spatial_type", "source", "license")
                            if key in metadata
                        },
                    }
                )
        return {
            "enabled": config["enabled"],
            "busy": self._busy.locked(),
            "studio_whisper_configured": bool(studio["enabled"] and studio["voice"].strip()),
            "studio_voice": studio["voice"],
            "studio_model": studio["model"],
            "local_whisper_configured": bool(
                config["local_whisper"]["reference_audio"] and config["local_whisper"]["reference_text"]
            ),
            "cloud_whisper_configured": key_set and voice_set,
            "cloud_effect_configured": key_set,
            "samples": samples,
            "procedural_effects": ["tap", "brush", "rub"],
            "max_duration_seconds": config["max_duration_seconds"],
            "max_clips": config["max_clips"],
            "max_text_length": min(config["max_text_length"], 1200),
            "max_audio_bytes": config["max_audio_bytes"],
            "sample_rate": config["sample_rate"],
            "output_subtype": config.get("output_subtype", "PCM_16"),
            "hrtf": hrtf_status(config),
            "min_motion_gap_seconds": (config.get("speech") or {}).get("min_motion_gap_seconds", 0.25),
            "defaults": config.get("workbench", {}),
            "ui": get_text("asmr", "workbench", default={}),
        }

    def sample_path(self, sample_id: str, config: dict) -> Path:
        if not re.fullmatch(r"[\w-]{1,80}", sample_id):
            raise ValueError("无效的音效素材编号。")
        directory = (self.storage(config) / "samples").resolve()
        path = directory / f"{sample_id}.wav"
        if path.is_symlink() or path.resolve().parent != directory or not path.is_file():
            raise ValueError("找不到本地音效素材。")
        if path.stat().st_size > config["max_audio_bytes"]:
            raise ValueError("音效素材文件过大。")
        return path

    def preflight(self, request: ASMRRequest, config: dict) -> None:
        if not config["enabled"]:
            raise ValueError("ASMR 功能尚未启用。")
        if len(request.clips) > config["max_clips"]:
            raise ValueError("片段数量超过配置限制。")
        if any(clip.spatial_mode == "hrtf" for clip in request.clips):
            # Validate before generating any voice or paid cloud effect.
            load_hrtf(config)
        minimum_end = 0.0
        previous = None
        previous_start = 0.0
        total_segments = 0
        for clip in request.clips:
            if clip.spatial_mode == "near_ear" and not config.get("near_ear"):
                raise ValueError(get_text_message("asmr", "missing_spatial"))
            if len(clip.text) > config["max_text_length"]:
                raise ValueError("台词或音效描述超过长度限制。")
            segments = speech_segments(clip, config)
            if clip.detail_control and not config.get("detail_control"):
                raise ValueError("请先配置细节柔化参数。")
            if clip.source_ids:
                if len(clip.source_ids) != len(segments):
                    raise ValueError("原始人声数量与台词分句不符，请清除绑定后重新生成。")
                for source_id, text in zip(clip.source_ids, segments, strict=True):
                    self._read_source(source_id, config, text)
            if (clip.sentence_motion == "sentence_gaps" and len(segments) > 1 and clip.pan_start != clip.pan_end
                    and clip.sentence_gap_seconds < (config.get("speech") or {}).get("min_motion_gap_seconds", 0.25)):
                raise ValueError("句间换耳需要更长的留白，请增加分句间隔或选择整段移动。")
            if any(index >= len(segments) for index in clip.regenerate_sentences):
                raise ValueError(get_text_message("asmr", "invalid_regenerate_sentence"))
            if clip.kind == "whisper":
                total_segments += len(segments)
                limit = (config.get("speech") or {}).get("max_total_segments", config["max_clips"])
                if total_segments > limit:
                    raise ValueError(get_text_message("asmr", "too_many_sentences", limit=limit))
            frozen_source = bool(clip.source_ids and not clip.regenerate_sentences)
            if clip.effect_source_id:
                self._read_source(clip.effect_source_id, config, "", effect=True)
                frozen_source = True
            if frozen_source:
                pass
            elif clip.provider == "speech_studio":
                from core.tts.speech_studio import load_config as load_studio_config, local_base_url, speech_payload

                studio = load_studio_config()
                local_base_url(studio)
                speech_payload(
                    studio,
                    clip.text,
                    voice=clip.voice,
                    model=clip.model,
                    fmt="wav",
                    instructions=clip.instructions or None,
                    whisper=True,
                )
            elif clip.kind == "whisper" and clip.provider == "local_sovits":
                if not config["local_whisper"]["reference_audio"] or not config["local_whisper"]["reference_text"]:
                    raise ValueError("请先在 ASMR 配置中设置弥娅的耳语参考音频及对应台词。")
            elif clip.provider == "local_sample":
                self.sample_path(clip.sample_id, config)
                for sample_id in clip.sample_variants:
                    self.sample_path(sample_id, config)
                if clip.sample_playback == "gestures":
                    import soundfile as sf

                    if not config.get("gestures"):
                        raise ValueError("请先配置素材动作间隔。")
                    channels = {sf.info(self.sample_path(item, config)).channels
                                for item in [clip.sample_id, *clip.sample_variants]}
                    if len(channels) != 1:
                        raise ValueError("动作素材的声道数量需要一致。")
                    candidates = [clip.sample_id, *clip.sample_variants] if clip.vary else [clip.sample_id]
                    if not any(sf.info(self.sample_path(item, config)).duration <= clip.duration_seconds
                               for item in candidates):
                        raise ValueError("音效时长不足以容纳一次完整动作，请增加时长或选用较短素材。")
            elif clip.provider == "elevenlabs":
                if not get_api_key("ELEVENLABS_API_KEY"):
                    raise ValueError("请先在 config/.env 配置 ELEVENLABS_API_KEY。")
                if clip.kind == "whisper" and not (
                    config["elevenlabs"]["voice_id"] or get_api_key("MIYA_ASMR_ELEVENLABS_VOICE_ID")
                ):
                    raise ValueError("请先配置云端耳语的音色编号 MIYA_ASMR_ELEVENLABS_VOICE_ID。")
                if clip.kind == "whisper":
                    voice = config["elevenlabs"]["voice_id"] or get_api_key("MIYA_ASMR_ELEVENLABS_VOICE_ID")
                    if not re.fullmatch(r"[A-Za-z0-9_-]+", voice):
                        raise ValueError("云端音色编号格式无效。")
            start = self.clip_start(clip, minimum_end, previous_start, previous)
            duration = clip.duration_seconds if clip.kind == "effect" else (len(segments) - 1) * clip.sentence_gap_seconds
            minimum_end = max(minimum_end, start + duration)
            previous, previous_start = clip, start
        if minimum_end > config["max_duration_seconds"]:
            raise ValueError("片段安排超过总时长限制。")

    @staticmethod
    def clip_start(clip: ASMRClip, end: float, previous_start: float, previous: ASMRClip | None) -> float:
        if clip.placement == "under_previous":
            if previous is None or previous.kind != "whisper":
                raise ValueError(get_text_message("asmr", "invalid_underlay"))
            return previous_start + clip.gap_seconds
        return clip.start_seconds if clip.start_seconds is not None else end + clip.gap_seconds

    async def _post_audio(
        self, url: str, payload: dict, config: dict, headers: dict | None = None, params: dict | None = None
    ) -> bytes:
        timeout = aiohttp.ClientTimeout(total=config["provider_timeout_seconds"])
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                url, json=payload, headers=headers, params=params, allow_redirects=False
            ) as response:
                if response.status != 200:
                    # Provider response bodies can include credentials or submitted text.
                    raise ValueError(f"声音服务返回 HTTP {response.status}，请检查服务配置和额度。")
                chunks = []
                size = 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > config["max_audio_bytes"]:
                        raise ValueError("声音服务返回的音频超过大小限制。")
                    chunks.append(chunk)
        if not size:
            raise ValueError("声音服务返回了空音频。")
        return b"".join(chunks)

    async def _whisper_local(self, clip: ASMRClip, config: dict) -> np.ndarray:
        tts_path = ROOT / "config/tts_config.json"
        tts = json.loads(tts_path.read_text(encoding="utf-8")) if tts_path.exists() else {}
        sovits = tts.get("engines", {}).get("gpt_sovits", {})
        whisper = config["local_whisper"]
        payload = {
            "text": clip.text.strip(),
            "text_lang": whisper["language"],
            "ref_audio_path": whisper["reference_audio"],
            "prompt_text": whisper["reference_text"],
            "prompt_lang": whisper["language"],
            "speed_factor": clip.speed if clip.speed is not None else whisper["speed"],
            "media_type": "wav",
            "streaming_mode": False,
        }
        url = sovits.get("api_url", "http://127.0.0.1:9880").rstrip("/") + "/tts"
        data = await self._post_audio(url, payload, config)
        return await asyncio.to_thread(decode_audio, data, config["sample_rate"], config["max_duration_seconds"])

    async def _cloud(self, clip: ASMRClip, config: dict) -> np.ndarray:
        cloud = config["elevenlabs"]
        headers = {"xi-api-key": get_api_key("ELEVENLABS_API_KEY")}
        if clip.kind == "whisper":
            voice = cloud["voice_id"] or get_api_key("MIYA_ASMR_ELEVENLABS_VOICE_ID")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", voice):
                raise ValueError("云端音色编号格式无效。")
            endpoint = f"/text-to-speech/{voice}"
            payload = {"text": f"{cloud['whisper_tag']} {clip.text.strip()}", "model_id": cloud["speech_model"]}
        else:
            endpoint = "/sound-generation"
            prompt = clip.text.strip() if clip.effect == "custom" else config["effect_prompts"][clip.effect]
            payload = {
                "text": prompt,
                "duration_seconds": clip.duration_seconds,
                "model_id": cloud["sound_model"],
                "prompt_influence": cloud["prompt_influence"],
            }
        data = await self._post_audio(
            cloud["api_url"].rstrip("/") + endpoint, payload, config, headers, {"output_format": "pcm_24000"}
        )
        # ElevenLabs' requested PCM format is raw signed 16-bit little-endian mono at 24 kHz.
        if len(data) % 2 or data.startswith((b"RIFF", b"ID3", b"{")):
            raise ValueError("云端未返回请求的 PCM 音频格式。")
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(24000)
            wav.writeframes(data)
        return await asyncio.to_thread(
            decode_audio, buffer.getvalue(), config["sample_rate"], config["max_duration_seconds"]
        )

    @staticmethod
    def _secret_fingerprint(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _speech_cache_key(self, clip: ASMRClip, config: dict) -> str:
        signature = {
            "version": 1,
            "provider": clip.provider,
            "text": clip.text.strip(),
            "sample_rate": config["sample_rate"],
            "voice": clip.voice,
            "model": clip.model,
            "instructions": clip.instructions,
            "speed": clip.speed,
        }
        if clip.provider == "speech_studio":
            from core.tts.speech_studio import load_config as load_studio_config

            studio = load_studio_config()
            signature["engine"] = {
                key: studio.get(key)
                for key in (
                    "base_url", "model", "voice", "speed", "instructions", "whisper_instructions",
                    "whisper_prefixes",
                )
            }
            signature["engine"]["api_key"] = self._secret_fingerprint(
                get_api_key("SPEECH_STUDIO_API_KEY")
            )
        elif clip.provider == "local_sovits":
            local = config["local_whisper"]
            tts_path = ROOT / "config/tts_config.json"
            tts = json.loads(tts_path.read_text(encoding="utf-8")) if tts_path.exists() else {}
            engine = tts.get("engines", {}).get("gpt_sovits", {})
            reference = Path(local["reference_audio"])
            try:
                reference_digest = hashlib.sha256(reference.read_bytes()).hexdigest()
            except OSError:
                reference_digest = ""
            signature["engine"] = {
                "api_url": engine.get("api_url", "http://127.0.0.1:9880"),
                "local_whisper": local,
                "reference_audio_digest": reference_digest,
            }
        else:
            cloud = config["elevenlabs"]
            signature["engine"] = {
                key: cloud.get(key)
                for key in ("api_url", "voice_id", "speech_model", "whisper_tag")
            }
            signature["engine"]["effective_voice"] = (
                cloud["voice_id"] or get_api_key("MIYA_ASMR_ELEVENLABS_VOICE_ID")
            )
            signature["engine"]["api_key"] = self._secret_fingerprint(get_api_key("ELEVENLABS_API_KEY"))
        encoded = json.dumps(signature, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _speech_cache_path(self, key: str, config: dict) -> Path:
        return self.storage(config) / "speech_cache" / f"{key}.wav"

    def _read_speech_cache(self, key: str, config: dict) -> np.ndarray | None:
        path = self._speech_cache_path(key, config)
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > config["max_audio_bytes"]:
                return None
            samples = decode_audio(path.read_bytes(), config["sample_rate"], config["max_duration_seconds"])
            return samples if np.any(samples) else None
        except (OSError, ValueError, RuntimeError):
            return None

    def _write_speech_cache(self, key: str, samples: np.ndarray, config: dict) -> None:
        import soundfile as sf

        buffer = io.BytesIO()
        sf.write(buffer, samples, config["sample_rate"], format="WAV", subtype="FLOAT")
        data = buffer.getvalue()
        if len(data) > config["max_audio_bytes"]:
            return
        path = self._speech_cache_path(key, config)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{key}.{uuid4().hex}.tmp")
        try:
            temporary.write_bytes(data)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    async def _generate_whisper_source(
        self, clip: ASMRClip, config: dict, *, force_regenerate: bool = False, source_id: str | None = None
    ) -> np.ndarray:
        if source_id and not force_regenerate:
            samples = await asyncio.to_thread(self._read_source, source_id, config, clip.text)
            if self._speech_cache_stats is not None:
                self._speech_cache_stats["reused_segments"] += 1
            await self._record_source(clip, samples, config, source_id)
            return samples
        cache_enabled = (config.get("speech") or {}).get("cache_enabled", True)
        key = await asyncio.to_thread(self._speech_cache_key, clip, config) if cache_enabled else ""
        if cache_enabled and not force_regenerate:
            cached = await asyncio.to_thread(self._read_speech_cache, key, config)
            if cached is not None:
                if self._speech_cache_stats is not None:
                    self._speech_cache_stats["reused_segments"] += 1
                await self._record_source(clip, cached, config)
                return cached
        if self._speech_cache_stats is not None:
            self._speech_cache_stats["synthesized_segments"] += 1
            if force_regenerate:
                self._speech_cache_stats["forced_segments"] += 1
        if clip.provider == "speech_studio":
            from core.tts.speech_studio import synthesize_audio

            data = await synthesize_audio(
                clip.text,
                voice=clip.voice,
                model=clip.model,
                fmt="wav",
                instructions=clip.instructions or None,
                whisper=True,
                speed=clip.speed,
            )
            samples = await asyncio.to_thread(
                decode_audio, data, config["sample_rate"], config["max_duration_seconds"]
            )
        elif clip.provider == "local_sovits":
            samples = await self._whisper_local(clip, config)
        else:
            samples = await self._cloud(clip, config)
        if not np.isfinite(samples).all():
            raise ValueError(get_text_message("asmr", "invalid_generated_audio"))
        silent = not np.any(samples)
        await self._record_source(clip, samples, config)
        if cache_enabled and not silent:
            try:
                await asyncio.to_thread(self._write_speech_cache, key, samples, config)
            except (OSError, RuntimeError, ValueError, ImportError) as exc:
                logger.warning("ASMR speech cache write failed: %s", type(exc).__name__)
        return samples

    def _read_source(self, source_id: str, config: dict, text: str, *, effect: bool = False) -> np.ndarray:
        if not re.fullmatch(r"[a-f0-9]{64}", source_id):
            raise ValueError("原始人声编号无效。")
        path = self.storage(config) / ("effect_sources" if effect else "speech_sources") / f"{source_id}.wav"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > config["max_audio_bytes"]:
            raise ValueError("找不到作品绑定的原始声音，请清除绑定后重新生成。")
        data = path.read_bytes()
        if hashlib.sha256(text.encode("utf-8") + b"\0" + data).hexdigest() != source_id:
            raise ValueError("作品原始声音与台词或校验值不匹配，请清除绑定后重新生成。")
        return decode_audio(data, config["sample_rate"], config["max_duration_seconds"])

    def _snapshot_source(self, samples: np.ndarray, config: dict, text: str, *, effect: bool = False) -> str:
        # Deterministic IEEE float WAV, without libsndfile's timestamped PEAK chunk.
        channels, rate = samples.shape[1], config["sample_rate"]
        pcm = np.asarray(samples, dtype="<f4").tobytes()
        header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ",
                             16, 3, channels, rate, rate * channels * 4, channels * 4, 32, b"data", len(pcm))
        data = header + pcm
        if len(data) > config["max_audio_bytes"]:
            raise ValueError("原始人声超过存储限制。")
        source_id = hashlib.sha256(text.encode("utf-8") + b"\0" + data).hexdigest()
        path = self.storage(config) / ("effect_sources" if effect else "speech_sources") / f"{source_id}.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            raise ValueError("原始人声存储路径无效。")
        if path.exists():
            if path.read_bytes() != data:
                raise ValueError("原始人声校验失败。")
            return source_id
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_bytes(data)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return source_id

    async def _record_source(self, clip: ASMRClip, samples: np.ndarray, config: dict, source_id: str | None = None):
        if self._speech_segment_info is not None:
            source_id = source_id or await asyncio.to_thread(self._snapshot_source, samples, config, clip.text)
            self._speech_segment_info.append({
                "text": clip.text, "silent": not np.any(samples), "source_id": source_id,
                "duration_seconds": len(samples) / config["sample_rate"],
            })

    async def generate_clip(self, clip: ASMRClip, config: dict) -> np.ndarray:
        self._effect_source_usage = {}
        if clip.kind == "effect" and clip.effect_source_id:
            path = self.storage(config) / "effect_sources" / f"{clip.effect_source_id}.json"
            if path.is_file() and not path.is_symlink():
                try:
                    usage = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(usage, dict):
                        self._effect_source_usage = usage
                except (OSError, ValueError):
                    pass
            return await asyncio.to_thread(self._read_source, clip.effect_source_id, config, "", effect=True)
        if clip.kind == "whisper" and clip.phrasing == "sentences":
            parts = []
            frames = 0
            gap = round(clip.sentence_gap_seconds * config["sample_rate"])
            for index, text in enumerate(speech_segments(clip, config)):
                part = await self._generate_whisper_source(
                    clip.model_copy(update={"text": text, "phrasing": "continuous", "regenerate_sentences": [],
                                            "source_ids": [], "sentence_motion": "continuous"}),
                    config,
                    force_regenerate=index in clip.regenerate_sentences,
                    source_id=clip.source_ids[index] if clip.source_ids else None,
                )
                if parts and parts[0].shape[1] != part.shape[1]:
                    raise ValueError(get_text_message("asmr", "speech_channel_mismatch"))
                frames += len(part) + (gap if parts else 0)
                if frames > round(config["max_duration_seconds"] * config["sample_rate"]):
                    raise ValueError(get_text_message("asmr", "speech_too_long"))
                fade = min(round(config["speech"]["join_fade_seconds"] * config["sample_rate"]), len(part) // 2)
                if fade:
                    part = part.copy()
                    part[:fade] *= np.linspace(0, 1, fade)[:, None]
                    part[-fade:] *= np.linspace(1, 0, fade)[:, None]
                if parts:
                    parts.append(np.zeros((gap, part.shape[1]), dtype=np.float32))
                parts.append(part)
            return np.concatenate(parts, axis=0)
        if clip.kind == "whisper":
            return await self._generate_whisper_source(
                clip, config, force_regenerate=bool(clip.regenerate_sentences),
                source_id=clip.source_ids[0] if clip.source_ids else None,
            )
        if clip.provider == "elevenlabs":
            return await self._cloud(clip, config)
        if clip.provider == "procedural":
            return await asyncio.to_thread(
                procedural_effect, clip.effect, clip.duration_seconds, config["sample_rate"], clip.seed
            )
        rng = np.random.default_rng(clip.seed)
        candidates = list(dict.fromkeys([clip.sample_id, *clip.sample_variants]))
        if clip.sample_playback == "gestures":
            sources = {}
            for item in candidates if clip.vary else [clip.sample_id]:
                sources[item] = await asyncio.to_thread(
                    decode_audio, self.sample_path(item, config).read_bytes(),
                    config["sample_rate"], config["max_duration_seconds"],
                )
            return self._gesture_track(sources, clip, config, rng, report=self._effect_source_usage)
        selected_id = str(rng.choice(candidates)) if clip.vary else clip.sample_id
        path = self.sample_path(selected_id, config)
        samples = await asyncio.to_thread(
            decode_audio, path.read_bytes(), config["sample_rate"], config["max_duration_seconds"]
        )
        count = round(clip.duration_seconds * config["sample_rate"])
        # Repeat short recordings with crossfades to avoid hard loop boundaries.
        fade = min(round(config["fade_seconds"] * config["sample_rate"]), len(samples) // 4)
        self._effect_source_usage = {
            "sample_ids": [selected_id], "playback": "loop",
            "source_duration_seconds": len(samples) / config["sample_rate"],
            "period_seconds": (len(samples) - fade) / config["sample_rate"],
            "loop_count": 1 + max(0, (count - len(samples) + len(samples) - fade - 1) // (len(samples) - fade)),
        }
        if count <= len(samples):
            offset = int(rng.integers(0, len(samples) - count + 1)) if clip.vary else 0
            return samples[offset : offset + count]
        source = samples.copy()
        if fade:
            source[:fade] *= np.linspace(0, 1, fade)[:, None]
            source[-fade:] *= np.linspace(1, 0, fade)[:, None]
        output = np.zeros((count, samples.shape[1]), dtype=np.float32)
        for offset in range(0, count, len(source) - fade):
            length = min(len(source), count - offset)
            output[offset : offset + length] += source[:length]
        return output

    @staticmethod
    def _gesture_track(sources: dict, clip: ASMRClip, config: dict, rng, *, report: dict | None = None) -> np.ndarray:
        rate = config["sample_rate"]
        count = round(clip.duration_seconds * rate)
        output = np.zeros((count, next(iter(sources.values())).shape[1]), dtype=np.float32)
        cursor, previous = 0, None
        actions = {}
        while cursor < count:
            # Only complete recorded actions fit; no cutting a gesture to fill the final gap.
            eligible = [key for key, value in sources.items() if len(value) <= count - cursor]
            if not eligible:
                break
            alternatives = [key for key in eligible if key != previous]
            selected = str(rng.choice(alternatives or eligible))
            actions[selected] = actions.get(selected, 0) + 1
            source = sources[selected].copy()
            fade = min(round(config["fade_seconds"] * rate), len(source) // 2)
            if fade:
                source[:fade] *= np.linspace(0, 1, fade)[:, None]
                source[-fade:] *= np.linspace(1, 0, fade)[:, None]
            output[cursor:cursor + len(source)] = source
            pause = rng.uniform(config["gestures"]["min_pause_seconds"], config["gestures"]["max_pause_seconds"])
            cursor += len(source) + max(1, round(pause * rate))
            previous = selected
        if previous is None:
            raise ValueError("音效时长不足以容纳一次完整动作，请增加时长或选用较短素材。")
        if report is not None:
            report.update(playback="gestures", sample_ids=list(actions), action_counts=actions)
        return output

    @asynccontextmanager
    async def _render_state(self):
        async with self._busy:
            try:
                yield
            finally:
                self._speech_cache_stats = None
                self._speech_segment_info = None
                self._effect_source_usage = {}

    async def render(self, request: ASMRRequest) -> dict:
        config = self.config()
        self.preflight(request, config)
        if self._active_session_id:
            raise RuntimeError("实时陪伴正在生成，请等它结束或先取消。")
        if self._busy.locked():
            raise RuntimeError("已有 ASMR 正在生成，请完成后再试。")
        async with self._render_state():
            async with asyncio.timeout(config["generation_timeout_seconds"]):
                record, audio = await self._render(request, config)
                await asyncio.to_thread(self._save, record, audio, config)
                return record

    @staticmethod
    def _session_blocks(request: ASMRSessionRequest) -> list[list[ASMRClip]]:
        """Pack clips by estimated duration without splitting underlay pairs."""
        units: list[list[ASMRClip]] = []
        index = 0
        while index < len(request.clips):
            clip = request.clips[index]
            unit = [clip]
            if index + 1 < len(request.clips) and request.clips[index + 1].placement == "under_previous":
                unit.append(request.clips[index + 1])
                index += 1
            units.append(unit)
            index += 1
        blocks: list[list[ASMRClip]] = []
        current: list[ASMRClip] = []
        current_seconds = 0.0
        for unit in units:
            estimates = [
                clip.duration_seconds if clip.kind == "effect" else max(4.0, len(clip.text.strip()) * 0.34)
                for clip in unit
            ]
            unit_seconds = max(estimates) if len(unit) > 1 and unit[1].placement == "under_previous" else sum(estimates)
            unit_seconds += sum(clip.gap_seconds for clip in unit if clip.placement != "under_previous")
            if current and current_seconds + unit_seconds > request.block_duration_seconds:
                blocks.append(current)
                current, current_seconds = [], 0.0
            current.extend(copy.deepcopy(unit))
            current_seconds += unit_seconds
        if current:
            blocks.append(current)
        for block in blocks:
            for clip in block:
                clip.start_seconds = None
        return blocks

    async def _run_session(self, session_id: str, request: ASMRSessionRequest) -> None:
        state = self._sessions[session_id]
        cancel = self._session_cancel[session_id]
        try:
            blocks = self._session_blocks(request)
            elapsed = 0.0
            index = 0
            while elapsed < request.max_duration_seconds:
                if cancel.is_set():
                    state["status"] = "cancelled"
                    break
                if index >= state["total_blocks"]:
                    state["total_blocks"] += len(blocks)
                clips = blocks[index % len(blocks)]
                state["current_block"] = index
                state["status"] = "generating"
                block_request = ASMRRequest(
                    title=f"{request.title[:64]} · {index + 1}",
                    seed=(request.seed + index) % (2 ** 32) if request.seed is not None else None,
                    clips=clips,
                )
                config = self.config()
                self.preflight(block_request, config)
                async with self._render_state():
                    async with asyncio.timeout(config["generation_timeout_seconds"]):
                        record, audio = await self._render(block_request, config)
                        await asyncio.to_thread(self._save, record, audio, config)
                elapsed += record["duration_seconds"]
                state["chunks"].append({
                    "index": index,
                    "render_id": record["id"],
                    "duration_seconds": record["duration_seconds"],
                    "ready": True,
                })
                state["duration_seconds"] = round(elapsed, 3)
                state["ready_blocks"] = len(state["chunks"])
                if elapsed >= request.max_duration_seconds:
                    state["total_blocks"] = len(state["chunks"])
                    state["status"] = "complete"
                    break
                state["status"] = "ready" if (index + 1) % len(blocks) == 0 else "generating"
                index += 1
        except asyncio.CancelledError:
            state["status"] = "cancelled"
            raise
        except Exception as exc:
            logger.error("ASMR session failed: %s", type(exc).__name__)
            state["status"] = "error"
            state["error"] = "实时陪伴生成失败，请检查声音服务配置。"
        finally:
            state["finished_at"] = datetime.now(UTC).isoformat()
            if self._active_session_id == session_id:
                self._active_session_id = None
            self._session_tasks.pop(session_id, None)
            self._session_cancel.pop(session_id, None)

    async def start_session(self, request: ASMRSessionRequest) -> dict:
        config = self.config()
        if not config["enabled"]:
            raise ValueError("ASMR 功能尚未启用。")
        if self._active_session_id or self._busy.locked():
            raise RuntimeError("已有 ASMR 生成任务正在运行，请完成或取消后再试。")
        blocks = self._session_blocks(request)
        if not blocks:
            raise ValueError("实时场景至少需要一个声音片段。")
        for clips in blocks:
            self.preflight(ASMRRequest(title=request.title, seed=request.seed, clips=clips), config)
        session_id = uuid4().hex
        state = {
            "id": session_id, "title": request.title.strip(), "status": "queued",
            "created_at": datetime.now(UTC).isoformat(), "total_blocks": len(blocks),
            "ready_blocks": 0, "current_block": None, "duration_seconds": 0,
            "max_duration_seconds": request.max_duration_seconds,
            "fade_after_seconds": request.fade_after_seconds,
            "fade_duration_seconds": request.fade_duration_seconds,
            "chunks": [], "error": None,
        }
        self._sessions[session_id] = state
        self._active_session_id = session_id
        self._session_cancel[session_id] = asyncio.Event()
        self._session_tasks[session_id] = asyncio.create_task(self._run_session(session_id, request))
        return copy.deepcopy(state)

    def session(self, session_id: str) -> dict:
        state = self._sessions.get(session_id)
        if state is None:
            raise FileNotFoundError(session_id)
        return copy.deepcopy(state)

    async def cancel_session(self, session_id: str) -> dict:
        state = self._sessions.get(session_id)
        if state is None:
            raise FileNotFoundError(session_id)
        if state["status"] in {"complete", "cancelled", "error"}:
            return copy.deepcopy(state)
        cancel = self._session_cancel.get(session_id)
        if cancel:
            cancel.set()
        task = self._session_tasks.get(session_id)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        state["status"] = "cancelled"
        self._session_tasks.pop(session_id, None)
        self._session_cancel.pop(session_id, None)
        if self._active_session_id == session_id:
            self._active_session_id = None
        return copy.deepcopy(state)

    async def _render(self, request: ASMRRequest, config: dict) -> tuple[dict, bytes]:
        self._speech_cache_stats = {"reused_segments": 0, "synthesized_segments": 0, "forced_segments": 0}
        self._speech_segment_info = []
        clips = []
        timeline = []
        end = 0.0
        seed = request.seed if request.seed is not None else secrets.randbits(32)
        previous, previous_start = None, 0.0
        recipe = request.model_copy(deep=True, update={"seed": seed})
        for index, clip in enumerate(recipe.clips):
            if clip.seed is None:
                clip.seed = int(np.random.SeedSequence([seed, index]).generate_state(1)[0])
            start = self.clip_start(clip, end, previous_start, previous)
            if start >= config["max_duration_seconds"]:
                raise ValueError("片段安排超过总时长限制。")
            samples = await self.generate_clip(clip, config)
            if clip.kind == "effect" and not clip.effect_source_id:
                clip.effect_source_id = await asyncio.to_thread(
                    self._snapshot_source, samples, config, "", effect=True
                )
                if self._effect_source_usage:
                    await asyncio.to_thread(self._save_effect_usage, clip.effect_source_id, config)
            sentence_info = []
            if clip.kind == "whisper":
                count = len(speech_segments(clip, config))
                sentence_info = self._speech_segment_info[-count:] if count else []
                if len(sentence_info) == count:
                    clip.source_ids = [item["source_id"] for item in sentence_info]
            detail_report = None
            if clip.detail_control:
                samples, detail_report = await asyncio.to_thread(
                    control_detail, samples, config["sample_rate"], config["detail_control"]
                )
            duration = len(samples) / config["sample_rate"]
            if duration <= 0 or start + duration > config["max_duration_seconds"]:
                raise ValueError("合成音频超过总时长限制，请缩短台词或减少片段。")
            positioned = MixClip(
                samples, start, clip.gain, clip.pan_start, clip.pan_end, clip.pan_curve, clip.stereo_mode,
                spatial_mode=clip.spatial_mode, proximity=clip.proximity,
            )
            clock, points = 0.0, []
            for sentence_index, item in enumerate(sentence_info):
                side = clip.pan_start if sentence_index % 2 == 0 else clip.pan_end
                item["start_seconds"] = clock
                points.extend([(clock, side), (clock + item["duration_seconds"], side)])
                clock += item["duration_seconds"] + clip.sentence_gap_seconds
            if clip.sentence_motion == "sentence_gaps" and len(points) >= 2:
                positioned.motion_points = points
            if clip.follow_previous_motion:
                anchor = clips[-1]
                positioned.pan_start, positioned.pan_end = anchor.pan_start, anchor.pan_end
                positioned.pan_curve, positioned.spatial_mode = anchor.pan_curve, anchor.spatial_mode
                positioned.proximity = anchor.proximity
                positioned.motion_duration = len(anchor.samples) / config["sample_rate"]
                positioned.motion_offset = start - anchor.start
                positioned.motion_points = anchor.motion_points
            clips.append(positioned)
            timeline.append(
                {
                    "kind": clip.kind,
                    "provider": clip.provider,
                    "start_seconds": round(start, 3),
                    "duration_seconds": round(duration, 3),
                    "seed": clip.seed,
                    "pan_start": positioned.pan_start,
                    "pan_end": positioned.pan_end,
                    "pan_curve": positioned.pan_curve,
                    "gain": clip.gain,
                    "channels": samples.shape[1],
                    "stereo_mode": clip.stereo_mode,
                    "spatial_mode": positioned.spatial_mode if samples.shape[1] == 1 else clip.stereo_mode,
                    "proximity": positioned.proximity,
                    "motion_duration_seconds": positioned.motion_duration,
                    "motion_offset_seconds": positioned.motion_offset,
                    "motion_points": positioned.motion_points,
                    "detail_control": detail_report,
                    "source_usage": copy.deepcopy(self._effect_source_usage) if clip.kind == "effect" else None,
                    "phrasing": clip.phrasing,
                    "sentence_count": len(speech_segments(clip, config)) if clip.kind == "whisper" else None,
                    "sentence_gap_seconds": clip.sentence_gap_seconds if clip.phrasing == "sentences" else 0,
                    "sentences": sentence_info if clip.phrasing == "sentences" else [],
                    "silent_warning": clip.kind == "whisper" and (
                        not np.any(samples) or any(item["silent"] for item in sentence_info)
                    ),
                }
            )
            end = max(end, start + duration)
            previous, previous_start = clip, start
        quality = {}
        audio = await asyncio.to_thread(mix_clips, clips, config, report=quality)
        record = {
            "id": uuid4().hex,
            "title": request.title.strip() or "ASMR",
            "created_at": datetime.now(UTC).isoformat(),
            "duration_seconds": round(end, 3),
            "sample_rate": config["sample_rate"],
            "channels": 2,
            "output_subtype": config.get("output_subtype", "PCM_16"),
            "seed": seed,
            "quality": quality,
            "hrtf": quality.pop("hrtf", None),
            "speech_cache": dict(self._speech_cache_stats),
            "warnings": [
                get_text_message("asmr", "silent_whisper_warning")
                for item in timeline if item["silent_warning"]
            ],
            "recipe": recipe.model_dump(exclude_none=True),
            "clips": timeline,
        }
        for clip in recipe.clips:
            clip.regenerate_sentences = []
        record["recipe"] = recipe.model_dump(exclude_none=True)
        record["quality"] = await asyncio.to_thread(analyze_wav, audio, record)
        return record, audio

    def _save_effect_usage(self, source_id: str, config: dict) -> None:
        path = self.storage(config) / "effect_sources" / f"{source_id}.json"
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(self._effect_source_usage, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def _save(self, record: dict, audio: bytes, config: dict) -> None:
        directory = self.storage(config) / "renders"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / record["id"]
        audio_path = path.with_suffix(".wav")
        try:
            audio_path.write_bytes(audio)
            path.with_suffix(".json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        except OSError:
            audio_path.unlink(missing_ok=True)
            raise

    async def compare(self, options: ASMRComparisonRequest) -> dict:
        from core.asmr.comparison import comparison_recipes, shared_peak_attenuation

        config = self.config()
        baseline = await asyncio.to_thread(self.render_record, options.baseline_id)
        if not baseline.get("recipe"):
            raise ValueError("这份作品没有保存编排，请先生成一份新作品。")
        a_request, b_request, changes = comparison_recipes(baseline, options)
        # Validate both versions before any rendering, using the same configuration snapshot.
        self.preflight(a_request, config)
        self.preflight(b_request, config)
        if self._busy.locked():
            raise RuntimeError("已有 ASMR 正在生成，请完成后再试。")
        async with self._render_state():
            async with asyncio.timeout(config["generation_timeout_seconds"]):
                a, a_audio = await self._render(a_request, config)
                b, b_audio = await self._render(b_request, config)
                audio = await asyncio.to_thread(shared_peak_attenuation, [a, b], [a_audio, b_audio])
                for record, data in zip([a, b], audio, strict=True):
                    record["quality"] = await asyncio.to_thread(analyze_wav, data, record)
                group = {
                    "id": uuid4().hex, "baseline_id": options.baseline_id, "axis": options.axis,
                    "created_at": datetime.now(UTC).isoformat(), "a_id": a["id"], "b_id": b["id"],
                    "changes": changes, "level_mode": "shared_peak_attenuation", "seed": a["seed"],
                }
                for variant, record, partner in [("a", a, b), ("b", b, a)]:
                    record["comparison"] = {
                        "id": group["id"], "axis": options.axis, "variant": variant,
                        "baseline_id": options.baseline_id, "paired_render_id": partner["id"],
                    }
                await asyncio.to_thread(self._save_comparison, group, [a, b], audio, config)
                return {**group, "a": a, "b": b}

    def _save_comparison(self, group: dict, records: list[dict], audio: list[bytes], config: dict):
        directory = self.storage(config) / "comparisons"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{group['id']}.json"
        temporary = path.with_suffix(".tmp")
        try:
            for record, data in zip(records, audio, strict=True):
                self._save(record, data, config)
            temporary.write_text(json.dumps(group, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        except OSError:
            for record in records:
                stem = self.storage(config) / "renders" / record["id"]
                stem.with_suffix(".wav").unlink(missing_ok=True)
                stem.with_suffix(".json").unlink(missing_ok=True)
            raise
        finally:
            temporary.unlink(missing_ok=True)

    def comparison_record(self, comparison_id: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{32}", comparison_id):
            raise FileNotFoundError(comparison_id)
        path = self.storage(self.config()) / "comparisons" / f"{comparison_id}.json"
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(comparison_id)
        group = json.loads(path.read_text(encoding="utf-8"))
        if group.get("id") != comparison_id:
            raise ValueError("A/B 对比记录无效。")
        return {**group, "a": self.render_record(group["a_id"]), "b": self.render_record(group["b_id"])}

    def save_comparison_feedback(self, comparison_id: str, feedback: ASMRComparisonFeedback) -> dict:
        with self._feedback_lock:
            group = self.comparison_record(comparison_id)
            group.pop("a")
            group.pop("b")
            group["feedback"] = feedback.model_dump()
            path = self.storage(self.config()) / "comparisons" / f"{comparison_id}.json"
            temporary = path.with_suffix(f".{uuid4().hex}.tmp")
            try:
                temporary.write_text(json.dumps(group, ensure_ascii=False), encoding="utf-8")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            return group["feedback"]

    def audio_path(self, render_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", render_id):
            raise FileNotFoundError(render_id)
        directory = (self.storage(self.config()) / "renders").resolve()
        path = directory / f"{render_id}.wav"
        if path.is_symlink() or path.resolve().parent != directory or not path.is_file():
            raise FileNotFoundError(render_id)
        return path

    def render_record(self, render_id: str) -> dict:
        path = self.audio_path(render_id).with_suffix(".json")
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(render_id)
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("id") != render_id:
            raise ValueError("作品记录无效。")
        quality_path = path.with_suffix(".quality.json")
        if quality_path.is_file() and not quality_path.is_symlink():
            try:
                saved = json.loads(quality_path.read_text(encoding="utf-8"))
                stat = path.with_suffix(".wav").stat()
                if (saved["audio_size"] == stat.st_size and saved["audio_mtime_ns"] == stat.st_mtime_ns
                        and saved["quality"]["analysis_version"] == ANALYSIS_VERSION):
                    record["quality"] = saved["quality"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
        feedback_path = path.with_suffix(".feedback.json")
        if feedback_path.exists() and not feedback_path.is_symlink():
            try:
                record["feedback"] = ASMRFeedback.model_validate_json(
                    feedback_path.read_text(encoding="utf-8")
                ).model_dump(exclude_none=True)
            except (OSError, ValueError):
                pass
        try:
            record["feedback_marks"] = self._read_feedback_marks(path.with_suffix(".marks.json"))
        except (OSError, ValueError):
            record["feedback_marks"] = []
        return record

    def analyze_render(self, render_id: str) -> dict:
        """Backfill diagnostics without rewriting audio, recipe, feedback or pair records."""
        with self._quality_lock:
            record = self.render_record(render_id)
            path = self.audio_path(render_id)
            stat = path.stat()
            data = path.read_bytes()
            quality = analyze_wav(data, record)
            after = path.stat()
            if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                raise ValueError("作品音频在检查期间发生变化，请重试。")
            saved = {"audio_sha256": hashlib.sha256(data).hexdigest(), "audio_size": stat.st_size,
                     "audio_mtime_ns": stat.st_mtime_ns, "quality": quality}
            target = path.with_suffix(".quality.json")
            temporary = path.with_suffix(f".{uuid4().hex}.tmp")
            try:
                temporary.write_text(json.dumps(saved, ensure_ascii=False, allow_nan=False), encoding="utf-8")
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
            return quality

    def history(self) -> list[dict]:
        directory = self.storage(self.config()) / "renders"
        entries = []
        for path in directory.glob("*.json"):
            if not re.fullmatch(r"[a-f0-9]{32}", path.stem) or path.is_symlink():
                continue
            try:
                entries.append(self.render_record(path.stem))
            except (OSError, ValueError):
                continue
        return sorted(entries, key=lambda entry: entry["created_at"], reverse=True)[:50]

    async def import_sample(self, data: bytes, title: str) -> dict:
        import soundfile as sf

        config = self.config()
        if len(data) > config["max_audio_bytes"] or not data.startswith(b"RIFF"):
            raise ValueError("请导入大小在限制内的 WAV 素材。")
        try:
            info = sf.info(io.BytesIO(data))
        except (RuntimeError, OSError) as exc:
            raise ValueError(get_text_message("asmr", "invalid_sample")) from exc
        # Validate without conversion; keep the exact uploaded master for future renders.
        await asyncio.to_thread(decode_audio, data, info.samplerate, config["max_duration_seconds"])
        record = {
            "id": uuid4().hex,
            "title": title.strip()[:80] or "WAV",
            "sample_rate": info.samplerate,
            "channels": info.channels,
            "subtype": info.subtype,
            "duration_seconds": round(info.duration, 3),
        }
        directory = self.storage(config) / "samples"
        directory.mkdir(parents=True, exist_ok=True)
        audio_path = directory / f"{record['id']}.wav"
        try:
            await asyncio.to_thread(audio_path.write_bytes, data)
            await asyncio.to_thread(
                audio_path.with_suffix(".json").write_text, json.dumps(record, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            audio_path.unlink(missing_ok=True)
            raise
        return record

    def save_feedback(self, render_id: str, feedback: ASMRFeedback) -> dict:
        audio_path = self.audio_path(render_id)
        if feedback.at_seconds is not None:
            import soundfile as sf

            if feedback.at_seconds > sf.info(audio_path).duration:
                raise ValueError("听感标记超出作品时长。")
        path = audio_path.with_suffix(".feedback.json")
        temporary = audio_path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(feedback.model_dump_json(exclude_none=True), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return feedback.model_dump(exclude_none=True)

    @staticmethod
    def _read_feedback_marks(path: Path) -> list[dict]:
        if path.is_symlink():
            raise ValueError("听感标记存储路径无效。")
        if not path.exists():
            return []
        marks = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(marks, list) or len(marks) > 100:
            raise ValueError("听感标记记录无效。")
        for mark in marks:
            if not isinstance(mark, dict) or not re.fullmatch(r"[a-f0-9]{32}", str(mark.get("id", ""))):
                raise ValueError("听感标记记录无效。")
            ASMRFeedbackMark.model_validate({key: value for key, value in mark.items()
                                            if key not in {"id", "created_at"}})
        return marks

    def add_feedback_mark(self, render_id: str, feedback: ASMRFeedbackMark) -> dict:
        import soundfile as sf

        audio_path = self.audio_path(render_id)
        if feedback.at_seconds > sf.info(audio_path).duration:
            raise ValueError("听感标记超出作品时长。")
        path = audio_path.with_suffix(".marks.json")
        with self._feedback_lock:
            marks = self._read_feedback_marks(path)
            if len(marks) >= 100:
                raise ValueError("每段作品最多保存 100 条听感标记。")
            mark = {"id": uuid4().hex, "created_at": datetime.now(UTC).isoformat(),
                    **feedback.model_dump(exclude_none=True)}
            marks.append(mark)
            temporary = path.with_suffix(f".{uuid4().hex}.tmp")
            try:
                temporary.write_text(json.dumps(marks, ensure_ascii=False), encoding="utf-8")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            return mark

    def save_sample_metadata(self, sample_id: str, metadata: ASMRSampleMetadata) -> dict:
        import soundfile as sf

        audio_path = self.sample_path(sample_id, self.config())
        channels = sf.info(audio_path).channels
        if ((metadata.spatial_type == "mono_dry" and channels != 1)
                or (metadata.spatial_type in {"stereo", "binaural"} and channels != 2)):
            raise ValueError("素材空间类型与实际声道数量不符。")
        path = audio_path.with_suffix(".json")
        if path.is_symlink():
            raise ValueError("素材信息路径无效。")
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"title": sample_id}
        record.update(metadata.model_dump())
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return {**record, "id": sample_id}

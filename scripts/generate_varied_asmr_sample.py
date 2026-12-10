"""Generate a varied, local-only three-minute ASMR accompaniment preview."""

import asyncio
import io
import json
import sys
import wave
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.asmr.models import ASMRClip, ASMRSessionRequest  # noqa: E402
from core.asmr.service import ASMRService  # noqa: E402


RATE = 48_000
OUT_DIR = ROOT / "data" / "asmr" / "renders"
MANIFEST = ROOT / "data" / "asmr" / "verification" / "varied-3min-sample.json"
PREVIEW = OUT_DIR / "varied-3min-companion-preview.wav"


PASSAGES = [
    "今天辛苦了，先把外面的事情放到一边。这里很安静，弥娅会陪你把呼吸慢慢找回来。",
    "我们不用马上睡着，先听一会儿手边的小声音。肩颈如果还紧着，就让它一点一点松开。",
    "弥娅正在替你整理这段安静的时间，像把桌面上零散的小东西轻轻收好。你只要待在这里就好。",
    "如果脑子里还有几件没完成的事，也可以先记在明天。现在这一小会儿，只留给你自己。",
    "房间里的声音正在变轻，呼吸也可以变得更慢。你不需要回应，听见这一点点陪伴就够了。",
    "接下来让夜晚自己往前走吧。弥娅会把声音放远一些，陪你慢慢睡着。",
]
EFFECTS = ["brush", "rub", "tap", "brush", "rub", "brush"]
PANS = [(-0.32, 0.28), (0.28, -0.25), (-0.2, 0.2), (0.3, -0.3), (-0.25, 0.2), (0.15, -0.12)]


def build_clips() -> list[ASMRClip]:
    clips: list[ASMRClip] = []
    for index, (text, effect, (pan_start, pan_end)) in enumerate(zip(PASSAGES, EFFECTS, PANS, strict=True)):
        clips.append(
            ASMRClip(
                kind="whisper",
                provider="speech_studio",
                text=text,
                speed=0.9 if index < 4 else 0.84,
                phrasing="sentences",
                sentence_gap_seconds=0.72 if index < 4 else 0.95,
                sentence_motion="sentence_gaps",
                gain=0.85 if index < 4 else 0.78,
                spatial_mode="near_ear",
                proximity=0.82,
                pan_start=pan_start,
                pan_end=pan_end,
                pan_curve="linger",
                gap_seconds=0,
            )
        )
        clips.append(
            ASMRClip(
                kind="effect",
                provider="procedural",
                effect=effect,
                duration_seconds=30,
                placement="under_previous",
                gap_seconds=0,
                gain=0.2 if index < 4 else 0.16,
                spatial_mode="near_ear",
                proximity=0.78,
                follow_previous_motion=True,
            )
        )
    return clips


def apply_preview_fade(audio: bytes, fade_start: float, fade_duration: float) -> bytes:
    samples, rate = sf.read(io.BytesIO(audio), dtype="float32", always_2d=True)
    start = min(len(samples), round(fade_start * rate))
    end = min(len(samples), round((fade_start + fade_duration) * rate))
    if end > start:
        samples[start:end] *= np.linspace(1.0, 0.0, end - start, dtype=np.float32)[:, None]
        if end < len(samples):
            samples[end:] = 0
    output = io.BytesIO()
    sf.write(output, samples, rate, subtype="PCM_24", format="WAV")
    return output.getvalue()


async def main() -> None:
    service = ASMRService()
    request = ASMRSessionRequest(
        title="弥娅三分钟多样化实时陪伴试听",
        seed=20261210,
        clips=build_clips(),
        max_duration_seconds=180,
        block_duration_seconds=30,
        fade_after_seconds=150,
        fade_duration_seconds=30,
    )
    created = await service.start_session(request)
    task = service._session_tasks[created["id"]]
    print(json.dumps({"event": "started", "session": created}, ensure_ascii=False), flush=True)
    await task
    state = service.session(created["id"])
    print(json.dumps({"event": "finished", "session": state}, ensure_ascii=False), flush=True)
    if state["status"] != "complete":
        raise RuntimeError(state.get("error") or f"session ended as {state['status']}")

    chunks = []
    for item in state["chunks"]:
        wav_path = OUT_DIR / f"{item['render_id']}.wav"
        audio, rate = sf.read(wav_path, dtype="float32", always_2d=True)
        if rate != RATE:
            raise RuntimeError(f"unexpected sample rate {rate}")
        chunks.append(audio)
    joined = np.concatenate(chunks, axis=0)
    joined_wav = io.BytesIO()
    sf.write(joined_wav, joined, RATE, subtype="PCM_24", format="WAV")
    PREVIEW.write_bytes(apply_preview_fade(joined_wav.getvalue(), 150, 30))

    transcript = []
    for index, item in enumerate(state["chunks"]):
        record = json.loads((OUT_DIR / f"{item['render_id']}.json").read_text(encoding="utf-8"))
        whisper = next(clip for clip in record["clips"] if clip["kind"] == "whisper")
        transcript.append(
            {
                "block": index + 1,
                "render_id": item["render_id"],
                "start_seconds": round(sum(chunk["duration_seconds"] for chunk in state["chunks"][:index]), 3),
                "duration_seconds": item["duration_seconds"],
                "text": [sentence["text"] for sentence in whisper["sentences"]],
                "speech_source_ids": [sentence["source_id"] for sentence in whisper["sentences"]],
            }
        )
    manifest = {
        "session": state,
        "preview": str(PREVIEW.relative_to(ROOT)),
        "preview_duration_seconds": round(len(joined) / RATE, 3),
        "sample_rate": RATE,
        "fade": {"start_seconds": 150, "duration_seconds": 30},
        "unique_passages": len({line for block in transcript for line in block["text"]}),
        "transcript": transcript,
    }
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"event": "preview", "path": str(PREVIEW), "manifest": str(MANIFEST), "duration": len(joined) / RATE}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())

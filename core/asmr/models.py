"""Explicit provider selection prevents unexpected cloud calls or voice fallback."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from config.config_utils import get_text_message


class ASMRClip(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    kind: Literal["whisper", "effect"]
    provider: Literal["local_sovits", "speech_studio", "local_sample", "procedural", "elevenlabs"]
    voice: str | None = Field(default=None, max_length=160)
    model: Literal["higgs", "drama3", "tts-1", "tts-1-hd", "gpt-4o-mini-tts"] | None = None
    instructions: str = Field(default="", max_length=1200)
    text: str = Field(default="", max_length=1200)
    effect: Literal["tap", "brush", "rub", "ear_cleaning", "custom"] = "tap"
    sample_id: str = Field(default="", max_length=80)
    sample_variants: list[str] = Field(default_factory=list, max_length=8)
    seed: int | None = Field(default=None, ge=0, le=4294967295)
    vary: bool = False
    speed: float | None = Field(default=None, ge=0.5, le=1.5)
    phrasing: Literal["continuous", "sentences"] = "continuous"
    sentence_gap_seconds: float = Field(default=0.65, ge=0, le=2)
    regenerate_sentences: list[int] = Field(default_factory=list, max_length=8)
    source_ids: list[Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] = Field(default_factory=list, max_length=8)
    effect_source_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    sentence_motion: Literal["continuous", "sentence_gaps"] = "continuous"
    detail_control: bool = False
    sample_playback: Literal["loop", "gestures"] = "loop"
    duration_seconds: float = Field(default=8, ge=0.5, le=30)
    start_seconds: float | None = Field(default=None, ge=0, le=300)
    gap_seconds: float = Field(default=0.5, ge=0, le=10)
    gain: float = Field(default=0.7, ge=0, le=1)
    pan_start: float = Field(default=0, ge=-1, le=1)
    pan_end: float = Field(default=0, ge=-1, le=1)
    pan_curve: Literal["linear", "smooth", "linger"] = "smooth"
    stereo_mode: Literal["preserve", "balance"] = "preserve"
    spatial_mode: Literal["pan", "near_ear", "hrtf"] = "pan"
    proximity: float = Field(default=0.85, ge=0, le=1)
    placement: Literal["after", "under_previous"] = "after"
    follow_previous_motion: bool = False

    @model_validator(mode="after")
    def compatible_provider(self):
        if self.source_ids and self.kind != "whisper":
            raise ValueError("只有耳语可以绑定原始人声。")
        if self.effect_source_id and self.kind != "effect":
            raise ValueError("只有音效可以绑定原始音效。")
        if self.sentence_motion == "sentence_gaps" and (self.kind != "whisper" or self.phrasing != "sentences"):
            raise ValueError("句间换耳需要按句合成耳语。")
        if self.sample_playback == "gestures" and self.provider != "local_sample":
            raise ValueError("动作播放需要本地音效素材。")
        if (
            any(index < 0 for index in self.regenerate_sentences)
            or len(set(self.regenerate_sentences)) != len(self.regenerate_sentences)
            or (self.regenerate_sentences and (self.kind != "whisper" or self.phrasing != "sentences"))
        ):
            raise ValueError("只可重新表演指定的分句耳语。")
        if self.kind != "whisper" and self.phrasing != "continuous":
            raise ValueError(get_text_message("asmr", "invalid_delivery"))
        if self.follow_previous_motion and self.placement != "under_previous":
            raise ValueError(get_text_message("asmr", "invalid_follow_motion"))
        if self.placement == "under_previous" and (self.kind != "effect" or self.start_seconds is not None):
            raise ValueError(get_text_message("asmr", "invalid_placement"))
        if self.sample_variants and self.provider != "local_sample":
            raise ValueError(get_text_message("asmr", "invalid_variants"))
        if self.speed is not None and self.provider not in {"speech_studio", "local_sovits"}:
            raise ValueError(get_text_message("asmr", "invalid_speed"))
        if self.kind == "whisper":
            if self.provider not in {"local_sovits", "speech_studio", "elevenlabs"} or not self.text.strip():
                raise ValueError("耳语需要台词，并选择本地语音或云端语音。")
        elif self.provider in {"local_sovits", "speech_studio"}:
            raise ValueError("本地语音引擎不能生成纯音效。")
        elif self.provider == "local_sample" and not self.sample_id:
            raise ValueError("请选择本地音效素材。")
        elif self.provider == "procedural" and self.effect not in {"tap", "brush", "rub"}:
            raise ValueError("合成预览仅支持敲击、刷拭和摩擦；掏耳请用素材或云端生成。")
        elif self.provider == "elevenlabs" and self.effect == "custom" and not self.text.strip():
            raise ValueError("请填写音效描述。")
        return self


class ASMRRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    title: str = Field(default="弥娅的 ASMR", min_length=1, max_length=80)
    seed: int | None = Field(default=None, ge=0, le=4294967295)
    clips: list[ASMRClip] = Field(min_length=1, max_length=24)


class ASMRSessionRequest(BaseModel):
    """A long accompaniment delivered as independently playable render blocks."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    title: str = Field(default="弥娅陪你待一会儿", min_length=1, max_length=80)
    seed: int | None = Field(default=None, ge=0, le=4294967295)
    clips: list[ASMRClip] = Field(min_length=1, max_length=24)
    max_duration_seconds: int = Field(default=1800, ge=60, le=3600)
    block_duration_seconds: int = Field(default=120, ge=30, le=300)
    fade_after_seconds: int | None = Field(default=None, ge=0, le=3600)
    fade_duration_seconds: float = Field(default=8, ge=0.5, le=3600)


class ASMRFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    comfort: int | None = Field(default=None, ge=1, le=5)
    tingles: int | None = Field(default=None, ge=1, le=5)
    note: str = Field(default="", max_length=300)
    at_seconds: float | None = Field(default=None, ge=0, le=300)

    @model_validator(mode="after")
    def has_feedback(self):
        if self.comfort is None and self.tingles is None and not self.note.strip():
            raise ValueError("请选择至少一项评分，或写下听感。")
        return self


class ASMRFeedbackMark(ASMRFeedback):
    at_seconds: float = Field(ge=0, le=300)


class ASMRComparisonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    baseline_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    axis: Literal["spatial", "silence", "effects"]
    spatial_mode: Literal["pan", "near_ear", "hrtf"] = "near_ear"
    proximity: float = Field(default=0.85, ge=0, le=1)
    sentence_gap_seconds: float = Field(default=0.65, ge=0, le=2)
    effect_level: float = Field(default=0, ge=0, le=1)


class ASMRComparisonFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preference: Literal["a", "b", "tie", "undecided"]
    note: str = Field(default="", max_length=300)


class ASMRSampleMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material: str = Field(default="", max_length=80)
    action: str = Field(default="", max_length=80)
    spatial_type: Literal["unspecified", "mono_dry", "stereo", "binaural"] = "unspecified"
    source: str = Field(default="", max_length=500)
    license: str = Field(default="", max_length=300)

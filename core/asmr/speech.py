"""Explicit phrase planning; preserve punctuation, breaths and source endings."""

import re

from config.config_utils import get_text_message
from core.asmr.models import ASMRClip


def speech_segments(clip: ASMRClip, config: dict) -> list[str]:
    if clip.kind != "whisper" or clip.phrasing == "continuous":
        return [clip.text]
    settings = config.get("speech")
    if not settings:
        raise ValueError(get_text_message("asmr", "missing_speech_config"))
    # Closing quotes remain attached to their sentence. Decimal points/abbreviations
    # are deliberately not default boundaries; commas keep natural clause context.
    boundaries = re.escape(settings["sentence_boundaries"])
    closing = re.escape(settings["closing_quotes"])
    segments = [part.strip() for part in re.findall(rf".+?(?:[{boundaries}]+[{closing}]*|$)", clip.text, re.DOTALL)]
    segments = [part for part in segments if part]
    if not segments or len(segments) > settings["max_segments"]:
        raise ValueError(get_text_message("asmr", "too_many_sentences", limit=settings["max_segments"]))
    return segments

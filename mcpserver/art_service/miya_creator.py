"""弥娅专属创作规则。

这个模块只负责把弥娅的身份锚点和生活化创作请求组合成提示词，不负责上传
参考图，也不替代局部表情工作流。参考图/姿势控制接入前，所有自由创作都
明确标记为本地、无参考图上传的草稿模式。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


MIYA_CREATIVE_MODES = {
    "free_pose": {
        "label": "自由姿势",
        "description": "根据弥娅的状态、场景和生活情境生成新的静态画面。当前本地身份锚点提示词模式，不上传参考图。",
        "reference_policy": "local_prompt_only",
    },
    "reference_pose": {
        "label": "参考图姿势创作",
        "description": "使用本机 ComfyUI 的 Qwen Image 2.1 参考图条件，允许改变姿势、场景和穿搭；参考图不离开本机。",
        "reference_policy": "local_reference_image",
    },
    "expression_local": {
        "label": "局部表情",
        "description": "固定原图，只对指定区域做局部重绘；使用现有独立工作流。",
        "reference_policy": "local_masked_workflow",
    },
    "video_first_frame": {
        "label": "首帧视频",
        "description": "使用用户确认的静态图作为首帧，再交给本地或明确选择的云端视频流程。",
        "reference_policy": "explicit_first_frame",
    },
}


DEFAULT_PROFILE: dict[str, Any] = {
    "identity_anchor": (
        "Miya Almeuss, Miya, the First Anchor; adult feminine anime character; "
        "very long silver-blue hair flowing below the hips; clear ice-blue eyes; "
        "pale porcelain skin; elegant tall slender proportions; calm intelligent presence"
    ),
    "visual_anchor": (
        "delicate anime illustration, fine translucent silver-blue hair strands, soft face contours, "
        "layered luminous colors and subtle violet-blue accents, restrained rim light, "
        "natural anatomy and light motivated by the scene"
    ),
    "signature_anchor": (
        "a refined blue floral hair ornament may be retained as her signature; "
        "the blue-white Origin Pattern is hidden by default and only visible when the scene calls for it"
    ),
    "negative_anchor": (
        "different character, different hair color, different eye color, short hair, "
        "random costume, unrelated franchise character, chibi, deformed anatomy, "
        "extra fingers, fused hands, plastic skin, harsh oversaturated neon, "
        "unmotivated art-style change, watermark, text, logo"
    ),
    "style_modes": {
        "default": "preserve the same soft rendering, not the reference composition or moonlight; use lighting appropriate to the new scene",
        "life": "allow natural daylight, warm indoor light, rain, dawn or dusk while preserving Miya's visual language",
        "special": "only use a distinct art style when the request explicitly marks it as a dream, memory or style experiment",
    },
}


def load_profile(config_dir: str | Path | None = None) -> dict[str, Any]:
    """Load the editable profile while keeping a safe built-in fallback."""

    profile = json.loads(json.dumps(DEFAULT_PROFILE, ensure_ascii=False))
    if config_dir is None:
        return profile
    path = Path(config_dir) / "miya_creator.json"
    if not path.is_file():
        return profile
    try:
        user_profile = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return profile
    if not isinstance(user_profile, dict):
        return profile
    for key in ("identity_anchor", "visual_anchor", "signature_anchor", "negative_anchor"):
        value = user_profile.get(key)
        if isinstance(value, str) and value.strip():
            profile[key] = value.strip()
    style_modes = user_profile.get("style_modes")
    if isinstance(style_modes, dict):
        for key, value in style_modes.items():
            if isinstance(key, str) and isinstance(value, str) and value.strip():
                profile["style_modes"][key] = value.strip()
    return profile


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def _section(label: str, value: Any) -> str:
    value = _clean(value)
    return f"{label}: {value}" if value else ""


def build_miya_prompt(
    prompt: str,
    *,
    state: str = "",
    scene: str = "",
    outfit: str = "",
    lighting: str = "",
    style_mode: str = "default",
    origin_pattern: bool = False,
    config_dir: str | Path | None = None,
) -> str:
    """Build a stable identity prompt for the first local free-pose mode."""

    profile = load_profile(config_dir)
    style_mode = _clean(style_mode) or "default"
    style_rule = profile["style_modes"].get(style_mode, profile["style_modes"]["default"])
    signature = profile["signature_anchor"]
    if origin_pattern:
        signature += "; Origin Pattern visible as soft blue-white porcelain-like lines under the skin, never as a tattoo or circuitry"
    else:
        signature += "; keep the Origin Pattern hidden unless the requested scene naturally calls for its reveal"

    parts = [
        profile["identity_anchor"],
        profile["visual_anchor"],
        signature,
        f"Style boundary: {style_rule}",
        _section("Miya's current state", state),
        _section("Scene and activity", scene),
        _section("Context-appropriate outfit", outfit),
        _section("Lighting", lighting),
        _section("Requested composition and pose", prompt),
    ]
    return ", ".join(part for part in parts if part)


def build_miya_negative_prompt(extra: str = "", config_dir: str | Path | None = None) -> str:
    profile = load_profile(config_dir)
    values = [profile["negative_anchor"], _clean(extra)]
    return ", ".join(value for value in values if value)


def creative_metadata(mode: str = "free_pose") -> dict[str, str | bool]:
    details = MIYA_CREATIVE_MODES.get(mode)
    if details is None:
        raise ValueError(f"未知的弥娅创作模式: {mode}")
    return {
        "mode": mode,
        "mode_label": details["label"],
        "reference_policy": details["reference_policy"],
        "reference_uploaded": False,
    }

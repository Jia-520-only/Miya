"""Reference roles and local delivery checks for Miya's Qwen workflow."""

from pathlib import PurePosixPath

from PIL import Image

from .comfy_workflows import relative_media_path

_SUPPORT = "同一个弥娅的补充视角，仅参考五官、发型与身体特征，不复用背景、服装或姿势。"
REFERENCE_ROLES = {
    "reference_image": ("5", "人物主图：保持弥娅的五官、发型、发色和瞳色，不复制该图的构图、服装或背景。"),
    "identity_reference_2": ("11", _SUPPORT),
    "identity_reference_3": ("12", _SUPPORT),
    "style_reference": ("15", "只参考画法：细腻发丝、柔和边缘、通透色层与克制的轮廓光。不要复制该图的人物、服装、姿势、构图、背景或时间；光线服从新场景。"),
    "scene_reference": ("13", "只参考空间、陈设与环境光，不复制图中的人物、衣着或文字。"),
    "pose_reference": ("14", "只参考朝向、重心、四肢与手脚位置，不复制图中的脸、衣服、背景或示意线。"),
}
REFERENCE_OPTIONS = {
    **{name: rule for name, (_, rule) in REFERENCE_ROLES.items() if name != "reference_image"},
    "allow_transparency": "布尔值，默认 false；只有明确要透明画面时才设 true。",
}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def with_reference_instructions(prompt: str, roles) -> str:
    instructions = [f"图{i}：{REFERENCE_ROLES[role][1]}" for i, role in enumerate(roles, 1)]
    return "\n".join([*instructions, "创作要求：" + prompt])


def configure_reference_graph(graph, options):
    inputs = graph["6"]["inputs"]
    primary = graph["5"]["inputs"]["image"]
    if not primary or primary == "__none__":
        raise ValueError("参考图创作需要 reference_image：先用 upload_media 导入本机图片")
    if not isinstance(options.get("allow_transparency", False), bool):
        raise ValueError("allow_transparency 必须为布尔值 true 或 false")

    instructions = []
    for role, (node, _) in REFERENCE_ROLES.items():
        image = primary if role == "reference_image" else options.get(role, "")
        if not isinstance(image, str):
            raise ValueError(f"{role} 必须是本机 ComfyUI input 内的图片名")
        if not image and role != "reference_image":
            continue
        image = relative_media_path(image)
        if PurePosixPath(image).suffix.lower() not in _IMAGE_SUFFIXES:
            raise ValueError(f"{role} 只接受 PNG、JPEG、WebP 或 BMP 图片")
        graph[node] = {"class_type": "LoadImage", "inputs": {"image": image}}
        index = len(instructions) + 1
        inputs[f"images.image_{index}"] = [node, 0]
        instructions.append(role)
    inputs["prompt"] = with_reference_instructions(inputs["prompt"], instructions)


def reference_metadata(graph, parameters):
    return {
        "reference_asset": graph["5"]["inputs"]["image"],
        "reference_assets": {
            role: graph[node]["inputs"]["image"]
            for role, (node, _) in REFERENCE_ROLES.items()
            if node in graph
        },
        "allow_transparency": parameters.get("allow_transparency", False),
    }


def inspect_reference_output(path, allow_transparency):
    """Decode the PNG and flag missing pixels without altering the candidate."""
    try:
        with Image.open(path) as image:
            image.load()
            if image.format != "PNG":
                return {"reason": "invalid_png"}
            if not allow_transparency and ("A" in image.getbands() or "transparency" in image.info):
                alpha = image.convert("RGBA").getchannel("A")
                missing = sum(alpha.histogram()[:16])
                if missing:
                    return {"reason": "unexpected_transparency", "near_transparent_pixels": missing}
    except (OSError, ValueError, Image.DecompressionBombError):
        return {"reason": "invalid_png"}
    return None

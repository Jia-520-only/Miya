"""Private reference handling shared by the desktop artboard and status drawings."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import UUID

import httpx

from core.path_resolver import get_data_dir
from mcpserver.art_service.miya_reference import REFERENCE_ROLES
from webnet.artnet.providers.base import ArtGenerationResult


COLLECTION_STYLE = Path("references/collection_style.png")


async def local_reference_parameters(workshop, references: dict[str, bytes]) -> dict[str, str]:
    """Only upload normalized files to the loopback-only ComfyUI workshop."""
    if not references:
        return {}
    result = {}
    with TemporaryDirectory(prefix="miya-art-ref-") as directory:
        for role in REFERENCE_ROLES:
            if role not in references:
                continue
            path = Path(directory) / f"{role}.png"
            await asyncio.to_thread(path.write_bytes, references[role])
            uploaded = await workshop.handle({"action": "upload_media", "file_path": str(path)})
            if uploaded.get("status") != "success":
                raise ValueError("ComfyUI did not accept the reference")
            result[role] = uploaded["input_name"]
    return result


async def draw_local_reference(prompt, negative_prompt, width, height, seed, references) -> ArtGenerationResult:
    from mcpserver.art_service.comfyui import ComfyUIWorkshop

    started = monotonic()
    result = ArtGenerationResult(task_id="", provider="comfyui", model="Qwen Image 2.1", prompt=prompt,
                                 width=width, height=height, seed=seed)
    try:
        async with asyncio.timeout(510):
            workshop = ComfyUIWorkshop(data_dir=get_data_dir() / "artwork" / "comfyui")
            params = await local_reference_parameters(workshop, references)
            params.update(width=width, height=height, num_images=1, allow_transparency=False,
                          negative_prompt=negative_prompt, style_mode="life")
            if seed is not None:
                params["seed"] = seed
            task = await workshop.handle({"action": "generate", "workflow": "miya_reference",
                                          "prompt": prompt, "parameters_json": params})
            if task.get("status") != "queued":
                raise ValueError("task not queued")
            prompt_id = str(UUID(task["prompt_id"]))
            result.task_id = prompt_id
            while True:
                task = await workshop.handle({"action": "get_task", "prompt_id": prompt_id, "wait_seconds": 15})
                if task.get("status") not in {"queued", "running"}:
                    break
                await asyncio.sleep(2)
            paths = task.get("local_paths", [])
            if task.get("status") == "needs_review":
                result.error = "候选图未通过不透明 PNG 检查，未收入画廊。"
            elif task.get("status") != "success" or len(paths) != 1:
                result.error = "本机参考图工作流没有返回可用图片。"
            else:
                path = Path(paths[0]).resolve()
                if not path.is_relative_to((workshop.data_dir / prompt_id).resolve()) or path.suffix.lower() != ".png":
                    raise ValueError("invalid local output path")
                result.images = [await asyncio.to_thread(path.read_bytes)]
    except TimeoutError:
        result.error = "本机绘图等待超时，未自动重试。已排队的任务可能仍在 ComfyUI 中。"
    except httpx.RequestError:
        result.error = "无法连接本机 ComfyUI，请检查服务是否已启动。"
    except (OSError, ValueError, KeyError, RuntimeError, httpx.HTTPStatusError):
        result.error = "本机参考图工作流未完成，请检查 ComfyUI、Qwen 模型及人物主图。"
    finally:
        result.generation_time = monotonic() - started
    return result

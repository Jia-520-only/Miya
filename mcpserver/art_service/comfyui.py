"""弥娅的本地 ComfyUI 工作台：提示词助手、绘图和视频任务。"""

import asyncio
import json
import mimetypes
import secrets
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx

from core.path_resolver import get_config_dir, get_data_dir
from .comfy_workflows import MEDIA_EXTENSIONS, inspect_workflow, relative_media_path, search_workflows, submit_workflow
from .miya_creator import (
    MIYA_CREATIVE_MODES,
    build_miya_negative_prompt,
    build_miya_prompt,
    creative_metadata,
)
from .miya_reference import REFERENCE_OPTIONS, configure_reference_graph, inspect_reference_output, reference_metadata


WORKFLOWS = {
    "image": {
        "description": "Illustrious XL 动漫绘图，默认 768×1024；prompt 使用英文标签。",
        "family": "Illustrious XL",
        "parameters": {
            "prompt": ("6", "text"),
            "negative_prompt": ("7", "text"),
            "width": ("5", "width"),
            "height": ("5", "height"),
            "num_images": ("5", "batch_size"),
            "seed": ("3", "seed"),
            "steps": ("3", "steps"),
            "cfg": ("3", "cfg"),
            "checkpoint": ("4", "ckpt_name"),
        },
    },
    "video": {
        "description": "H3 W6A8 图生视频，默认 288×512、5秒、4步、静音。先上传 first_frame；可先绘图再上传绘图结果。prompt 使用中文动作与镜头描述。",
        "family": "MiniMax H3 视频生成",
        "parameters": {
            "prompt": ("1", "prompt"),
            "width": ("1", "width"),
            "height": ("1", "height"),
            "seed": ("1", "seed"),
            "seconds": ("1", "seconds"),
            "audio_mode": ("1", "audio_mode"),
            "first_frame": ("10", "image"),
            "last_frame": ("3", "last_frame"),
            "finish_mode": ("5", "finish_mode"),
            **{f"image_{i}": ("3", f"image_{i}") for i in range(1, 6)},
            **{f"video_{i}": ("3", f"video_{i}") for i in range(1, 3)},
            **{f"audio_{i}": ("3", f"audio_{i}") for i in range(1, 4)},
        },
    },
    "miya_free": {
        "description": "弥娅自由创作：本地身份锚点提示词模式，可自由选择状态、姿势、场景和生活化穿搭；当前不上传参考图。",
        "family": "Miya 自主创作 · Illustrious XL",
        "base_workflow": "image",
        "parameters": {
            "prompt": ("6", "text"),
            "negative_prompt": ("7", "text"),
            "width": ("5", "width"),
            "height": ("5", "height"),
            "num_images": ("5", "batch_size"),
            "seed": ("3", "seed"),
            "steps": ("3", "steps"),
            "cfg": ("3", "cfg"),
            "checkpoint": ("4", "ckpt_name"),
        },
        "creative_parameters": {
            "state": "弥娅当前的情绪或状态",
            "scene": "生活场景和正在做的事",
            "outfit": "符合天气、活动和身份的穿搭",
            "lighting": "光线或时间，可留空",
            "style_mode": "default / life / special",
            "origin_pattern": "是否让原初纹显现",
        },
    },
    "miya_reference": {
        "description": "弥娅参考图创作：本机 Qwen Image 2.1。可更换人物主图，按需添加辅助人物图、画风图、场景图或姿势图，不上传云端。",
        "family": "Miya 参考图创作 · Qwen Image 2.1",
        "parameters": {
            "prompt": ("6", "prompt"),
            "negative_prompt": ("6", "negative_prompt"),
            "width": ("7", "width"),
            "height": ("7", "height"),
            "num_images": ("7", "batch_size"),
            "seed": ("8", "seed"),
            "steps": ("8", "steps"),
            "cfg": ("8", "cfg"),
            "reference_image": ("5", "image"),
            "resolution": ("6", "resolution"),
            "checkpoint": ("1", "unet_name"),
            "clip": ("3", "clip_name"),
            "vae": ("4", "vae_name"),
        },
        "creative_parameters": {
            "state": "弥娅当前的情绪或状态",
            "scene": "生活场景和正在做的事",
            "outfit": "符合天气、活动和身份的穿搭",
            "lighting": "光线或时间，可留空",
            "style_mode": "default / life / special",
            "origin_pattern": "是否让原初纹显现",
        },
    },
}


def _base_workflow_name(name):
    return WORKFLOWS[name].get("base_workflow", name)


class ComfyUIWorkshop:
    def __init__(self, config_dir=None, data_dir=None):
        self.config_dir = Path(config_dir) if config_dir is not None else get_config_dir() / "artnet"
        self.data_dir = Path(data_dir) if data_dir is not None else get_data_dir() / "artwork" / "comfyui"
        config = json.loads((self.config_dir / "providers.json").read_text(encoding="utf-8"))["providers"]["comfyui"]
        if not config.get("enabled"):
            raise ValueError("请先在 config/artnet/providers.json 启用 comfyui")
        self.base_url = config.get("base_url", "http://127.0.0.1:8188").rstrip("/")
        parsed = urlsplit(self.base_url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username
        ):
            raise ValueError("ComfyUI 工作台只连接本机 HTTP 服务")

    async def _json(self, client, method, path, **kwargs):
        response = await client.request(method, self.base_url + path, **kwargs)
        if response.is_error:
            raise ValueError(f"ComfyUI HTTP {response.status_code}: {response.text[:2000]}")
        data = response.json()
        if isinstance(data, dict) and data.get("error"):
            raise ValueError(f"ComfyUI: {data['error']}")
        return data

    async def queue_depth(self) -> int:
        async with httpx.AsyncClient(timeout=3) as client:
            queue = await self._json(client, "GET", "/queue")
        return len(queue["queue_pending"]) + len(queue["queue_running"])

    def _workflow(self, name):
        if name not in WORKFLOWS:
            raise ValueError("workflow 请选择 image、video、miya_free 或 miya_reference")
        base_name = _base_workflow_name(name)
        return json.loads((self.config_dir / "comfyui_workflows" / f"{base_name}.json").read_text(encoding="utf-8"))

    def build_prompt(self, name, prompt, parameters):
        graph = self._workflow(name)
        bindings = WORKFLOWS[name]["parameters"]
        parameters = dict(parameters)
        reference_options = (
            {key: parameters.pop(key) for key in REFERENCE_OPTIONS if key in parameters}
            if name == "miya_reference"
            else {}
        )
        if name in ("miya_free", "miya_reference"):
            creative_values = {
                key: parameters.pop(key, "")
                for key in WORKFLOWS[name]["creative_parameters"]
            }
            requested_prompt = prompt or parameters.get("prompt", "")
            if not any(
                str(value or "").strip()
                for value in (
                    requested_prompt,
                    creative_values["state"],
                    creative_values["scene"],
                    creative_values["outfit"],
                    creative_values["lighting"],
                )
            ):
                raise ValueError("弥娅自由创作至少需要提供状态、场景、穿搭、光线或画面描述")
            extra_negative = parameters.get("negative_prompt", "")
            prompt = build_miya_prompt(
                requested_prompt,
                state=creative_values["state"],
                scene=creative_values["scene"],
                outfit=creative_values["outfit"],
                lighting=creative_values["lighting"],
                style_mode=creative_values["style_mode"] or "default",
                origin_pattern=creative_values["origin_pattern"] is True,
                config_dir=self.config_dir,
            )
            parameters["negative_prompt"] = build_miya_negative_prompt(extra_negative, self.config_dir)
            output_node = "9" if name == "miya_free" else "10"
            graph[output_node]["inputs"]["filename_prefix"] = (
                "Miya/creative/free_pose" if name == "miya_free" else "Miya/creative/reference_pose"
            )
        values = {"seed": secrets.randbits(63), **parameters}
        if prompt:
            values["prompt"] = prompt
        unknown = values.keys() - bindings.keys()
        if unknown:
            raise ValueError(f"不支持的参数: {', '.join(sorted(unknown))}；先用 describe_workflow 查看参数")
        for key, value in values.items():
            node, field = bindings[key]
            default = graph[node]["inputs"][field]
            if isinstance(default, bool):
                valid = isinstance(value, bool)
            elif isinstance(default, int):
                valid = isinstance(value, int) and not isinstance(value, bool)
            elif isinstance(default, float):
                valid = isinstance(value, (int, float)) and not isinstance(value, bool)
            else:
                valid = isinstance(value, str)
            if not valid:
                raise ValueError(f"参数 {key} 类型应为 {type(default).__name__}")
            if (
                key in ("first_frame", "last_frame", "reference_image")
                or key.startswith(("image_", "video_", "audio_"))
            ):
                value = relative_media_path(value) if value != "__none__" else value
            graph[node]["inputs"][field] = value
        if name == "miya_reference":
            configure_reference_graph(graph, reference_options)
            if "resolution" not in parameters:
                size = max(graph["7"]["inputs"]["width"], graph["7"]["inputs"]["height"])
                graph["6"]["inputs"]["resolution"] = max(512, min(2048, ((size + 31) // 32) * 32))
            elif not 512 <= parameters["resolution"] <= 2048 or parameters["resolution"] % 32:
                raise ValueError("resolution 应为 512–2048 之间的 32 的倍数")
        prompt_node, prompt_field = bindings["prompt"]
        if not graph[prompt_node]["inputs"][prompt_field].strip():
            raise ValueError("请提供 prompt")
        if name == "video" and not graph["10"]["inputs"]["image"]:
            raise ValueError(
                "视频需要 first_frame：先 upload_media 上传图片，再把返回的 input_name 放入 parameters_json"
            )
        return graph

    async def handle(self, call):
        action = str(call.get("action", "")).strip()
        name = str(call.get("workflow") or "image").strip()
        parameters = call.get("parameters_json") or "{}"
        if isinstance(parameters, str):
            parameters = json.loads(parameters)
        if not isinstance(parameters, dict):
            raise ValueError("parameters_json 必须是 JSON 对象")
        async with httpx.AsyncClient(
            base_url=self.base_url, timeout=30, trust_env=False, follow_redirects=False
        ) as client:
            if action == "search_workflows":
                items = await self._json(client, "GET", "/h3_console/workflow-hub/catalog")
                matches = search_workflows(items.get("items", []), str(call.get("query") or ""), call.get("limit", 6))
                return {
                    "status": "success",
                    "query": str(call.get("query") or ""),
                    "count": len(matches),
                    "workflows": matches,
                    "instructions": "根据名称、用途分类和需求选择 workflow_path，再调用 describe_workflow 查看参数。",
                }
            if action == "describe_workflow" and call.get("workflow_path"):
                workflow_path = str(call.get("workflow_path") or "").strip()
                details = await inspect_workflow(client, workflow_path)
                details.pop("_workflow")
                details.pop("_schemas")
                return {"status": "success", **details}
            if action == "generate_workflow":
                workflow_path = str(call.get("workflow_path") or "").strip()
                details, result = await submit_workflow(
                    client, workflow_path, str(call.get("prompt") or ""), parameters
                )
                prompt_id = str(uuid.UUID(result["prompt_id"]))
                task_dir = self.data_dir / prompt_id
                task_dir.mkdir(parents=True, exist_ok=True)
                (task_dir / "task.json").write_text(
                    json.dumps(
                        {
                            "workflow": details["name"],
                            "workflow_path": details["workflow_path"],
                            "base_url": self.base_url,
                            "prompt_id": prompt_id,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                return {
                    "status": "queued",
                    "prompt_id": prompt_id,
                    "workflow_path": details["workflow_path"],
                    "workflow": details["name"],
                    "message": "已提交；稍后用 get_task 查询，同一任务不要重复提交。",
                }
            if action == "list_workflows":
                stats = await self._json(client, "GET", "/system_stats")
                return {
                    "status": "success",
                    "base_url": self.base_url,
                    "devices": stats.get("devices", []),
                    "workflows": [
                        {"name": key, "description": value["description"]} for key, value in WORKFLOWS.items()
                    ],
                    "instructions": "固定流程可用 assist_prompt 后 generate；要按需求挑选已保存流程时，search_workflows 取少量候选，再 describe_workflow 和 generate_workflow。所有提交都必须 get_task 确认完成后才能声称出图/出片；取得 local_paths 后用 send_platform_file 发送。",
                }
            if action == "describe_workflow" and not call.get("workflow_path"):
                graph = self._workflow(name)
                return {
                    "status": "success",
                    "workflow": name,
                    "description": WORKFLOWS[name]["description"],
                    "parameters": {
                        key: graph[node]["inputs"][field]
                        for key, (node, field) in WORKFLOWS[name]["parameters"].items()
                    },
                    **(
                        {"creative_parameters": WORKFLOWS[name]["creative_parameters"]}
                        if name in ("miya_free", "miya_reference")
                        else {}
                    ),
                    **({"reference_options": REFERENCE_OPTIONS} if name == "miya_reference" else {}),
                }
            if action == "assist_prompt":
                if name == "miya_reference":
                    graph = self.build_prompt(name, str(call.get("prompt") or ""), parameters)
                    return {
                        "status": "success",
                        "workflow": name,
                        "prompt": graph["6"]["inputs"]["prompt"],
                        "negative_prompt": graph["6"]["inputs"]["negative_prompt"],
                        **creative_metadata("reference_pose"),
                        **reference_metadata(graph, parameters),
                    }
                self._workflow(name)
                if name == "miya_free":
                    creative = WORKFLOWS[name]["creative_parameters"]
                    return {
                        "status": "success",
                        "workflow": name,
                        "prompt": build_miya_prompt(
                            str(call.get("prompt") or ""),
                            state=parameters.get("state", ""),
                            scene=parameters.get("scene", ""),
                            outfit=parameters.get("outfit", ""),
                            lighting=parameters.get("lighting", ""),
                            style_mode=parameters.get("style_mode", "default"),
                            origin_pattern=parameters.get("origin_pattern") is True,
                            config_dir=self.config_dir,
                        ),
                        "negative_prompt": build_miya_negative_prompt(
                            parameters.get("negative_prompt", ""), self.config_dir
                        ),
                        "reference_uploaded": False,
                        "reference_policy": MIYA_CREATIVE_MODES["free_pose"]["reference_policy"],
                        "creative_parameters": creative,
                    }
                return await self._json(
                    client,
                    "POST",
                    "/h3_console/cloud-chat",
                    json={
                        "user_message": str(call.get("prompt") or ""),
                        "mode": "generate",
                        "workflow_family": WORKFLOWS[name]["family"],
                        "workflow_task": "中文需求转英文动漫绘图标签"
                        if name == "image"
                        else "视频生成：主体、动作、镜头与光线",
                        **{
                            key: parameters[key]
                            for key in (
                                "width",
                                "height",
                                "seed",
                                "steps",
                                "cfg",
                                "current_prompt",
                                "current_negative_prompt",
                            )
                            if key in parameters
                        },
                    },
                    timeout=180,
                )
            if action == "upload_media":
                path = Path(str(call.get("file_path") or ""))
                if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in MEDIA_EXTENSIONS:
                    raise ValueError("file_path 须为本机图片、视频或音频的绝对路径")
                with path.open("rb") as source:
                    result = await self._json(
                        client,
                        "POST",
                        "/upload/image",
                        files={
                            "image": (
                                uuid.uuid4().hex + path.suffix.lower(),
                                source,
                                mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                            )
                        },
                        data={"type": "input", "subfolder": "miya", "overwrite": "false"},
                        timeout=300,
                    )
                input_name = relative_media_path(f"{result.get('subfolder', '')}/{result['name']}".lstrip("/"))
                return {"status": "success", "input_name": input_name}
            if action == "generate":
                graph = self.build_prompt(name, str(call.get("prompt") or ""), parameters)
                result = await self._json(client, "POST", "/prompt", json={"prompt": graph, "client_id": "miya-art"})
                prompt_id = str(uuid.UUID(result["prompt_id"]))
                task_dir = self.data_dir / prompt_id
                task_dir.mkdir(parents=True, exist_ok=True)
                (task_dir / "task.json").write_text(
                    json.dumps(
                        {
                            "workflow": name,
                            "base_url": self.base_url,
                            "prompt_id": prompt_id,
                            **(
                                creative_metadata("free_pose" if name == "miya_free" else "reference_pose")
                                if name in ("miya_free", "miya_reference")
                                else {}
                            ),
                            **(
                                reference_metadata(graph, parameters)
                                if name == "miya_reference"
                                else {}
                            ),
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                return {
                    "status": "queued",
                    "prompt_id": prompt_id,
                    "workflow": name,
                    "message": "已提交；稍后用 get_task 查询，同一任务不要重复提交。",
                }
            if action == "get_task":
                deadline = asyncio.get_running_loop().time() + min(20, max(0, float(call.get("wait_seconds", 20))))
                while True:
                    result = await self.get_task(client, str(call.get("prompt_id") or ""))
                    remaining = deadline - asyncio.get_running_loop().time()
                    if result["status"] not in ("queued", "running") or remaining <= 0:
                        return result
                    await asyncio.sleep(min(2, remaining))
        raise ValueError(
            "action 请选择 search_workflows / describe_workflow / generate_workflow / list_workflows / assist_prompt / upload_media / generate / get_task"
        )

    async def get_task(self, client, prompt_id):
        prompt_id = str(uuid.UUID(prompt_id))
        task_dir = self.data_dir / prompt_id
        record = task_dir / "task.json"
        if not record.is_file():
            raise ValueError("没有这个弥娅工作台任务；请使用 generate 返回的 prompt_id")
        task = json.loads(record.read_text(encoding="utf-8"))
        if task["base_url"] != self.base_url:
            raise ValueError("任务属于另一个 ComfyUI 地址，请恢复原地址后查询")
        history = await self._json(client, "GET", f"/history/{prompt_id}")
        entry = history.get(prompt_id)
        if entry is None:
            queue = await self._json(client, "GET", "/queue")
            for key, state in (("queue_running", "running"), ("queue_pending", "queued")):
                if any(item[1] == prompt_id for item in queue.get(key, [])):
                    return {"status": state, "prompt_id": prompt_id}
            return {
                "status": "unknown",
                "prompt_id": prompt_id,
                "message": "队列和历史中均未找到任务；可能重启或清除了历史。请检查 ComfyUI，不要自动重新提交。",
            }
        status = entry.get("status", {})
        for kind, details in status.get("messages", []):
            if kind in ("execution_error", "execution_interrupted"):
                return {
                    "status": "error",
                    "prompt_id": prompt_id,
                    "error": details.get("exception_message") or kind,
                    "node_type": details.get("node_type"),
                    "node_id": details.get("node_id"),
                }
        if status.get("status_str") == "error":
            return {"status": "error", "prompt_id": prompt_id, "error": "ComfyUI 执行失败，请检查本机日志"}
        if not status.get("completed"):
            return {"status": "running", "prompt_id": prompt_id}
        files = []
        seen = set()
        for output in entry.get("outputs", {}).values():
            for key in ("images", "gifs", "videos", "audio"):
                for item in output.get(key, []):
                    if not isinstance(item, dict) or not item.get("filename") or item.get("type") != "output":
                        continue
                    relative = relative_media_path(f"{item.get('subfolder', '')}/{item['filename']}".lstrip("/"))
                    if relative in seen:
                        continue
                    seen.add(relative)
                    target = (task_dir / relative).resolve()
                    if not target.is_relative_to(task_dir.resolve()):
                        raise ValueError("ComfyUI 返回了无效的输出路径")
                    params = {field: item.get(field, "") for field in ("filename", "subfolder", "type")}
                    if not target.is_file():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        partial = target.with_suffix(target.suffix + ".part")
                        async with client.stream(
                            "GET", self.base_url + "/view", params=params, timeout=300
                        ) as response:
                            response.raise_for_status()
                            with partial.open("wb") as destination:
                                async for chunk in response.aiter_bytes():
                                    destination.write(chunk)
                        partial.replace(target)
                    files.append(
                        {"local_path": target.as_posix(), "view_url": self.base_url + "/view?" + urlencode(params)}
                    )
        if not files:
            return {"status": "error", "prompt_id": prompt_id, "error": "任务已结束，但没有可交付的图片/视频/音频文件"}
        if task["workflow"] == "miya_reference":
            checks = await asyncio.gather(*(
                asyncio.to_thread(inspect_reference_output, item["local_path"], task.get("allow_transparency") is True)
                for item in files
            ))
            issues = [
                {"local_path": item["local_path"], **check}
                for item, check in zip(files, checks, strict=True)
                if check is not None
            ]
            if issues:
                return {
                    "status": "needs_review",
                    "prompt_id": prompt_id,
                    "workflow": task["workflow"],
                    "quality_issues": issues,
                    "review_paths": [item["local_path"] for item in files],
                    "message": "候选图有透明缺口或 PNG 解码异常，已保留供检查；不要当作成图发送或自动重新提交。",
                }
        return {
            "status": "success",
            "prompt_id": prompt_id,
            "workflow": task["workflow"],
            **(
                {
                    "creative": {
                        key: task[key]
                        for key in (
                            "mode", "mode_label", "reference_policy", "reference_uploaded",
                            "reference_asset", "reference_assets", "allow_transparency",
                        )
                        if key in task
                    }
                }
                if task.get("mode")
                else {}
            ),
            "files": files,
            "local_paths": [item["local_path"] for item in files],
            "message": "生成完成；可用 send_platform_file 发送 local_paths 中的文件。",
        }

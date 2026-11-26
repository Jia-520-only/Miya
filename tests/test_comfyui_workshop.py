import asyncio
import json
import shutil
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from mcpserver.art_service.comfyui import ComfyUIWorkshop
from mcpserver.art_service.comfy_workflows import _normalize_legacy_widgets, build_api_prompt, search_workflows
from mcpserver.art_service.service import ArtService


@pytest.fixture
def workshop(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "providers.json").write_text(
        json.dumps(
            {
                "providers": {
                    "comfyui": {
                        "enabled": True,
                        "base_url": "http://127.0.0.1:3198",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    shutil.copytree(
        Path(__file__).resolve().parents[1] / "config/artnet/comfyui_workflows", config / "comfyui_workflows"
    )
    return ComfyUIWorkshop(config_dir=config, data_dir=tmp_path / "output")


def mock_client(monkeypatch, handler):
    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        "mcpserver.art_service.comfyui.httpx.AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs),
    )


def task_record(workshop, prompt_id):
    directory = workshop.data_dir / prompt_id
    directory.mkdir(parents=True)
    (directory / "task.json").write_text(
        json.dumps({"workflow": "video", "base_url": workshop.base_url}), encoding="utf-8"
    )


def test_video_defaults_and_user_values(workshop):
    graph = workshop.build_prompt(
        "video", "镜头缓慢推进", {"first_frame": "miya/frame.png", "seconds": 12.5, "width": 352, "height": 640}
    )
    assert graph["1"]["inputs"]["width"] == 352
    assert graph["1"]["inputs"]["height"] == 640
    assert graph["1"]["inputs"]["seconds"] == 12.5
    assert graph["1"]["inputs"]["replacement_identity"] == "原版 · pro4500"
    assert graph["1"]["inputs"]["audio_mode"] == "静音 · 最快"
    assert graph["10"]["class_type"] == "LoadImage"
    assert workshop._workflow("video")["10"]["inputs"]["image"] == ""


def test_miya_free_builds_identity_anchored_prompt(workshop):
    graph = workshop.build_prompt(
        "miya_free",
        "坐在窗边读书，肩线自然放松",
        {
            "state": "有点困，但在等佳回来",
            "scene": "夜里的房间",
            "outfit": "柔软的白蓝色家居服",
            "lighting": "窗外月光和一盏很弱的暖灯",
            "style_mode": "life",
            "origin_pattern": True,
            "seed": 42,
        },
    )
    positive = graph["6"]["inputs"]["text"]
    negative = graph["7"]["inputs"]["text"]
    assert "Miya Almeuss" in positive
    assert "silver-blue" in positive
    assert "有点困" in positive
    assert "Origin Pattern visible" in positive
    assert "different character" in negative
    assert graph["3"]["inputs"]["seed"] == 42
    assert graph["9"]["inputs"]["filename_prefix"] == "Miya/creative/free_pose"


def test_miya_free_assist_prompt_is_local_and_explicitly_private(workshop):
    result = asyncio.run(
        workshop.handle(
            {
                "action": "assist_prompt",
                "workflow": "miya_free",
                "prompt": "在雨天撑伞回家",
                "parameters_json": json.dumps({"state": "想念佳", "style_mode": "life"}),
            }
        )
    )
    assert result["status"] == "success"
    assert result["reference_uploaded"] is False
    assert result["reference_policy"] == "local_prompt_only"
    assert "在雨天撑伞回家" in result["prompt"]


def test_miya_free_rejects_empty_request(workshop):
    with pytest.raises(ValueError, match="至少需要提供"):
        workshop.build_prompt("miya_free", "", {})


def test_miya_free_generate_records_creative_metadata(workshop, monkeypatch):
    prompt_id = str(uuid4())

    def handler(request):
        data = json.loads(request.content)
        assert "Miya Almeuss" in data["prompt"]["6"]["inputs"]["text"]
        return httpx.Response(200, json={"prompt_id": prompt_id})

    mock_client(monkeypatch, handler)
    result = asyncio.run(
        workshop.handle(
            {
                "action": "generate",
                "workflow": "miya_free",
                "prompt": "在窗边安静地等佳",
                "parameters_json": json.dumps({"state": "温柔而平静", "seed": 7}),
            }
        )
    )
    assert result["status"] == "queued"
    task = json.loads((workshop.data_dir / prompt_id / "task.json").read_text(encoding="utf-8"))
    assert task["mode"] == "free_pose"
    assert task["reference_policy"] == "local_prompt_only"
    assert task["reference_uploaded"] is False


def test_miya_reference_builds_qwen_edit_graph(workshop):
    graph = workshop.build_prompt(
        "miya_reference",
        "让弥娅站在雨后的窗边，身体转向窗外，回头看向画面，姿态自然",
        {
            "reference_image": "miya_moonlight_v1_reference.png",
            "state": "安静而有一点想念",
            "scene": "雨后的室内窗边",
            "outfit": "白蓝色柔软针织外套和长裙",
            "style_mode": "life",
            "origin_pattern": False,
            "width": 768,
            "height": 896,
            "seed": 43780621,
        },
    )
    assert graph["1"]["class_type"] == "UNETLoader"
    assert graph["1"]["inputs"]["unet_name"] == "qwen_image_2.1_int8_convrot.safetensors"
    assert graph["5"]["inputs"]["image"] == "miya_moonlight_v1_reference.png"
    assert graph["6"]["inputs"]["images.image_1"] == ["5", 0]
    assert "Miya Almeuss" in graph["6"]["inputs"]["prompt"]
    assert "身体转向窗外" in graph["6"]["inputs"]["prompt"]
    assert graph["7"]["inputs"]["height"] == 896
    assert graph["8"]["inputs"]["seed"] == 43780621
    assert graph["10"]["inputs"]["filename_prefix"] == "Miya/creative/reference_pose"


def test_miya_reference_requires_a_real_reference_asset(workshop):
    with pytest.raises(ValueError, match="参考图创作需要"):
        workshop.build_prompt("miya_reference", "换一个自然站姿", {"reference_image": "__none__"})


def test_miya_reference_role_order_and_sparse_slots(workshop):
    graph = workshop.build_prompt("miya_reference", "看书", {
        "reference_image": "miya/main.png",
        "identity_reference_3": "miya/profile.webp",
        "scene_reference": "miya/room.jpg",
        "pose_reference": "miya/pose.png",
        "resolution": 768,
    })
    inputs = graph["6"]["inputs"]
    assert [inputs[f"images.image_{i}"] for i in range(1, 5)] == [["5", 0], ["12", 0], ["13", 0], ["14", 0]]
    assert "images.image_5" not in inputs and "11" not in graph
    assert "图3：只参考空间" in inputs["prompt"] and "图4：只参考朝向" in inputs["prompt"]
    assert graph["5"]["inputs"]["image"] == "miya/main.png"
    assert inputs["resolution"] == 768
    assert "13" not in workshop.build_prompt("miya_reference", "看书", {})


@pytest.mark.parametrize("parameters", [
    {"scene_reference": "https://example.com/room.png"},
    {"pose_reference": "../pose.png"},
    {"identity_reference_2": "C:/temp/face.png"},
    {"scene_reference": "miya/scene.mp4"},
    {"reference_image": "miya/song.wav"},
    {"identity_reference_3": ["6", 0]},
    {"allow_transparency": "true"},
    {"resolution": 765},
])
def test_miya_reference_rejects_invalid_options(workshop, parameters):
    with pytest.raises(ValueError):
        workshop.build_prompt("miya_reference", "看书", parameters)


@pytest.mark.parametrize(("alpha", "allow", "expected"), [
    (0, False, "unexpected_transparency"),
    (15, False, "unexpected_transparency"),
    (254, False, None),
    (0, True, None),
    (None, True, "invalid_png"),
])
def test_miya_reference_checks_delivery_and_records_roles(workshop, monkeypatch, alpha, allow, expected):
    prompt_id = str(uuid4())
    visits = []
    payload = b"not a png"
    if alpha is not None:
        image = Image.new("RGBA", (8, 8), (0, 100, 200, 255))
        image.putpixel((4, 4), (0, 100, 200, alpha))
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        payload = buffer.getvalue()

    def handler(request):
        visits.append(request.url.path)
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/prompt":
            graph = json.loads(request.content)["prompt"]
            assert graph["6"]["inputs"]["images.image_2"] == ["13", 0]
            return httpx.Response(200, json={"prompt_id": prompt_id})
        if request.url.path == "/view":
            return httpx.Response(200, content=payload)
        assert request.url.path == f"/history/{prompt_id}"
        return httpx.Response(200, json={prompt_id: {
            "status": {"completed": True},
            "outputs": {"10": {"images": [{"filename": "candidate.png", "type": "output"}]}},
        }})

    mock_client(monkeypatch, handler)
    params = {"scene_reference": "miya/room.png", "allow_transparency": allow}
    call = {"workflow": "miya_reference", "prompt": "看书", "parameters_json": params}
    preview = asyncio.run(workshop.handle({"action": "assist_prompt", **call}))
    assert preview["reference_assets"]["scene_reference"] == "miya/room.png" and not visits
    queued = asyncio.run(workshop.handle({"action": "generate", **call}))
    assert queued["status"] == "queued"
    task = json.loads((workshop.data_dir / prompt_id / "task.json").read_text(encoding="utf-8"))
    assert task["reference_assets"] == preview["reference_assets"]
    assert task["reference_uploaded"] is False and task["allow_transparency"] is allow
    result = asyncio.run(workshop.handle({"action": "get_task", "prompt_id": prompt_id, "wait_seconds": 0}))
    if expected:
        assert result["status"] == "needs_review" and "local_paths" not in result
        assert result["quality_issues"][0]["reason"] == expected
        assert Path(result["review_paths"][0]).read_bytes() == payload
    else:
        assert result["status"] == "success" and result["creative"]["reference_assets"] == task["reference_assets"]
    assert visits == ["/prompt", f"/history/{prompt_id}", "/view"]


@pytest.mark.parametrize(
    "parameters",
    [
        {"width": ["bad", 0]},
        {"width": True},
        {"first_frame": "../outside.png"},
        {"first_frame": "C:/outside.png"},
        {"first_frame": "http://remote/image.png"},
        {"first_frame": "miya/frame.png", "unknown": 1},
    ],
)
def test_reject_invalid_parameters(workshop, parameters):
    with pytest.raises(ValueError):
        workshop.build_prompt("video", "镜头缓慢推进", parameters)


def test_video_requires_first_frame(workshop):
    with pytest.raises(ValueError, match="first_frame"):
        workshop.build_prompt("video", "镜头缓慢推进", {})


def test_generate_submits_once_and_records_id(workshop, monkeypatch):
    prompt_id = str(uuid4())
    requests = []

    def handler(request):
        requests.append(request)
        data = json.loads(request.content)
        assert data["prompt"]["6"]["inputs"]["text"] == "a white cat"
        assert data["prompt"]["3"]["inputs"]["seed"] == 42
        assert data["prompt"]["8"]["inputs"]["vae"] == ["4", 2]
        return httpx.Response(200, json={"prompt_id": prompt_id})

    mock_client(monkeypatch, handler)
    result = asyncio.run(
        workshop.handle({"action": "generate", "prompt": "a white cat", "parameters_json": '{"seed":42}'})
    )
    assert result["status"] == "queued"
    assert len(requests) == 1
    assert (workshop.data_dir / prompt_id / "task.json").is_file()


def test_assistant_reuses_comfy_endpoint(workshop, monkeypatch):
    def handler(request):
        assert request.url.path == "/h3_console/cloud-chat"
        data = json.loads(request.content)
        assert data["workflow_family"] == "MiniMax H3 视频生成"
        assert data["user_message"] == "小猫眨眼"
        assert "api_key" not in data
        return httpx.Response(200, json={"action": "update_prompt", "prompt": "小猫轻轻眨眼", "negative_prompt": ""})

    mock_client(monkeypatch, handler)
    result = asyncio.run(workshop.handle({"action": "assist_prompt", "workflow": "video", "prompt": "小猫眨眼"}))
    assert result["prompt"] == "小猫轻轻眨眼"


@pytest.mark.parametrize("state", ["running", "queued", "unknown", "error", "interrupted", "no_files"])
def test_task_states(workshop, monkeypatch, state):
    prompt_id = str(uuid4())
    task_record(workshop, prompt_id)

    def handler(request):
        if request.url.path == "/queue":
            return httpx.Response(
                200,
                json={
                    "queue_running": [[0, prompt_id]] if state == "running" else [],
                    "queue_pending": [[0, prompt_id]] if state == "queued" else [],
                },
            )
        if state == "error":
            entry = {
                "status": {
                    "completed": False,
                    "status_str": "error",
                    "messages": [["execution_error", {"exception_message": "CUDA OOM", "node_type": "KSampler"}]],
                }
            }
        elif state == "interrupted":
            entry = {"status": {"messages": [["execution_interrupted", {}]]}}
        elif state == "no_files":
            entry = {"status": {"completed": True}, "outputs": {}}
        else:
            return httpx.Response(200, json={})
        return httpx.Response(200, json={prompt_id: entry})

    mock_client(monkeypatch, handler)
    result = asyncio.run(workshop.handle({"action": "get_task", "prompt_id": prompt_id, "wait_seconds": 0}))
    assert result["status"] == ("error" if state in ("interrupted", "no_files") else state)
    if state == "error":
        assert result["error"] == "CUDA OOM"


def test_native_video_and_vhs_outputs_are_saved_once(workshop, monkeypatch):
    prompt_id = str(uuid4())
    task_record(workshop, prompt_id)
    downloads = []
    descriptor = {"filename": "cat.mp4", "subfolder": "Miya", "type": "output"}

    def handler(request):
        if request.url.path == "/view":
            downloads.append(request)
            return httpx.Response(200, content=b"video-bytes")
        return httpx.Response(
            200,
            json={
                prompt_id: {
                    "status": {"completed": True},
                    "outputs": {
                        "5": {"images": [descriptor]},
                        "6": {"gifs": [descriptor]},
                        "7": {"images": [{"filename": "preview.png", "type": "temp"}]},
                    },
                }
            },
        )

    mock_client(monkeypatch, handler)
    result = asyncio.run(workshop.handle({"action": "get_task", "prompt_id": prompt_id}))
    assert result["status"] == "success"
    assert len(result["local_paths"]) == 1
    assert Path(result["local_paths"][0]).read_bytes() == b"video-bytes"
    asyncio.run(workshop.handle({"action": "get_task", "prompt_id": prompt_id}))
    assert len(downloads) == 1


def test_upload_uses_input_folder_and_unique_filename(workshop, monkeypatch, tmp_path):
    source = tmp_path / "cat.png"
    source.write_bytes(b"image-bytes")

    def handler(request):
        assert request.url.path == "/upload/image"
        assert b"image-bytes" in request.content
        assert b'filename="cat.png"' not in request.content
        return httpx.Response(200, json={"name": "unique.png", "subfolder": "miya", "type": "input"})

    mock_client(monkeypatch, handler)
    result = asyncio.run(workshop.handle({"action": "upload_media", "file_path": str(source)}))
    assert result["input_name"] == "miya/unique.png"


def test_service_dispatch_and_manifest_schema(workshop, monkeypatch):
    monkeypatch.setattr("mcpserver.art_service.service.ComfyUIWorkshop", lambda: workshop)
    result = json.loads(
        asyncio.run(ArtService().handle_handoff({"tool_name": "comfyui", "action": "describe_workflow"}))
    )
    assert result["parameters"]["checkpoint"] == "Illustrious-XL-v2.0.safetensors"

    from webnet.ToolNet.tools.mcp.mcp_adapter import _build_tool_schema

    manifest = json.loads(
        (Path(__file__).resolve().parents[1] / "mcpserver/art_service/agent-manifest.json").read_text(encoding="utf-8")
    )
    definition = next(tool for tool in manifest["capabilities"]["tools"] if tool["name"] == "comfyui")
    schema = _build_tool_schema("art_service", definition)
    assert schema["parameters"]["required"] == ["action"]


def test_remote_endpoint_is_rejected(workshop):
    config = workshop.config_dir / "providers.json"
    config.write_text(
        json.dumps({"providers": {"comfyui": {"enabled": True, "base_url": "http://example.com"}}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="本机"):
        ComfyUIWorkshop(config_dir=workshop.config_dir)


def saved_workflow():
    return {
        "nodes": [
            {
                "id": 10,
                "type": "CLIPTextEncode",
                "title": "正向提示词",
                "mode": 0,
                "inputs": [{"name": "text", "widget": {"name": "text"}, "link": None}],
                "widgets_values": ["旧提示词"],
            },
            {
                "id": 3,
                "type": "KSampler",
                "mode": 0,
                "inputs": [{"name": "seed", "widget": {"name": "seed"}, "link": None}],
                "widgets_values": [123, "randomize"],
            },
        ],
        "links": [],
    }


def saved_schemas():
    return {
        "CLIPTextEncode": {"input": {"required": {"text": ["STRING", {"default": ""}]}}},
        "KSampler": {"input": {"required": {"seed": ["INT", {"default": 1, "min": 0}]}}},
    }


def test_saved_workflow_search_ranks_relevant_candidates():
    items = [
        {"path": "art/cat.json", "label": "猫咪文生图", "category": "图片生成 / 编辑"},
        {"path": "video/replace.json", "label": "人物替换", "category": "H3 视频"},
        {"path": "misc/audio.json", "label": "语音", "category": "数字人 / 音频"},
    ]
    assert search_workflows(items, "人物替换视频", limit=20)[0]["workflow_path"] == "video/replace.json"
    assert search_workflows(items, "", limit=20) == []


def test_saved_workflow_builds_api_prompt_and_only_overrides_widgets():
    graph = build_api_prompt(saved_workflow(), saved_schemas(), "一只白猫", {"3.seed": 42})
    assert graph["10"]["inputs"]["text"] == "一只白猫"
    assert graph["3"]["inputs"]["seed"] == 42
    with pytest.raises(ValueError, match="不支持参数"):
        build_api_prompt(saved_workflow(), saved_schemas(), "一只白猫", {"3.model": "x"})


def test_saved_workflow_keeps_prompt_source_link_and_updates_string_node():
    workflow = saved_workflow()
    workflow["nodes"][0]["inputs"][0]["link"] = 1
    workflow["nodes"].append(
        {
            "id": 8,
            "type": "PrimitiveStringMultiline",
            "mode": 0,
            "inputs": [{"name": "value", "widget": {"name": "value"}, "link": None}],
            "widgets_values": ["旧提示词"],
        }
    )
    workflow["links"] = [[1, 8, 0, 10, 0, "STRING"]]
    schemas = saved_schemas() | {
        "PrimitiveStringMultiline": {"input": {"required": {"value": ["STRING", {"default": ""}]}}}
    }
    graph = build_api_prompt(workflow, schemas, "一只白猫")
    assert graph["10"]["inputs"]["text"] == ["8", 0]
    assert graph["8"]["inputs"]["value"] == "一只白猫"


@pytest.mark.parametrize(
    ("node_update", "schemas", "message"),
    [
        ({"type": "MissingCustomNode"}, saved_schemas(), "未安装的节点"),
        ({"mode": 4}, saved_schemas(), "停用或旁路节点"),
    ],
)
def test_saved_workflow_rejects_missing_or_disabled_nodes(node_update, schemas, message):
    workflow = saved_workflow()
    workflow["nodes"][0].update(node_update)
    with pytest.raises(ValueError, match=message):
        build_api_prompt(workflow, schemas, "一只白猫")


def test_search_describe_and_generate_saved_workflow(workshop, monkeypatch):
    prompt_id = str(uuid4())
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/catalog"):
            return httpx.Response(
                200,
                json={"items": [{"path": "art/cat.json", "label": "猫咪文生图", "category": "图片生成 / 编辑"}]},
            )
        if request.url.path.endswith("/load"):
            assert request.url.params["path"] == "art/cat.json"
            return httpx.Response(200, json={"workflow": saved_workflow()})
        if request.url.path.startswith("/object_info/"):
            node_class = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json={node_class: saved_schemas()[node_class]})
        if request.url.path == "/prompt":
            payload = json.loads(request.content)
            assert payload["prompt"]["10"]["inputs"]["text"] == "一只小猫"
            assert payload["prompt"]["3"]["inputs"]["seed"] == 99
            return httpx.Response(200, json={"prompt_id": prompt_id})
        raise AssertionError(request.url)

    mock_client(monkeypatch, handler)
    matches = asyncio.run(workshop.handle({"action": "search_workflows", "query": "猫咪图片"}))
    assert matches["workflows"][0]["workflow_path"] == "art/cat.json"
    description = asyncio.run(workshop.handle({"action": "describe_workflow", "workflow_path": "art/cat.json"}))
    assert description["executable"] is True
    assert {row["key"] for row in description["parameters"]} == {"10.text", "3.seed"}
    result = asyncio.run(
        workshop.handle(
            {
                "action": "generate_workflow",
                "workflow_path": "art/cat.json",
                "prompt": "一只小猫",
                "parameters_json": '{"3.seed":99}',
            }
        )
    )
    assert result["status"] == "queued"
    assert result["workflow_path"] == "art/cat.json"
    task = json.loads((workshop.data_dir / prompt_id / "task.json").read_text(encoding="utf-8"))
    assert task["workflow_path"] == "art/cat.json"
    assert len(requests) == 10


def test_legacy_moonlight_widgets_keep_original_mask_and_sampler_settings():
    workflow = {"nodes": [
        {"id": 2, "type": "LoadImageMask", "widgets_values": ["moonlight.png", "red", "image"]},
        {"id": 8, "type": "CLIPTextEncode", "widgets_values": ["soft closed-mouth smile"]},
        {"id": 9, "type": "CLIPTextEncode", "widgets_values": ["teeth, open mouth"]},
        {"id": 11, "type": "KSampler", "inputs": [{"name": "positive", "link": 1}, {"name": "negative", "link": 2}],
         "widgets_values": [43780621, "fixed", 24, 5.2, "dpmpp_2m", "karras", 0.42]},
    ], "links": [[1, 8, 0, 11, 0, "CONDITIONING"], [2, 9, 0, 11, 1, "CONDITIONING"]]}
    schemas = {node_type: {"input": {"required": {field: [kind] for field, kind in fields.items()}}}
               for node_type, fields in {
                   "LoadImageMask": {"image": "STRING", "channel": "STRING"},
                   "CLIPTextEncode": {"text": "STRING"},
                   "KSampler": {"seed": "INT", "steps": "INT", "cfg": "FLOAT", "sampler_name": "STRING",
                                "scheduler": "STRING", "denoise": "FLOAT", "positive": "CONDITIONING", "negative": "CONDITIONING"},
               }.items()}
    _normalize_legacy_widgets(workflow)
    original = build_api_prompt(workflow, schemas)
    assert original["2"]["inputs"] == {"image": "moonlight.png", "channel": "red"}
    assert original["11"]["inputs"] == {"seed": 43780621, "steps": 24, "cfg": 5.2, "sampler_name": "dpmpp_2m",
                                        "scheduler": "karras", "denoise": 0.42, "positive": ["8", 0], "negative": ["9", 0]}
    adjusted = build_api_prompt(workflow, schemas, "a small smile", {"11.seed": 42})
    assert adjusted["8"]["inputs"]["text"] == "a small smile"
    assert adjusted["9"]["inputs"]["text"] == "teeth, open mouth"
    assert adjusted["11"]["inputs"]["seed"] == 42

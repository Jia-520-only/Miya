import base64
import io
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from core.web_api.art import ArtRoutes
from webnet.artnet import ArtProviderManager, ArtStorage
from webnet.artnet.providers.proxy_image import ProxyImageProvider


ENDPOINT = "/api/art/generate-with-references"


def png(color, *, private=False):
    buffer = io.BytesIO()
    meta = PngImagePlugin.PngInfo()
    if private:
        meta.add_text("private-source", "should never be forwarded")
    Image.new("RGB", (10, 10), color).save(buffer, "PNG", pnginfo=meta)
    return buffer.getvalue()


def pic(role, color):
    return {"role": role, "image_data": base64.b64encode(png(color, private=True)).decode()}


@pytest.fixture
def routes(tmp_path):
    routes = ArtRoutes()
    routes._manager = ArtProviderManager()
    routes._storage = ArtStorage(tmp_path / "artwork")
    app = FastAPI()
    app.include_router(routes.get_router())
    return app, routes


def mock_http(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))


def test_reference_edits_are_explicit_ordered_and_fail_without_text_fallback(routes, monkeypatch):
    app, routes = routes
    routes.manager._providers = {"proxy_image": ProxyImageProvider(dict(
        base_url="https://relay.invalid/v1", api_key="test", model="gpt-image-2.6-flare",
    ))}
    requests = []
    response_status = 200

    def handler(request):
        requests.append(request.url.path)
        assert request.url.host == "relay.invalid"
        assert request.headers["authorization"] == "Bearer test"
        if request.url.path == "/v1/images/edits":
            body = request.read()
            assert body.count(b'name="image[]"') == 2
            assert body.index(png("red")) < body.index(png("blue"))
            assert b"private-source" not in body
            assert "图1：人物主图".encode() in body and "图2：只参考画法".encode() in body
        else:
            assert request.url.path == "/v1/images/generations"
            assert json.loads(request.content)["prompt"] == "no files"
        return httpx.Response(response_status, json={"data": [{"b64_json": base64.b64encode(png("green")).decode()}]})

    mock_http(monkeypatch, handler)
    body = {"prompt": "draw Miya", "provider": "proxy_image",
            "references": [pic("style_reference", "blue"), pic("reference_image", "red")]}
    approved = {**body, "confirm_reference_upload": True}
    with TestClient(app, client=("127.0.0.1", 50000)) as local, TestClient(app) as remote:
        assert remote.post(ENDPOINT, json=approved).status_code == 403
        assert local.post(ENDPOINT, json=approved, headers={"Origin": "https://example.invalid"}).status_code == 403
        assert local.post(ENDPOINT, json=body).status_code == 403
        assert local.post(ENDPOINT, json={**approved, "confirm_reference_upload": "true"}).status_code == 422
        assert local.post(ENDPOINT, json={**approved, "provider": ""}).status_code == 422
        assert local.post(ENDPOINT, json={**approved, "references": [body["references"][0]] * 2}).status_code == 422
        assert local.post(ENDPOINT, json={**approved, "references": [{"role": "style_reference", "image_data": "not an image"}]}).status_code == 422
        assert requests == []
        response = local.post(ENDPOINT, json=approved, headers={"Origin": "miya-app://dist"}).json()
        assert response["success"] and response["model"] == "gpt-image-2.6-flare"
        assert len(response["images"]) == 1
        response_status = 404
        response = local.post(ENDPOINT, json=approved).json()
        assert not response["success"] and "未转为文生图" in response["error"]
        assert requests == ["/v1/images/edits"] * 2
        response_status = 200
        assert local.post("/api/art/generate", json={"prompt": "no files", "provider": "proxy_image"}).json()["success"]
        assert requests[-1] == "/v1/images/generations"


def test_artboard_local_reference_runs_actual_workshop_graph(routes, monkeypatch, tmp_path):
    app, _ = routes
    monkeypatch.setattr("core.web_api.miya_art_references.get_data_dir", lambda: tmp_path)
    # Use project workflow definitions but an isolated loopback ComfyUI transport.
    config_dir = Path(__file__).resolve().parents[2] / "config" / "artnet"
    monkeypatch.setattr("mcpserver.art_service.comfyui.get_config_dir", lambda: tmp_path)
    comfy_config = tmp_path / "artnet"
    comfy_config.mkdir()
    (comfy_config / "providers.json").write_text(json.dumps({"providers": {"comfyui": {"enabled": True}}}))
    (comfy_config / "comfyui_workflows").mkdir()
    workflow = "comfyui_workflows/miya_reference.json"
    (comfy_config / workflow).write_bytes((config_dir / workflow).read_bytes())
    prompt_id = str(uuid4())
    visits = []

    def handler(request):
        visits.append(request.url.path)
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/upload/image":
            body = request.read()
            assert b"private-source" not in body
            assert png("blue") in body
            return httpx.Response(200, json={"subfolder": "miya", "name": "style.png"})
        if request.url.path == "/prompt":
            graph = json.loads(request.content)["prompt"]
            assert graph["5"]["inputs"]["image"] == "miya_moonlight_v1_reference.png"
            assert graph["6"]["inputs"]["images.image_2"] == ["15", 0]
            assert graph["15"]["inputs"]["image"] == "miya/style.png"
            assert "图2：只参考画法" in graph["6"]["inputs"]["prompt"]
            assert graph["8"]["inputs"]["seed"] == 42
            assert "14" not in graph
            return httpx.Response(200, json={"prompt_id": prompt_id})
        if request.url.path == f"/history/{prompt_id}":
            return httpx.Response(200, json={prompt_id: {"status": {"completed": True}, "outputs": {
                "10": {"images": [{"filename": "candidate.png", "type": "output"}]},
            }}})
        assert request.url.path == "/view"
        return httpx.Response(200, content=png("green"))

    mock_http(monkeypatch, handler)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.post(ENDPOINT, json={"prompt": "午后厨房", "provider": "comfyui", "width": 768,
                                               "height": 896, "seed": 42, "references": [pic("style_reference", "blue")]})
        assert response.json()["success"], response.text
        assert ["/upload/image", "/prompt", f"/history/{prompt_id}", "/view"] == visits
        assert len(response.json()["images"]) == 1

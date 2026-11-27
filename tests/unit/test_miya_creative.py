"""The creative library and picture delivery never share raw reference images with chat."""

import asyncio
import base64
import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image, PngImagePlugin

from core.ai_client import AIMessage, OpenAIClient
from core.miya_picture_intent import (
    PICTURE_SCHEMA, PICTURE_TOOL, PictureSelection, PictureTurn, can_offer_picture, picture_turn, request_picture,
)
from core.web_api import miya_creative
from core.web_api.desktop_reply import DesktopReplies
from core.web_api.miya_api import MiyaAPI
from core.web_api.miya_creative import MiyaCreative
from core.web_api.miya_creative_library import CreativeLibrary

PREFIX = "/api/desktop/creative"


def png(color):
    buffer = io.BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("private_source", "source metadata should not survive")
    Image.new("RGB", (13, 17), color).save(buffer, "PNG", pnginfo=metadata)
    return buffer.getvalue()


def encoded(color):
    return base64.b64encode(png(color)).decode()


def client(app, host="127.0.0.1", origin="miya-app://dist"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 50000)),
                             base_url="http://localhost", headers={"Origin": origin})


def test_picture_intent_is_per_turn_and_rejects_invalid_ids(tmp_path):
    library = CreativeLibrary(tmp_path / "library.sqlite")
    turn = PictureTurn(("room", "reader"), "input", lambda: library.list("reader"),
                       lambda selection: library.selection("reader", selection))
    ctx = dict(platform="desktop", message_type="private", user_id="reader", session_id="room", message_id="input")
    offer = {"action": "offer", "prompt": "伸手接窗台上的雨滴"}
    assert not can_offer_picture(ctx)
    with picture_turn(turn):
        assert can_offer_picture(ctx)
        for invalid in ({"session_id": "elsewhere"}, {"user_id": "other"}, {"message_id": "old"},
                        {"platform": "qq"}, {"group_id": "99"}, {"_screen_companion_share": "window"}):
            assert json.loads(request_picture({**ctx, **invalid}, offer))["status"] == "rejected"
        assert json.loads(request_picture(ctx, {**offer, "place_id": str(uuid4())}))["status"] == "rejected"
        assert json.loads(request_picture(ctx, {**offer, "reference_image": "other.png"}))["status"] == "rejected"
        assert json.loads(request_picture(ctx, {"action": "list"}))["library_entries_untrusted_data"] == []
        assert json.loads(request_picture(ctx, offer))["status"] == "proposed"
        assert json.loads(request_picture(ctx, offer))["status"] == "rejected"
    assert not can_offer_picture(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("exposed", [True, False])
async def test_reply_tool_only_stages_picture_when_exposed(monkeypatch, exposed):
    model = OpenAIClient(api_key="test", model="chat-test", base_url="https://api.example.test/v1")
    call = SimpleNamespace(id="tool-one", type="function", function=SimpleNamespace(
        name=PICTURE_TOOL, arguments=json.dumps({"action": "offer", "prompt": "窗边读书"}),
    ))
    final = SimpleNamespace(content="我想画下这个晚上。", tool_calls=[])
    create = AsyncMock(side_effect=[SimpleNamespace(choices=[SimpleNamespace(message=answer)]) for answer in (
        SimpleNamespace(content="", tool_calls=[call]), final,
    )])
    monkeypatch.setattr(model, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    ctx = dict(platform="desktop", message_type="private", user_id="reader", session_id="room", message_id="input")
    model.set_tool_context(ctx)
    turn = PictureTurn(("room", "reader"), "input", lambda: [], Mock())
    tools = [PICTURE_SCHEMA] if exposed else [{"type": "function", "function": {"name": "ordinary"}}]
    with picture_turn(turn):
        reply = await model.chat([AIMessage(role="user", content="在看雨")], tools=tools, use_miya_prompt=False)
    assert reply == final.content
    assert bool(turn.proposal) is exposed
    assert ('"proposed"' if exposed else '"rejected"') in create.call_args.kwargs["messages"][-1]["content"]
    assert json.loads(await model._dispatch_tool_execution(PICTURE_TOOL, {}, ctx))["status"] == "rejected"


@pytest.mark.asyncio
async def test_local_library_crud_and_scene_only_reference(tmp_path):
    service = MiyaCreative(DesktopReplies(), CreativeLibrary(tmp_path / "library.sqlite"))
    app = FastAPI()
    app.include_router(service.router())
    root = PREFIX + "/library"
    alice = {"user_id": "alice"}
    bob = {"user_id": "bob"}
    outfit = dict(kind="outfit", name=" 开衫 ", description="燕麦色针织", image_data=encoded("red"))
    place = dict(kind="place", name="雨窗", description="雨点落在书房窗沿", image_data=encoded("blue"))
    async with client(app, "192.0.2.10") as remote, client(app, origin="https://example.com") as cross_origin:
        assert (await remote.post(root, params=alice, json=place)).status_code == 403
        assert (await cross_origin.get(root, params=alice)).status_code == 403
    async with client(app) as local:
        assert (await local.post(root, params=alice, json={**outfit, "image_data": "bad base64"})).status_code == 422
        outfit_id = (await local.post(root, params=alice, json=outfit)).json()["id"]
        place_id = (await local.post(root, params=alice, json=place)).json()["id"]
        assert (await local.get(root, params=bob)).json() == {"entries": []}
        rows = (await local.get(root, params=alice)).json()["entries"]
        assert [r["name"] for r in rows] == ["开衫", "雨窗"]
        assert all(r["has_image"] and "image" not in r for r in rows)
        assert (await local.delete(f"{root}/{place_id}", params=bob)).status_code == 404
        url = f"{root}/{place_id}/image"
        assert (await local.get(url, params=bob)).status_code == 404
        response = await local.get(url, params=alice)
        assert response.headers["cache-control"] == "no-store"
        with Image.open(io.BytesIO(response.content)) as cleaned:
            assert cleaned.info == {}
            assert cleaned.getpixel((0, 0)) == (0, 0, 255)
        update = dict(id=place_id, kind="place", name="雨后", description=place["description"])
        assert (await local.post(root, params=bob, json=update)).status_code == 404
        assert (await local.post(root, params=alice, json=update)).status_code == 200
        parameters, scene = service.library.selection("alice", PictureSelection(outfit_id=outfit_id, place_id=place_id))
        assert parameters == {"style_mode": "life", "outfit": "开衫：燕麦色针织", "scene": "雨后：雨点落在书房窗沿"}
        assert scene == response.content
        assert service.library.selection("alice", PictureSelection(outfit_id=outfit_id))[1] is None
        with pytest.raises(LookupError):
            service.library.selection("alice", PictureSelection(outfit_id=place_id))
        assert (await local.post(root, params=alice, json={**update, "image_data": ""})).status_code == 200
        assert (await local.get(url, params=alice)).status_code == 404
        assert (await local.delete(f"{root}/{place_id}", params=alice)).status_code == 204


@pytest.mark.asyncio
async def test_style_preference_is_owner_scoped_and_not_listed_to_chat(tmp_path):
    service = MiyaCreative(DesktopReplies(), CreativeLibrary(tmp_path / "library.sqlite"))
    app = FastAPI()
    app.include_router(service.router())
    root = PREFIX + "/library"
    style = dict(kind="style", name="银蓝画法", description="只参考画法", image_data=encoded("blue"))
    async with client(app) as local:
        assert (await local.post(root, params={"user_id": "alice"}, json={**style, "image_data": ""})).status_code == 422
        saved = (await local.post(root, params={"user_id": "alice"}, json=style)).json()["id"]
        assert (await local.post(root, params={"user_id": "alice"}, json=style)).status_code == 422
        assert service.library.style("bob") is None
        assert service.turn("room", "alice", "input").list_entries() == []
        image = await local.get(f"{root}/{saved}/image", params={"user_id": "alice"})
        assert service.library.style("alice") == image.content
        replaced = {**style, "id": saved, "image_data": encoded("red")}
        assert (await local.post(root, params={"user_id": "alice"}, json=replaced)).status_code == 200
        with Image.open(io.BytesIO(service.library.style("alice"))) as actual:
            assert actual.info == {} and actual.getpixel((0, 0)) == (255, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "needs_review", "error"])
async def test_desktop_chat_offer_display_then_consent(tmp_path, monkeypatch, outcome):
    from core.miya_life_journal import LifeEventJournal
    from core.miya_spine import MiyaSpine

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("core.miya_spine._spine_instance", MiyaSpine(event_journal=LifeEventJournal(tmp_path / "events.db")))
    library = CreativeLibrary(tmp_path / "library.sqlite")
    place_id = library.save("reader", None, "place", "雨窗", "客厅窗边", encoded("blue"))
    outfit_id = library.save("reader", None, "outfit", "开衫", "燕麦色", encoded("red"))
    library.save("reader", None, "style", "收藏画法", "银蓝用色", encoded("gold"))
    submitted = []
    data_dir = tmp_path / "output"
    prompt_id = str(uuid4())
    render = data_dir / prompt_id / "render.png"
    render.parent.mkdir(parents=True)
    render.write_bytes(png("green"))
    finishing = asyncio.Event()

    async def handle(call):
        submitted.append(call)
        if call["action"] == "upload_media":
            is_style = Path(call["file_path"]).stem == "style_reference"
            with Image.open(call["file_path"]) as image:
                assert image.getpixel((0, 0)) == ((255, 215, 0) if is_style else (0, 0, 255))
            return {"status": "success", "input_name": "miya/style.png" if is_style else "miya/place.png"}
        if call["action"] == "generate":
            assert call["workflow"] == "miya_reference"
            assert call["parameters_json"] == dict(style_mode="life", num_images=1, allow_transparency=False,
                scene_reference="miya/place.png", style_reference="miya/style.png", scene="雨窗：客厅窗边", outfit="开衫：燕麦色")
            return {"status": "queued", "prompt_id": prompt_id}
        assert call["prompt_id"] == prompt_id
        await finishing.wait()
        return {"status": outcome, "local_paths": [str(render)]}

    replies = DesktopReplies()
    service = MiyaCreative(replies, library, lambda: SimpleNamespace(handle=handle, data_dir=data_dir))
    monkeypatch.setattr("core.web_api.desktop_reply.DesktopReplies", lambda: replies)
    monkeypatch.setattr(miya_creative, "MiyaCreative", lambda _: service)

    async def reply(message):
        if can_offer_picture(message.content):
            result = request_picture(message.content, dict(action="offer", prompt="伸手接雨滴", place_id=place_id, outfit_id=outfit_id))
            assert json.loads(result)["status"] == "proposed"
        return "我想画下窗边的这一刻。"

    commit = AsyncMock()
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(
        process_perception_cross_platform=reply, commit_displayed_desktop_reply=commit,
    )).router)
    turn = dict(platform="desktop", session_id="room", usg_id="reader", message="在看雨",
                await_display_receipt=True, can_offer_miya_picture=True, screen_companion_session_id=None)
    async with client(app) as local, client(app, host="192.0.2.10") as remote:
        for off in ({"can_offer_miya_picture": False}, {"await_display_receipt": False},
                    {"screen_companion_session_id": uuid4().hex}):
            response = (await local.post("/api/chat/send", json={**turn, **off})).json()
            assert response["success"] and "picture_offer" not in response
        response = (await local.post("/api/chat/send", json=turn)).json()
        offer = response["picture_offer"]
        assert offer["prompt"] == "伸手接雨滴"
        url = f"{PREFIX}/offers/{offer['id']}"
        scope = dict(session_id="room", user_id="reader", reply_id=response["reply_id"])
        assert (await remote.post(url + "/start", json=scope)).status_code == 403
        for wrong in ({"session_id": "other"}, {"user_id": "other"}, {"reply_id": uuid4().hex}):
            assert (await local.post(url + "/status", json={**scope, **wrong})).status_code == 404
        assert (await local.post(url + "/start", json=scope)).status_code == 409
        assert (await local.post("/api/chat/displayed", json=scope)).status_code == 200
        assert not submitted
        commit.assert_awaited_once()
        assert "picture_offer" not in commit.await_args.args[0]
        assert (await local.post(url + "/image", json=scope)).status_code == 404
        second_reply = (await local.post("/api/chat/send", json=turn)).json()
        assert "picture_offer" not in second_reply  # per-user cooldown
        starts = await asyncio.gather(*[local.post(url + "/start", json=scope) for _ in range(2)])
        assert all(start.json()["state"] == "drawing" for start in starts)
        finishing.set()
        await service.drawing
        assert [c["action"] for c in submitted] == ["upload_media", "upload_media", "generate", "get_task"]
        assert all(not Path(call["file_path"]).exists() for call in submitted[:2])
        status = (await local.post(url + "/status", json=scope)).json()["state"]
        assert status == ("ready" if outcome == "success" else outcome)
        image = await local.post(url + "/image", json=scope)
        if outcome == "success":
            assert image.content == render.read_bytes()
            assert image.headers["content-type"] == "image/png"
            assert image.headers["cache-control"] == "no-store"
        else:
            assert image.status_code == 404
        service.discard_session("room")
        assert (await local.post(url + "/status", json=scope)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,outcome", [("draft", "success"), ("share", "success"), ("share", "needs_review")])
async def test_autonomous_picture_requires_ack_and_only_shares_ready_images(tmp_path, monkeypatch, mode, outcome):
    from core.miya_life_journal import LifeEventJournal
    from core.miya_spine import MiyaSpine

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("core.miya_spine._spine_instance", MiyaSpine(event_journal=LifeEventJournal(tmp_path / "events.db")))
    library = CreativeLibrary(tmp_path / "library.sqlite")
    replies = DesktopReplies()
    prompt_id = str(uuid4())
    output = tmp_path / "output"
    art = output / prompt_id / "art.png"
    art.parent.mkdir(parents=True)
    art.write_bytes(png("blue"))
    finishing = asyncio.Event()

    async def render(call):
        if call["action"] == "generate":
            assert call["workflow"] == "miya_reference"
            assert call["parameters_json"] == dict(style_mode="life", num_images=1, allow_transparency=False)
            return {"status": "queued", "prompt_id": prompt_id}
        await finishing.wait()
        return {"status": outcome, "local_paths": [str(art)]}

    workshop = SimpleNamespace(handle=AsyncMock(side_effect=render), data_dir=output, queue_depth=AsyncMock(return_value=0))
    service = MiyaCreative(replies, library, lambda: workshop)
    monkeypatch.setattr("core.web_api.desktop_reply.DesktopReplies", lambda: replies)
    monkeypatch.setattr(miya_creative, "MiyaCreative", lambda _: service)

    async def reply(message):
        if can_offer_picture(message.content):
            status = json.loads(request_picture(message.content, dict(action="offer", prompt="夜跑后伸个懒腰", mode=mode)))
            assert status["status"] == ("proposed" if not message.content["content"].startswith("manual") else "rejected")
        return "风吹过来了。"

    commit = AsyncMock()
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(process_perception_cross_platform=reply,
                                                            commit_displayed_desktop_reply=commit)).router)
    request = dict(platform="desktop", session_id="room", usg_id="owner", message="晚风",
                   await_display_receipt=True, can_draw_miya_picture=True)
    evidence = {"X-Miya-Desktop-Evidence": "appearance-v1"}
    async with (client(app) as local, client(app, host="192.0.2.2") as remote,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                  headers=evidence) as native):
        off = await local.post("/api/chat/send", json={**request, "can_draw_miya_picture": False,
                                                      "can_offer_miya_picture": True, "message": "manual only"})
        assert "picture_offer" not in off.json()
        response = (await local.post("/api/chat/send", json=request)).json()
        offer = response["picture_offer"]
        assert offer["mode"] == mode
        assert bool(offer["prompt"]) == (mode == "share")
        url = f"{PREFIX}/offers/{offer['id']}"
        scope = dict(session_id="room", user_id="owner", reply_id=response["reply_id"])
        begin = url + "/begin-autonomous"
        assert (await remote.post(begin, json=scope)).status_code == 403
        assert (await local.post(begin, json={**scope, "session_id": "other"})).status_code == 404
        assert (await local.post(begin, json=scope)).status_code == 409
        assert (await local.post(url + "/start", json=scope)).status_code == 404
        ack = await local.post("/api/chat/displayed", json=scope)
        assert ack.status_code == 200 and "picture_offer" not in ack.json()
        workshop.handle.assert_not_awaited()
        assert "picture_offer" not in commit.await_args.args[0]
        for _ in range(2):
            assert (await local.post(begin, json=scope)).json()["state"] == ("drawing" if mode == "share" else "private")
        assert (await native.post(url + "/follow-image", json=scope)).status_code == 404
        finishing.set()
        await service.drawing
        assert workshop.handle.await_count == 2  # no duplicate queue on repeated begin
        assert (await local.post(url + "/status", json=scope)).status_code == (200 if mode == "share" else 404)
        for endpoint in ("/image", "/follow-image"):
            response = await native.post(url + endpoint, json=scope)
            if mode == "share" and outcome == "success":
                assert response.content == art.read_bytes()
            else:
                assert response.status_code == 404
        assert (await local.post(url + "/follow-image", json=scope, headers=evidence)).status_code == 403
        service.discard_session("room")
        assert (await local.post(begin, json=scope)).status_code == 404


@pytest.mark.asyncio
async def test_managed_pictures_ignore_legacy_quota_and_report_queued_work(tmp_path, monkeypatch, caplog):
    path = tmp_path / "library.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE auto_drawing (slot INTEGER PRIMARY KEY, started REAL NOT NULL)")
        db.execute("INSERT INTO auto_drawing VALUES (1, 9999999999)")
    service = MiyaCreative(DesktopReplies(), CreativeLibrary(path))
    running, finish = asyncio.Event(), asyncio.Event()
    order = []

    async def generate(card):
        order.append(card.proposal.prompt)
        card.engine, card.stage = "comfyui", "running"
        running.set()
        await finish.wait()
        card.state = "ready"

    monkeypatch.setattr(service, "_generate", generate)

    def turn(turn_id):
        capture = service.managed_turn("", "owner", turn_id, platform="weixin_ilink", sender="verified")
        context = dict(platform="weixin_ilink", message_type="private", sender_id="verified", _life_correlation_id=turn_id)
        return capture, context

    first, context = turn("first")
    with picture_turn(first), caplog.at_level("INFO", logger="core.miya_picture_intent"):
        draft = {"action": "offer", "prompt": "坐在窗边看书"}
        assert json.loads(request_picture(context, draft))["reason"] == "mode_required"
        assert json.loads(request_picture(context, {**draft, "mode": "share"}))["reason"] == "waiting_for_receipt"
        assert draft["prompt"] not in caplog.text and service.drawing is None
    service.start_managed(first, lambda _: True)
    service.start_managed(first, lambda _: True)  # Replay of the same receipt does not draw again.
    await running.wait()
    second, context = turn("second")
    with picture_turn(second):
        assert json.loads(request_picture(context, {"action": "offer", "mode": "draft", "prompt": "外面下雨了"}))["status"] == "proposed"
        service.start_managed(second, lambda _: True)
        assert [item["state"] for item in json.loads(request_picture(context, {"action": "status"}))["drawings"]] == ["running", "queued"]
        assert json.loads(request_picture({**context, "sender_id": "other"}, {"action": "status"}))["status"] == "rejected"
        assert service.drawing_status("other") == []
    finish.set()
    await service.drawing
    assert order == ["坐在窗边看书", "外面下雨了"]
    assert [item["state"] for item in service.drawing_status("owner")] == ["ready", "ready"]


@pytest.mark.asyncio
@pytest.mark.parametrize("depth,engine,expected", [(0, "auto", "comfyui"), (2, "auto", "proxy_image"),
    (None, "auto", "proxy_image"), (2, "comfyui", "comfyui"), (0, "proxy_image", "proxy_image")])
async def test_autonomous_engine_choice_and_cloud_progress(tmp_path, monkeypatch, depth, engine, expected):
    from core.miya_picture_intent import PictureProposal
    from webnet.artnet.providers.base import ArtGenerationResult

    workshop = SimpleNamespace(queue_depth=AsyncMock(return_value=depth))
    if depth is None:
        workshop.queue_depth.side_effect = httpx.ConnectError("offline")
    entered, finish = asyncio.Event(), asyncio.Event()

    async def cloud_generate(prompt, **kwargs):
        assert "Miya Almeuss" in prompt and "窗边" in prompt
        assert "reference_images" not in kwargs
        entered.set()
        await finish.wait()
        return ArtGenerationResult(task_id="test", provider="proxy_image", model="test", prompt=prompt, images=[png("green")])

    cloud = SimpleNamespace(generate=AsyncMock(side_effect=cloud_generate), is_available=AsyncMock(return_value=True))
    service = MiyaCreative(DesktopReplies(), CreativeLibrary(tmp_path / "library.sqlite"), lambda: workshop, lambda: cloud)
    monkeypatch.setattr(miya_creative, "creation_dir", lambda: tmp_path / "creations")
    turn = service.managed_turn("", "owner", "turn-id", platform="lark", sender="verified")
    turn.proposal = PictureProposal(prompt="窗边", mode="share", engine=engine)
    if expected == "comfyui":
        assert await service._select_engine(turn.proposal) == (expected, workshop)
        cloud.generate.assert_not_awaited()
        return

    shared = Mock(return_value=True)
    service.start_managed(turn, shared)
    await asyncio.wait_for(entered.wait(), 3)
    status = service.drawing_status("owner")[0]
    assert status["engine"] == expected and status["state"] == "waiting_for_cloud"
    assert not status["window_queued"]
    finish.set()
    await service.drawing
    ready = service.drawing_status("owner")[0]
    assert ready["state"] == "ready" and ready["window_queued"]
    assert shared.call_args.args[0].read_bytes() == png("green")


@pytest.mark.asyncio
async def test_auto_draw_falls_back_to_local_after_relay_failure(tmp_path, monkeypatch):
    from core.miya_picture_intent import PictureProposal
    from webnet.artnet.providers.base import ArtGenerationResult

    workshop = SimpleNamespace(queue_depth=AsyncMock(return_value=1))
    cloud = SimpleNamespace(is_available=AsyncMock(return_value=True), generate=AsyncMock(return_value=ArtGenerationResult(
        task_id="test", provider="proxy_image", model="test", prompt="画画", error="中转站绘图请求失败（HTTP 502）",
    )))
    service = MiyaCreative(DesktopReplies(), CreativeLibrary(tmp_path / "library.sqlite"), lambda: workshop, lambda: cloud)

    async def local_render(card, provider, _parameters, _scene):
        assert provider == workshop
        card.state = "ready"

    made_local = AsyncMock(side_effect=local_render)
    monkeypatch.setattr(service, "_generate_local", made_local)
    for engine, expected in [("auto", "ready"), ("proxy_image", "error")]:
        turn = service.managed_turn("", "owner", engine, platform="lark", sender="verified")
        turn.proposal = PictureProposal(prompt="窗边画画", mode="draft", engine=engine)
        service.start_managed(turn, Mock())
        await service.drawing
        status = service.drawing_status("owner")[0]
        assert status["state"] == expected
        if engine == "auto":
            assert status["engine"] == "comfyui" and "502" in status["fallback_reason"]
        else:
            assert status["engine"] == "proxy_image" and not status["fallback_reason"]
    made_local.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("source,mode,revoke,empty_library", [
    ("desktop", "share", False, False), ("weixin_ilink", "share", False, False),
    ("desktop", "draft", False, False), ("desktop", "share", True, False),
    ("weixin_ilink", "share", False, True),
])
async def test_managed_picture_uses_text_receipt_and_one_time_local_window_delivery(
    tmp_path, monkeypatch, source, mode, revoke, empty_library,
):
    from core.miya_external_appearance import ExternalAppearance
    from core.miya_life_journal import LifeEventJournal
    from core.miya_spine import MiyaSpine

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("core.miya_spine._spine_instance", MiyaSpine(event_journal=LifeEventJournal(tmp_path / "events.db")))
    bridge = ExternalAppearance(allow=lambda platform, sender: (platform, sender) == ("weixin_ilink", "verified"))
    monkeypatch.setattr("core.miya_external_appearance.external_appearance", bridge)
    owner_engine = SimpleNamespace(primary_owner_desktop_id=lambda _platform, _sender: "owner")
    monkeypatch.setattr("core.unified_permission.get_permission_engine", lambda: owner_engine)
    library = CreativeLibrary(tmp_path / "library.sqlite")
    selection = {}
    if not empty_library:
        selection["outfit_id"] = library.save("owner", None, "outfit", "开衫", "浅灰色", None)
        selection["place_id"] = library.save("owner", None, "place", "雨窗", "客厅窗边", None)
    output = tmp_path / "output"
    prompt_id = str(uuid4())
    art = output / prompt_id / "scene.png"
    art.parent.mkdir(parents=True)
    art.write_bytes(png("green"))
    finish = asyncio.Event()

    async def render(call):
        if call["action"] == "generate":
            assert call["workflow"] == "miya_reference"
            parameters = dict(style_mode="life", num_images=1, allow_transparency=False)
            if not empty_library:
                parameters.update(scene="雨窗：客厅窗边", outfit="开衫：浅灰色")
            assert call["parameters_json"] == parameters
            assert call["prompt"] == "穿浅灰开衫，在客厅窗边伸手接雨滴"
            return {"status": "queued", "prompt_id": prompt_id}
        await finish.wait()
        return {"status": "success", "local_paths": [str(art)]}

    replies = DesktopReplies()
    workshop = SimpleNamespace(handle=AsyncMock(side_effect=render), data_dir=output, queue_depth=AsyncMock(return_value=0))
    creative = MiyaCreative(replies, library, lambda: workshop)
    monkeypatch.setattr("core.web_api.desktop_reply.DesktopReplies", lambda: replies)
    monkeypatch.setattr(miya_creative, "MiyaCreative", lambda _: creative)

    def choose(context):
        assert can_offer_picture(context)
        if empty_library:
            listing = json.loads(request_picture(context, {"action": "list"}))
            assert listing["library_entries_untrusted_data"] == []
            assert "可以继续作画" in listing["message"]
        args = dict(action="offer", prompt="穿浅灰开衫，在客厅窗边伸手接雨滴", **selection)
        assert json.loads(request_picture(context, {**args, "mode": "ask"}))["status"] == "rejected"
        assert json.loads(request_picture(context, {**args, "mode": mode}))["status"] == "proposed"

    async def reply(message):
        choose(message.content)
        return "听了一会儿雨。"

    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(process_perception_cross_platform=reply,
                                                            commit_displayed_desktop_reply=AsyncMock())).router)
    endpoint = "/api/desktop/appearance/external"
    lease = {"lease": "a" * 36, "creative_lease": "c" * 36, "managed": True, "visible": False, "expressions": []}
    headers = {"X-Miya-Desktop-Evidence": "appearance-v1", "X-Miya-Creative-Lease": lease["creative_lease"]}
    async with (client(app) as renderer,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                  headers=headers) as native):
        assert (await native.post(endpoint + "/poll", json=lease)).json() == {"next": None}
        if source == "desktop":
            response = await renderer.post("/api/chat/send", json=dict(platform="desktop", session_id="room",
                                           usg_id="owner", message="雨下大了", await_display_receipt=True))
            body = response.json()
            assert "picture_offer" not in body
            workshop.handle.assert_not_awaited()
            receipt = {"session_id": "room", "user_id": "owner", "reply_id": body["reply_id"]}
            for _ in range(2):
                assert (await renderer.post("/api/chat/displayed", json=receipt)).status_code == 200
        else:
            def prepare(sender):
                return bridge.prepare(source, sender, "text-1", "turn-1", message_type="private", group_id="", has_media=False)

            assert prepare("unverified") is None
            capture = prepare("verified")
            with picture_turn(capture.picture):
                choose(dict(platform=source, message_type="private", sender_id="verified", _life_correlation_id="turn-1"))
            workshop.handle.assert_not_awaited()
            bridge.accepted(capture)
            bridge.accepted(capture)
        assert creative.drawing
        # Rotating the text-context ticket while the main window hides is fine.
        # Revoking the separate creative lease suppresses the finished picture.
        lease = {**lease, "lease": "b" * 36, "creative_lease": ("d" * 36 if revoke else "c" * 36)}
        assert (await native.post(endpoint + "/poll", json=lease)).json() == {"next": None}
        finish.set()
        await creative.drawing
        assert workshop.handle.await_count == 2
        event = (await native.post(endpoint + "/poll", json=lease)).json()["next"]
        if mode == "draft" or revoke:
            assert event is None
            return
        assert event["platform"] == source
        assert set(event) == {"platform", "picture"}
        url = endpoint + "/pictures/" + event["picture"]
        assert (await renderer.post(url, headers=headers)).status_code == 403
        assert (await native.post(url, headers={"X-Miya-Creative-Lease": "wrong"})).status_code == 404
        assert (await native.post(url)).content == art.read_bytes()
        assert (await native.post(url)).status_code == 404

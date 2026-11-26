from io import BytesIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from core.conversation_recollections import ConversationRecollections
from core.web_api import conversation_recollections as routes


def make_store(tmp_path: Path) -> ConversationRecollections:
    return ConversationRecollections(tmp_path / "recollections.db")


def test_create_preserves_order_and_snapshots_content(tmp_path: Path):
    store = make_store(tmp_path)
    messages = [
        {"role": "user", "content": "你看这里", "timestamp": "2026-11-20T10:00:00+08:00"},
        {"role": "assistant", "content": "我看到了，像是伏笔。", "sender": "弥娅"},
    ]

    saved = store.create(title="一起看到的一段", session_id="session-1", messages=messages)
    messages[0]["content"] = "后来被修改的内容"

    loaded = store.get(saved["id"])
    assert loaded is not None
    assert [item["content"] for item in loaded["messages"]] == ["你看这里", "我看到了，像是伏笔。"]
    assert [item["position"] for item in loaded["messages"]] == [0, 1]
    assert store.list()[0]["message_count"] == 2


def test_rejects_empty_and_unsupported_messages(tmp_path: Path):
    store = make_store(tmp_path)
    with pytest.raises(ValueError, match="至少选择"):
        store.create(title="空回忆", session_id="session-1", messages=[])
    with pytest.raises(ValueError, match="只能保存"):
        store.create(title="系统消息", session_id="session-1", messages=[{"role": "system", "content": "x"}])
    with pytest.raises(ValueError, match="不能是空"):
        store.create(title="空内容", session_id="session-1", messages=[{"role": "user", "content": "  "}])


def test_delete_removes_recollection_and_messages(tmp_path: Path):
    store = make_store(tmp_path)
    saved = store.create(title="要删掉的回忆", session_id="session-1", messages=[{"role": "user", "content": "再见"}])

    assert store.delete(saved["id"]) is True
    assert store.get(saved["id"]) is None
    assert store.delete(saved["id"]) is False



def test_illustration_is_local_persistent_and_never_edits_the_dialogue(tmp_path: Path, monkeypatch):
    store = make_store(tmp_path)
    monkeypatch.setattr(routes, "_store", store)
    saved = store.create(title="同一天", session_id="session-1", messages=[
        {"role": "user", "content": "最早的一句", "source_message_id": "source-42"},
        {"role": "assistant", "content": "最后的一句"},
    ])
    recollection_id = saved["id"]
    path = f"/api/recollections/{recollection_id}/illustration"
    buffer = BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "must not be persisted")
    Image.new("RGBA", (1700, 850), (60, 70, 110, 128)).save(buffer, format="PNG", pnginfo=metadata)
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app, client=("127.0.0.1", 5000)) as client:
        assert client.get(path).status_code == 404
        assert client.put(path, content=buffer.getvalue(), headers={
            "content-type": "image/png", "origin": "https://outside.example",
        }).status_code == 403
        assert client.put(path, content=b"<svg/>", headers={"content-type": "image/svg+xml"}).status_code == 415
        assert client.put(path, content=b"<svg/>", headers={"content-type": "image/png"}).status_code == 400
        assert client.put(path, content=buffer.getvalue(), headers={"content-type": "image/png"}).status_code == 200
        assert client.get(path, headers={"origin": "https://outside.example"}).status_code == 403
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/webp"
        assert response.headers["cache-control"] == "private, no-store"
        with Image.open(BytesIO(response.content)) as rendered:
            assert rendered.size == (1600, 800)
            assert "Comment" not in rendered.info
            assert rendered.mode == "RGBA"
        assert make_store(tmp_path).get_illustration(recollection_id) == response.content
        detail = client.get(f"/api/recollections/{recollection_id}").json()
        assert detail["has_illustration"] is True
        assert detail["messages"] == saved["messages"]
        assert client.put(path, content=b"invalid", headers={"content-type": "image/png"}).status_code == 400
        assert client.get(path).content == response.content
        assert client.delete(path).json() == {"removed": True}
        assert client.get(path).status_code == 404
        assert client.get(f"/api/recollections/{recollection_id}").json()["messages"] == saved["messages"]
        assert client.put(path, content=buffer.getvalue(), headers={"content-type": "image/png"}).status_code == 200
        assert client.delete(f"/api/recollections/{recollection_id}").status_code == 200
        assert store.get_illustration(recollection_id) is None


def test_illustration_size_limit_and_missing_parent(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(routes, "_store", make_store(tmp_path))
    monkeypatch.setattr(routes, "MAX_ILLUSTRATION_BYTES", 128)
    app = FastAPI()
    app.include_router(routes.router)
    path = "/api/recollections/missing/illustration"
    buffer = BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="PNG")
    with TestClient(app, client=("127.0.0.1", 5000)) as client:
        assert client.put(path, content=buffer.getvalue(), headers={"content-type": "image/png"}).status_code == 404
        assert client.put(path, content=b"x" * 129, headers={"content-type": "image/png"}).status_code == 413
        assert client.put(path, content=iter([b"x" * 100, b"x" * 29]), headers={"content-type": "image/png"}).status_code == 413
        assert client.get(path).status_code == 404

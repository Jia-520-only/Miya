"""Private chat artwork: generation, consent and visible output are separate facts."""

from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.miya_life_journal import LifeEventJournal
from core.miya_spine import MiyaSpine
from core.web_api import appearance_evidence, chat_appearance
from webnet.artnet.providers.base import ArtGenerationResult

PREFIX = "/api/desktop/appearance/chat"
RECEIPT = "/api/desktop/appearance/evidence"
MAIN = {"X-Miya-Desktop-Evidence": "appearance-v1"}
CHAT = {"session_id": "original-chat", "user_id": "owner", "usg_id": "local-desktop"}
PNG = b"\x89PNG\r\n\x1a\nfixture"
QUESTION = "刚才那张给我看了吗？"


@pytest.fixture
def setup(monkeypatch, tmp_path):
    journal = LifeEventJournal(tmp_path / "life.sqlite")
    spine = MiyaSpine(event_journal=journal)
    monkeypatch.setattr(appearance_evidence, "get_existing_spine", lambda: spine)
    monkeypatch.setattr(chat_appearance, "get_existing_spine", lambda: spine)
    monkeypatch.setattr(chat_appearance, "resolve_chat_user", lambda user: "owner" if user == "local-desktop" else user)

    async def generate(**kwargs):
        assert kwargs["provider"] == "comfyui"
        return ArtGenerationResult("test-task", "comfyui", "test", kwargs["prompt"],
                                   images=[PNG] if kwargs["prompt"] != "no result" else [],
                                   metadata={"comfy_prompt_id": "provider-prompt-id"})

    service = chat_appearance.ChatAppearance(generate, data_dir=tmp_path)
    app = FastAPI()
    app.include_router(service.router())
    app.include_router(appearance_evidence.create_router(service))
    return TestClient(app, client=("127.0.0.1", 9000)), journal, service


def generate(client, **scope):
    response = client.post(f"{PREFIX}/generate", json={**CHAT, **scope, "prompt": "not logged"})
    assert response.status_code == 200, response.text
    return response.json()


def authorize(client, art, **scope):
    return client.post(f"{PREFIX}/authorize", json={**CHAT, **scope, "artifact_id": art["artifact_id"]})


def start(client, art):
    grant = authorize(client, art).json()
    redeem = {**grant, "presentation_id": str(uuid4()), "media_id": str(uuid4())}
    assert client.post(f"{PREFIX}/redeem", json=redeem, headers={**MAIN, "Origin": "miya-app://dist"}).status_code == 403
    response = client.post(f"{PREFIX}/redeem", json=redeem, headers=MAIN)
    assert response.status_code == 200 and response.content == PNG
    assert client.post(f"{PREFIX}/redeem", json=redeem, headers=MAIN).status_code == 404
    return {**{k: redeem[k] for k in ("media_id", "presentation_id")},
            "media_kind": "image", "conversation_scoped": True}


def report(client, attempt, status, **overrides):
    return client.post(RECEIPT, json={**attempt, "status": status, **overrides}, headers=MAIN)


def recall(journal, **scope):
    kwargs = dict(user_id="owner", platform="desktop", session_id=CHAT["session_id"], query=QUESTION, limit=3)
    return journal.recall_actions(**{**kwargs, **scope})


def statuses(events):
    return [(event["payload"]["action"], event["payload"]["result"]["status"]) for event in events]


def test_generation_and_one_authorized_show_link_to_original_chat(setup):
    client, journal, _ = setup
    art = generate(client)
    assert statuses(recall(journal)) == [("art.generate", "generated")]
    assert authorize(client, art, session_id="another-open-chat").status_code == 404
    assert authorize(client, art, usg_id="other-owner").status_code == 404
    attempt = start(client, art)
    assert statuses(recall(journal))[-1] == ("appearance.authorize", "authorized")
    assert report(client, attempt, "closed_after_presentation").status_code == 409
    assert report(client, attempt, "presented", media_id=str(uuid4())).status_code == 404
    assert report(client, attempt, "presented", session_id="another-open-chat").status_code == 422
    assert report(client, attempt, "presented").status_code == 204
    assert report(client, attempt, "load_failed").status_code == 204
    assert report(client, attempt, "replaced_after_presentation").status_code == 204
    assert report(client, attempt, "closed_after_presentation").status_code == 204
    results = journal.recent()
    assert [event.payload["result"]["status"] for event in results] == [
        "requested", "generated", "authorized", "presented", "replaced_after_presentation",
    ]
    assert {event.correlation_id for event in results} == {art["generation_id"]}
    for event in results[1:]:
        assert event.payload["result"]["artifact_id"] == art["artifact_id"]
        assert event.payload["result"]["comfy_prompt_id"] == "provider-prompt-id"
        assert "not logged" not in str(event.payload)
    assert statuses(recall(journal))[-1] == ("appearance.end", "replaced_after_presentation")
    for scope in ({"session_id": "another-open-chat"}, {"user_id": "other-owner"},
                  {"platform": "qqofficial"}, {"group_id": "a-group"}, {"session_id": ""}):
        assert recall(journal, **scope) == []


def test_new_artifact_does_not_inherit_presentation_and_end_requires_presented(setup):
    client, journal, _ = setup
    older = start(client, generate(client))
    assert report(client, older, "presented").status_code == 204
    new = generate(client)
    assert statuses(recall(journal)) == [("art.generate", "generated")]
    attempt = start(client, new)
    assert report(client, attempt, "load_failed").status_code == 204
    assert report(client, attempt, "presented").status_code == 204
    assert report(client, attempt, "closed_after_presentation").status_code == 409
    recalled = recall(journal)
    assert statuses(recalled) == [("art.generate", "generated"), ("appearance.present", "load_failed")]
    assert {event["correlation_id"] for event in recalled} == {new["generation_id"]}
    assert client.post(f"{PREFIX}/generate", json={**CHAT, "prompt": "no result"}).status_code == 502
    assert statuses(recall(journal)) == [("art.generate", "output_unconfirmed")]


def test_manual_or_expired_attempt_cannot_be_attached_to_chat(setup):
    client, journal, service = setup
    art = generate(client)
    attempt = start(client, art)
    service.discard_session(CHAT["session_id"])
    assert report(client, attempt, "presented").status_code == 404
    assert authorize(client, art).status_code == 404
    assert report(client, attempt, "presented", conversation_scoped=False).status_code == 204
    assert journal.recent()[-1].payload["session_id"] == "desktop_appearance_device"
    assert statuses(recall(journal))[-1] == ("appearance.authorize", "authorized")


@pytest.mark.asyncio
async def test_receipts_feed_the_original_context_builder_not_the_current_chat(setup, monkeypatch):
    from core import miya_spine
    from hub.context_builder import ConsumerRequest, ContextBuilder

    client, _, _ = setup
    attempt = start(client, generate(client))
    report(client, attempt, "presented")
    monkeypatch.setattr(miya_spine, "get_existing_spine", appearance_evidence.get_existing_spine)
    builder = ContextBuilder(None)

    async def no_history(*_args, **_kwargs):
        return []

    monkeypatch.setattr(builder, "_load_messages", no_history)
    kwargs = dict(user_id="owner", platform="desktop", current_input=QUESTION, consumers=[ConsumerRequest("main")])
    first = await builder.build(session_id=CHAT["session_id"], **kwargs)
    elsewhere = await builder.build(session_id="another-open-chat", **kwargs)
    records = [entry["content"] for entry in first.get("main")]
    assert any('"status": "generated"' in entry for entry in records)
    assert any('"status": "presented"' in entry and "不表示用户看到了" in entry for entry in records)
    assert elsewhere.get("main") == []


def status(client, **scope):
    response = client.post(f"{PREFIX}/status", json={**CHAT, **scope})
    assert response.status_code == 200, response.text
    return response.json()


def test_png_and_scoped_status_survive_backend_restart(setup, tmp_path):
    client, _, _ = setup
    assert status(client)["generation_status"] == "not_requested"
    art = generate(client)
    result = status(client)
    path = tmp_path / "artwork" / "appearance" / f"{art['artifact_id']}.png"
    assert path.read_bytes() == PNG
    assert list(path.parent.iterdir()) == [path]  # no partial save files
    assert result == {
        "generation_status": "generated", "generation_active": False, "save_status": "saved",
        "saved_path": f"data/artwork/appearance/{path.name}", "presentation_status": "not_requested",
        "artifact_id": art["artifact_id"],
    }
    assert status(client, session_id="other")["saved_path"] is None
    assert status(client, usg_id="other")["saved_path"] is None
    attempt = start(client, art)
    assert status(client)["presentation_status"] == "authorized"
    assert report(client, attempt, "presented").status_code == 204
    assert status(client)["presentation_status"] == "presented"
    assert report(client, attempt, "closed_after_presentation").status_code == 204
    app = FastAPI()
    app.include_router(chat_appearance.ChatAppearance(data_dir=tmp_path).router())
    after_restart = TestClient(app, client=("127.0.0.1", 9000))
    result = status(after_restart)
    assert result["presentation_status"] == "closed_after_presentation"
    assert result["save_status"] == "saved"
    assert result["artifact_id"] is None  # no outstanding invitation or grant revived
    path.unlink()
    assert status(after_restart)["save_status"] == "missing"
    assert status(after_restart)["presentation_status"] == "closed_after_presentation"


def test_status_separates_failed_disk_write_and_window_failure(setup, monkeypatch):
    client, _, service = setup

    def no_disk(_):
        raise OSError("Disk write failed")

    monkeypatch.setattr(service, "_save", no_disk)
    art = generate(client)
    result = status(client)
    assert result["generation_status"] == "generated" and result["save_status"] == "save_failed"
    assert result["saved_path"] is None
    attempt = start(client, art)
    assert report(client, attempt, "load_failed").status_code == 204
    assert status(client)["presentation_status"] == "load_failed"


def test_late_close_for_old_attempt_does_not_replace_new_attempt_status(setup):
    client, _, _ = setup
    art = generate(client)
    first = start(client, art)
    assert report(client, first, "presented").status_code == 204
    second = start(client, art)
    assert report(client, first, "replaced_after_presentation").status_code == 204
    assert status(client)["presentation_status"] == "authorized"
    assert report(client, second, "presented").status_code == 204
    assert status(client)["presentation_status"] == "presented"


def test_authorized_without_frame_remains_unconfirmed_after_restart(setup, tmp_path):
    client, _, _ = setup
    start(client, generate(client))
    app = FastAPI()
    app.include_router(chat_appearance.ChatAppearance(data_dir=tmp_path).router())
    restarted = TestClient(app, client=("127.0.0.1", 9000))
    assert status(restarted)["presentation_status"] == "unknown_after_restart"

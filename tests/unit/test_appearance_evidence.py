"""Regression tests for the local appearance window -> life journal boundary."""

from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.miya_life_event import LifeEventType
from core.miya_life_journal import LifeEventJournal
from core.miya_spine import MiyaSpine
from core.web_api import appearance_evidence

PATH = "/api/desktop/appearance/evidence"
HEADERS = {"X-Miya-Desktop-Evidence": "appearance-v1"}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    journal = LifeEventJournal(tmp_path / "appearance.sqlite3")
    spine = MiyaSpine(event_journal=journal)
    monkeypatch.setattr(appearance_evidence, "get_existing_spine", lambda: spine)
    app = FastAPI()
    app.include_router(appearance_evidence.router)
    body = dict(presentation_id=str(uuid4()), media_id=str(uuid4()), media_kind="image", status="presented")
    return app, spine, journal, body


def test_presentation_and_end_are_distinct_and_replays_do_not_add_events(setup, monkeypatch):
    app, spine, journal, body = setup
    client = TestClient(app, client=("127.0.0.1", 9000))
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 204
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 204
    # Restart does not turn an old callback into a new experience.
    monkeypatch.setattr(appearance_evidence, "get_existing_spine", lambda: MiyaSpine(event_journal=journal))
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 204
    assert client.post(PATH, json={**body, "status": "closed_after_presentation"}, headers=HEADERS).status_code == 204
    events = journal.recent()
    assert [event.payload["action"] for event in events] == ["appearance.present", "appearance.end"]
    for event in events:
        assert event.event_type == LifeEventType.ACTION_RESULT
        assert event.correlation_id == body["presentation_id"]
        assert event.payload["session_id"] == "desktop_appearance_device"
        assert not event.payload.get("user_id")
        assert event.payload["result"]["media_id"] == body["media_id"]
    assert spine.recall_action_experiences(user_id="local-user", platform="desktop", session_id="chat-a") == []
    assert spine.recall_action_experiences(user_id="local-user", platform="qqofficial") == []


@pytest.mark.parametrize(("status", "success"), [
    ("load_failed", False), ("unknown_timeout", None), ("closed_before_presentation", None),
    ("interrupted_before_presentation", None), ("replaced_before_presentation", None),
])
def test_failure_and_missing_confirmation_are_not_success(setup, status, success):
    app, _, journal, body = setup
    client = TestClient(app, client=("::1", 9000))
    assert client.post(PATH, json={**body, "status": status}, headers=HEADERS).status_code == 204
    event, = journal.recent()
    assert event.payload["result"]["status"] == status
    assert event.payload["result"]["success"] is success


@pytest.mark.parametrize(("peer", "headers"), [
    ("192.168.0.42", HEADERS),
    ("127.0.0.1", {}),
    ("127.0.0.1", {**HEADERS, "Origin": "https://example.com"}),
    ("127.0.0.1", {**HEADERS, "Origin": "miya-app://dist"}),
    ("127.0.0.1", {**HEADERS, "Sec-Fetch-Site": "same-origin"}),
])
def test_lan_and_browser_publishers_are_rejected(setup, peer, headers):
    app, _, journal, body = setup
    assert TestClient(app, client=(peer, 9000)).post(PATH, json=body, headers=headers).status_code == 403
    assert journal.recent() == []


def test_cannot_inject_file_path_or_conversation_identity(setup, monkeypatch):
    app, _, journal, body = setup
    client = TestClient(app, client=("127.0.0.1", 9000))
    for addition in ({"filename": "private.png"}, {"user_id": "somebody"}, {"media_id": "private.png"}):
        assert client.post(PATH, json={**body, **addition}, headers=HEADERS).status_code == 422
    monkeypatch.setattr(appearance_evidence, "get_existing_spine", lambda: None)
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 503
    assert journal.recent() == []

import asyncio
import hashlib
import sys
import zipfile
from pathlib import Path

from PIL import Image
import pytest

from core.jmcomic_jobs import JmcomicJobs


def owner(target="user-1", *, kind="private", platform="weixin", session="session-1"):
    return {"target": target, "kind": kind, "platform": platform, "session_id": session}


def successful_job(manager, tmp_path):
    job = {
        "job_id": "a" * 16,
        "owner": owner(),
        "output_dir": str(tmp_path / "output"),
        "album_id": "123",
        "status": "verifying",
        "files": 1,
        "expected": 1,
        "chapters": [{"id": "456", "expected": 1}],
        "metadata_complete": True,
        "pages": [],
        "errors": [],
        "error": "",
        "timeout": 30,
        "attempt": 1,
        "worker_pid": None,
        "archive": "",
        "archive_sha256": "",
        "candidates": [],
        "created_at": 1,
        "updated_at": 1,
    }
    root = tmp_path / "output"
    image = root / "pages" / "456" / "00001.jpg"
    image.parent.mkdir(parents=True)
    Image.new("RGB", (3, 3), "red").save(image)
    from core.jmcomic_jobs import image_record

    job["pages"] = [{"chapter_id": "456", "index": 1, "path": "pages/456/00001.jpg",
                     "status": "saved", **image_record(image)}]
    return job, image


def test_package_requires_exact_chapter_page_set_and_valid_image(tmp_path):
    manager = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    job, image = successful_job(manager, tmp_path)
    archive, _archive_hash = manager._package(job)
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.testzip() is None
        assert bundle.namelist() == ["pages/456/00001.jpg"]

    job["pages"].clear()
    with pytest.raises(ValueError, match="逐页清单"):
        manager._package(job)

    job["pages"] = [{"chapter_id": "456", "index": 1, "path": "pages/456/00001.jpg",
                     "status": "saved", "size": image.stat().st_size, "sha256": "stale"}]
    with pytest.raises(ValueError, match="图片校验失败"):
        manager._package(job)


def test_task_lookup_is_scoped_to_owner_and_group_platform(tmp_path):
    manager = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    job, _ = successful_job(manager, tmp_path)
    manager.jobs[job["job_id"]] = job
    assert manager.get(job["job_id"], owner()) is job
    with pytest.raises(ValueError, match="找不到"):
        manager.get(job["job_id"], owner("someone-else"))

    group_job = dict(job, job_id="b" * 16, owner=owner("group-9", kind="group", platform="qq"))
    manager.jobs[group_job["job_id"]] = group_job
    with pytest.raises(ValueError, match="找不到"):
        manager.get(group_job["job_id"], owner("group-9", kind="group", platform="discord"))


def test_active_manifest_from_crash_becomes_resumable_unknown(tmp_path):
    manager = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    job, _ = successful_job(manager, tmp_path)
    job.update(status="running", attempt=1, query="query", expected=4)
    manager._save(job)

    recovered = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    loaded = recovered.get(job["job_id"], owner())
    assert loaded["status"] == "unknown"
    assert "重启" in loaded["error"]
    assert recovered.payload(loaded)["success"] is None


def test_partial_payload_requests_dsh_diagnosis_only_after_download_failure(tmp_path):
    manager = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    job, _ = successful_job(manager, tmp_path)
    job["status"] = "partial"
    payload = manager.payload(job)
    assert payload["success"] is False
    assert payload["diagnostic"]["tool"] == "mcp_dsh_execute"
    assert "逐页校验" in payload["diagnostic"]["arguments"]["task"]

    job["status"] = "running"
    assert "diagnostic" not in manager.payload(job)
    assert "不要重复下载" in manager.payload(job)["next_action"]


def test_unverified_job_archive_cannot_be_sent(tmp_path):
    manager = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    job, image = successful_job(manager, tmp_path)
    manager.jobs[job["job_id"]] = job
    assert "尚未完整校验" in manager.delivery_error(image, owner())
    assert "其他会话" in manager.delivery_error(image, owner("another"))

    archive, _archive_hash = manager._package(job)
    job["status"] = "succeeded"
    job["archive"] = str(archive)
    job["archive_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert manager.delivery_error(archive, owner()) == ""
    archive.write_bytes(b"changed")
    assert "已被修改" in manager.delivery_error(archive, owner())


def test_busy_state_is_scoped_to_private_user_and_group_platform(tmp_path):
    manager = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    job, _ = successful_job(manager, tmp_path)
    job["status"] = "running"
    manager.jobs[job["job_id"]] = job
    assert manager.busy_for("user-1", "private", "weixin")
    assert not manager.busy_for("other-user", "private", "weixin")

    job["owner"] = owner("group-9", kind="group", platform="qq")
    assert manager.busy_for("group-9", "group", "qq")
    assert not manager.busy_for("group-9", "group", "discord")


def test_unknown_managed_archive_is_rejected(tmp_path):
    manager = JmcomicJobs(store=tmp_path / "jobs", command=lambda _: [])
    fake_archive = tmp_path / ".jmcomic-jobs" / "missing" / "files" / "album.zip"
    fake_archive.parent.mkdir(parents=True)
    fake_archive.write_bytes(b"not verified")
    assert "完整性清单" in manager.delivery_error(fake_archive, owner())


def test_duplicate_request_prefers_active_job_over_older_failure(tmp_path, monkeypatch):
    manager = JmcomicJobs(store=tmp_path / "jobs")
    failed, _ = successful_job(manager, tmp_path)
    failed.update(status="failed", query="fixture")
    active = dict(failed, job_id="b" * 16, status="running", updated_at=2)
    manager.jobs = {failed["job_id"]: failed, active["job_id"]: active}
    monkeypatch.setattr(manager, "_launch", lambda _job: pytest.fail("duplicate worker launched"))

    result = manager.start(album_id="123", query="fixture", save_dir=tmp_path, owner=owner())

    assert result is active
    assert failed["status"] == "failed"


def test_resume_applies_new_timeout_and_keeps_verified_pages(tmp_path, monkeypatch):
    manager = JmcomicJobs(store=tmp_path / "jobs")
    job, _ = successful_job(manager, tmp_path)
    job.update(status="partial", stage="downloading", errors=["old failure"])
    pages = list(job["pages"])
    launched = []
    monkeypatch.setattr(manager, "_launch", launched.append)

    manager.resume(job, timeout=900)

    assert launched == [job]
    assert job["timeout"] == 900
    assert job["pages"] == pages
    assert job["errors"] == []
    assert job["stage"] == "queued"
    # A duplicate resume cannot change a running attempt's existing deadline.
    manager.resume(job, timeout=600)
    assert job["timeout"] == 900
    assert len(launched) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [None, 900, 29, 1801])
async def test_tool_validates_and_forwards_resume_timeout(tmp_path, monkeypatch, timeout):
    import json

    from webnet.ToolNet.base import ToolContext
    from webnet.ToolNet.tools.basic import jmcomic_download as tool

    manager = JmcomicJobs(store=tmp_path / "jobs")
    job, _ = successful_job(manager, tmp_path)
    job.update(status="partial", timeout=150)
    manager.jobs[job["job_id"]] = job
    launched = []
    monkeypatch.setattr(manager, "_launch", launched.append)
    monkeypatch.setattr(tool, "get_jmcomic_jobs", lambda: manager)
    monkeypatch.setattr(tool.importlib.util, "find_spec", lambda _name: object())
    args = {"action": "resume", "job_id": job["job_id"], "wait": False}
    if timeout is not None:
        args["timeout"] = timeout

    result = json.loads(await tool.JmcomicDownloadTool().execute(
        args, ToolContext(user_id="user-1", platform="weixin", session_id="session-1"),
    ))

    if timeout is not None and not 30 <= timeout <= 1800:
        assert result["status"] == "failed"
        assert not launched
        assert job["timeout"] == 150
    else:
        assert result["status"] == "queued"
        assert launched == [job]
        assert job["timeout"] == (150 if timeout is None else timeout)


@pytest.mark.asyncio
async def test_supervisor_publishes_only_a_verified_archive(tmp_path):
    code = """
import json, sys
from pathlib import Path
from PIL import Image
from core.jmcomic_jobs import atomic_json, image_record
request = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
root = Path(request['output_dir'])
image = root / 'pages' / '456' / '00001.jpg'
image.parent.mkdir(parents=True, exist_ok=True)
Image.new('RGB', (4, 4), 'blue').save(image)
page = {'chapter_id': '456', 'index': 1, 'path': 'pages/456/00001.jpg',
        'status': 'saved', **image_record(image)}
atomic_json(Path(request['progress_path']), {
    'attempt': request['attempt'], 'album_id': '123', 'title': 'fixture',
    'expected': 1, 'chapters': [{'id': '456', 'expected': 1}],
    'metadata_complete': True, 'pages': [page], 'errors': [], 'candidates': [],
})
"""
    manager = JmcomicJobs(
        store=tmp_path / "jobs",
        command=lambda request: [sys.executable, "-c", code, str(request)],
    )
    job = manager.start(album_id="123", query="", save_dir=tmp_path, owner=owner(), timeout=20)
    await manager.wait(job, 20)

    assert job["status"] == "succeeded"
    assert manager.payload(job)["stage"] == "complete"
    assert job["files"] == job["expected"] == 1
    assert Path(job["archive"]).is_file()
    assert hashlib.sha256(Path(job["archive"]).read_bytes()).hexdigest() == job["archive_sha256"]


@pytest.mark.asyncio
async def test_supervisor_times_out_and_reaps_worker(tmp_path):
    manager = JmcomicJobs(
        store=tmp_path / "jobs",
        command=lambda _request: [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    job = manager.start(album_id="124", query="", save_dir=tmp_path, owner=owner(), timeout=0.5)
    await manager.wait(job, 10)

    assert job["status"] == "timed_out"
    assert job["worker_pid"] is None
    assert job["error"]

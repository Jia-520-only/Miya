from types import SimpleNamespace
import copy
import json
import subprocess
import sys
import zipfile

from PIL import Image
import pytest

from core.jmcomic_jobs import JmcomicJobs, PROJECT_ROOT, atomic_json
from core.jmcomic_worker import DownloadWorker


class Photo:
    def __init__(self, photo_id, count, scramble_id="220980"):
        self.id = str(photo_id)
        self.page_arr = [f"{index:05}.webp" for index in range(1, count + 1)]
        self.scramble_id = scramble_id
        self.from_album = None

    def __len__(self):
        return len(self.page_arr)

    def __iter__(self):
        return iter([SimpleNamespace(is_gif=False, index=index)
                     for index, _ in enumerate(self.page_arr, 1)])


class Client:
    def __init__(self, domain, count):
        self.domain = domain
        self.count = count
        self.photo_calls = []

    def get_album_detail(self, album_id):
        return Album(album_id)

    def get_photo_detail(self, photo_id, **kwargs):
        self.photo_calls.append((photo_id, kwargs))
        return Photo(photo_id, self.count)


def worker(tmp_path):
    return DownloadWorker({
        "attempt": 1, "album_id": "123", "query": "", "output_dir": str(tmp_path),
        "progress_path": str(tmp_path / "progress.json"), "expected": 0,
        "chapters": [], "pages": [], "candidates": [],
    }, SimpleNamespace())


class Album:
    def __init__(self, album_id):
        self.id = album_id
        self.title = "fixture"
        self.page_count = 2
        self.stub = SimpleNamespace(id=album_id)

    def __iter__(self):
        return iter([self.stub])

    def __len__(self):
        return 1


def test_empty_metadata_is_rejected_before_plan_is_published(tmp_path):
    instance = worker(tmp_path)
    empty = Client("api-bad.example", 0)
    complete = Client("api-good.example", 2)

    with pytest.raises(ValueError, match="为空"):
        instance._plan(empty)

    plan = instance._plan(complete)

    assert len(plan) == 2
    assert complete.photo_calls == [("123", {"fetch_album": False, "fetch_scramble_id": False})]
    assert len(instance.state["pages"]) == 2


def test_photo_without_scramble_id_is_rejected_before_download(tmp_path):
    instance = worker(tmp_path)
    client = Client("api.example", 2)
    client.get_photo_detail = lambda _photo_id, **_kwargs: Photo("123", 2, scramble_id="")

    with pytest.raises(ValueError, match="解码参数"):
        instance._plan(client)


def fake_library(*, empty_first=True, failed_pages=(), fail_init=False):
    built, downloaded = [], []

    class FakeClient(Client):
        def get_domain_list(self):
            return ["api-bad.example", "api-good.example"]

        def download_by_image_detail(self, image, target, decode_image=True):
            downloaded.append(image.index)
            if image.index in failed_pages:
                raise OSError("fixture image server unavailable")
            Image.new("RGB", (8, 8), "blue").save(target)

    class Option:
        @classmethod
        def construct(cls, config):
            option = cls()
            option.domain = config["client"].get("domain", ["api-bad.example"])[0]
            return option

        def build_jm_client(self):
            built.append(self.domain)
            if fail_init and self.domain == "api-bad.example":
                raise OSError("fixture client initialization failed")
            count = 0 if empty_first and self.domain == "api-bad.example" else 2
            return FakeClient(self.domain, count)

        def decide_download_image_decode(self, _image):
            return True

    def discover_html():
        pytest.fail("valid API metadata must not lead to HTML discovery")

    library = SimpleNamespace(JmOption=Option, JmModuleConfig=SimpleNamespace(
        DOMAIN_API_LIST=["api-bad.example", "api-good.example"], get_html_domain_all=discover_html,
    ))
    return library, built, downloaded


@pytest.mark.parametrize("fail_init", [False, True])
def test_worker_rotates_api_even_when_initial_client_cannot_initialize(tmp_path, fail_init):
    instance = worker(tmp_path)
    library, built, downloaded = fake_library(fail_init=fail_init)
    instance = DownloadWorker(instance.request, library)

    assert instance.run()
    assert built[-1] == "api-good.example"
    assert sorted(downloaded) == [1, 2]
    assert instance.state["stage"] == "downloaded"
    assert instance.state["source"] == "api:api-good.example"


@pytest.mark.parametrize("tamper", [False, True])
def test_resume_repairs_only_missing_or_changed_pages_then_packages(tmp_path, tamper):
    initial = worker(tmp_path)
    library, built, downloaded = fake_library(empty_first=False, failed_pages={2})
    initial = DownloadWorker(initial.request, library)
    assert not initial.run()
    # An image failure must not restart the metadata/website fallback chain.
    assert built == ["api-bad.example"]
    assert initial.state["stage"] == "downloading"
    assert [p["status"] for p in initial.state["pages"]] == ["saved", "failed"]
    if tamper:
        (tmp_path / initial.state["pages"][0]["path"]).write_bytes(b"broken image")

    library, _, downloaded = fake_library(empty_first=False)
    request = {**initial.request, **copy.deepcopy(initial.state), "attempt": 2}
    resumed = DownloadWorker(request, library)
    assert resumed.run()
    assert sorted(downloaded) == ([1, 2] if tamper else [2])
    archive, digest = JmcomicJobs._package({**resumed.state, "output_dir": str(tmp_path)})
    assert len(digest) == 64
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.testzip() is None
        assert bundle.namelist() == ["pages/123/00001.jpg", "pages/123/00002.jpg"]


@pytest.mark.parametrize("success", [False, True])
def test_worker_exits_normally_with_parent_stdin_still_open(tmp_path, success):
    instance = worker(tmp_path)
    request = tmp_path / "request.json"
    atomic_json(request, instance.request)
    code = """
import sys
from types import SimpleNamespace
sys.modules['jmcomic'] = SimpleNamespace()
from core import jmcomic_worker as worker
success = sys.argv[1] == 'True'
worker.DownloadWorker.run = lambda self: success
sys.argv = ['fixture', '--request', sys.argv[2]]
raise SystemExit(worker.main())
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(success), str(request)], cwd=PROJECT_ROOT,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        # communicate() closes stdin, which would simulate parent loss instead.
        process.wait(timeout=10)
        _, stderr = process.communicate(timeout=2)
        assert process.returncode == (0 if success else 1), stderr.decode(errors="replace")
        assert b"_enter_buffered_busy" not in stderr
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


def test_parent_eof_terminates_a_blocked_worker():
    code = """
import threading, time
from core.jmcomic_worker import _parent_lifeline
threading.Thread(target=_parent_lifeline, args=(0,), daemon=True).start()
time.sleep(60)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code], cwd=PROJECT_ROOT,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        process.stdin.close()
        process.wait(timeout=10)
        assert process.returncode == 2
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()


@pytest.mark.asyncio
async def test_persisted_partial_job_resumes_in_new_worker_and_verifies_archive(tmp_path):
    code = """
import runpy, sys
from pathlib import Path
from core.jmcomic_jobs import atomic_json, read_json
from core import jmcomic_worker as worker
request = read_json(Path(sys.argv[1]))
fixture = runpy.run_path('tests/test_jmcomic_worker.py')['fake_library']
library, _, downloaded = fixture(empty_first=False, failed_pages={2} if request['attempt'] == 1 else ())
sys.modules['jmcomic'] = library
sys.argv = ['fixture', '--request', sys.argv[1]]
result = worker.main()
atomic_json(Path(request['output_dir']) / ('audit-%s.json' % request['attempt']), {'downloaded': downloaded})
raise SystemExit(result)
"""
    def command(request):
        return [sys.executable, "-c", code, str(request)]
    store = tmp_path / "jobs"
    owner = {"target": "fixture", "kind": "private", "platform": "test", "session_id": "fixture"}
    manager = JmcomicJobs(store=store, command=command)
    job = manager.start(album_id="123", query="", save_dir=tmp_path, owner=owner, timeout=20)
    await manager.wait(job, 20)
    assert job["status"] == "partial"
    assert job["files"] == 1
    first_image = tmp_path / ".jmcomic-jobs" / job["job_id"] / "files" / "pages/123/00001.jpg"
    first_mtime = first_image.stat().st_mtime_ns

    recovered = JmcomicJobs(store=store, command=command)
    resumed = recovered.get(job["job_id"], owner)
    recovered.resume(resumed, timeout=30)
    await recovered.wait(resumed, 20)

    assert resumed["status"] == "succeeded"
    assert resumed["attempt"] == 2
    assert resumed["files"] == resumed["expected"] == 2
    assert resumed["output_dir"] == job["output_dir"]
    assert first_image.stat().st_mtime_ns == first_mtime
    audit = json.loads((first_image.parents[2] / "audit-2.json").read_text(encoding="utf-8"))
    assert audit["downloaded"] == [2]
    with zipfile.ZipFile(resumed["archive"]) as bundle:
        assert bundle.testzip() is None
        assert len(bundle.infolist()) == 2
    assert recovered.delivery_error(first_image.parents[2] / "album-123.zip", owner) == ""
    log = (store / resumed["job_id"] / "worker.log").read_bytes()
    assert b"_enter_buffered_busy" not in log

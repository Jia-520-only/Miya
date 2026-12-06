"""Download completion must reflect this album's actual files and chapters."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from webnet.ToolNet.base import ToolContext
from webnet.ToolNet.tools.basic import jmcomic_download as jm


class Detail:
    def __init__(self, id, count, page_count=0):
        self.id = id
        self.count = count
        self.page_count = page_count

    def __len__(self):
        return self.count


def download_result(tmp_path, *, pages=2, records=2, chapters=1, saved=True, failed=False):
    album = Detail("123", chapters, pages)
    photo = Detail("456", pages)
    album_dir = tmp_path / "123"
    photo_dir = album_dir / "456"
    photo_dir.mkdir(parents=True, exist_ok=True)
    images = []
    for index in range(records):
        filepath = photo_dir / f"{index:05}.jpg"
        if saved:
            filepath.write_bytes(b"test-image")
        images.append((str(filepath), SimpleNamespace()))
    downloader = SimpleNamespace(
        download_success_dict={album: {photo: images}},
        download_failed_image=[("image", RuntimeError("network failure"))] if failed else [],
        download_failed_photo=[],
    )
    # The public API in older jmcomic versions returns this tuple, without a manifest.
    return album, downloader


def install_jmcomic(monkeypatch, tmp_path, outcomes, search_ids=None):
    calls = []
    search_calls = []

    class Option:
        @classmethod
        def construct(cls, config):
            option = cls()
            option.impl = config["client"]["impl"]
            option.dir_rule = SimpleNamespace(decide_album_root_dir=lambda album: str(tmp_path / album.id))
            return option

        def build_jm_client(self):
            def search(query, page):
                search_calls.append((self.impl, query, page))
                return SimpleNamespace(iter_id_title=lambda: iter(search_ids or []))

            return SimpleNamespace(search_site=search)

        def download_album(self, aid):
            calls.append((self.impl, aid))
            outcome = outcomes[self.impl]
            if isinstance(outcome, list):
                outcome = outcome.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setitem(sys.modules, "jmcomic", SimpleNamespace(
        JmOption=Option,
        JmModuleConfig=SimpleNamespace(get_html_domain_all=lambda: ["18comic.vip"]),
    ))
    return calls, search_calls


@pytest.mark.anyio
async def test_empty_api_chapter_retries_html_and_keeps_selected_album(monkeypatch, tmp_path):
    empty = download_result(tmp_path / "api", pages=0, records=0)
    complete = download_result(tmp_path, pages=2)
    calls, searches = install_jmcomic(
        monkeypatch, tmp_path, {"api": empty, "html": complete}, [("123", "selected"), ("789", "other")]
    )
    # Unrelated files must neither inflate the count nor become the returned directory.
    (tmp_path / "unrelated.jpg").write_bytes(b"other")
    result = await jm.JmcomicDownloadTool().execute({"query": "example", "save_dir": str(tmp_path)}, ToolContext())

    assert calls == [("api", "123"), ("html", "123")]
    assert searches == [("api", "example", 1)]
    assert "✅" in result and "图片数: 2" in result
    assert f"目录: {tmp_path / '123' / '456'}" in result
    assert "789 | other" in result


@pytest.mark.anyio
async def test_complete_api_does_not_retry_html(monkeypatch, tmp_path):
    calls, _ = install_jmcomic(monkeypatch, tmp_path, {"api": download_result(tmp_path)})
    result = await jm.JmcomicDownloadTool().execute({"album_id": 123, "save_dir": str(tmp_path)}, ToolContext())
    assert calls == [("api", "123")]
    assert "✅" in result


@pytest.mark.anyio
async def test_html_retries_transient_image_failures(monkeypatch, tmp_path):
    partial = download_result(tmp_path, failed=True)
    complete = download_result(tmp_path)
    calls, _ = install_jmcomic(monkeypatch, tmp_path, {"api": RuntimeError("empty"), "html": [partial, complete]})

    result = await jm.JmcomicDownloadTool().execute({"album_id": "123", "save_dir": str(tmp_path)}, ToolContext())

    assert calls == [("api", "123"), ("html", "123"), ("html", "123")]
    assert "✅" in result and "图片数: 2" in result


@pytest.mark.anyio
async def test_both_clients_empty_never_report_success(monkeypatch, tmp_path):
    empty = download_result(tmp_path, pages=0, records=0)
    install_jmcomic(monkeypatch, tmp_path, {"api": empty, "html": empty})
    result = await jm.JmcomicDownloadTool().execute({"album_id": "123", "save_dir": str(tmp_path)}, ToolContext())
    assert result.startswith("❌") and "✅" not in result
    assert "api:" in result and "html:" in result


@pytest.mark.parametrize("kwargs", [
    {"pages": 0, "records": 0},
    {"records": 1},
    {"saved": False},
    {"failed": True},
    {"chapters": 2},
])
def test_rejects_empty_partial_missing_or_failed_files(tmp_path, kwargs):
    with pytest.raises(RuntimeError):
        jm._check_download(download_result(tmp_path, **kwargs))


def test_rejects_zero_byte_file(tmp_path):
    result = download_result(tmp_path)
    (tmp_path / "123" / "456" / "00000.jpg").write_bytes(b"")
    with pytest.raises(RuntimeError, match="图片未成功保存"):
        jm._check_download(result)


def test_sync_work_can_run_on_successive_event_loops():
    assert asyncio.run(jm._run_sync(lambda: "first")) == "first"
    assert asyncio.run(jm._run_sync(lambda: "second")) == "second"

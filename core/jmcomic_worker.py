"""Isolated, bounded-by-parent JMComic worker. Writes progress, never declares success."""

from __future__ import annotations

import argparse
import atexit
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import os
from pathlib import Path
import re
import sys
import threading

from core.jmcomic_jobs import atomic_json, image_record, read_json

logger = logging.getLogger(__name__)
_worker_stopping = threading.Event()


class DownloadWorker:
    def __init__(self, request: dict, jmcomic):
        self.request = request
        self.jmcomic = jmcomic
        self.root = Path(request["output_dir"]).resolve()
        self.progress = Path(request["progress_path"])
        self.lock = threading.Lock()
        self.api_domains = list(getattr(getattr(jmcomic, "JmModuleConfig", None), "DOMAIN_API_LIST", []))
        self.state = {
            "attempt": request["attempt"], "album_id": request["album_id"],
            "expected": request.get("expected", 0), "chapters": request.get("chapters", []),
            "metadata_complete": False, "pages": request.get("pages", []),
            "errors": [], "candidates": request.get("candidates", []),
            "stage": "metadata", "source": "",
        }

    def publish(self):
        atomic_json(self.progress, self.state)

    def _clients(self):
        # Discovery can itself hang or fail. The working API must not wait for it.
        yield "api", None
        # A reachable API node can return an empty chapter with HTTP 200. The
        # library retries transport failures only, so try fresh clients/caches
        # on the other API nodes before falling back to the website.
        for domain in self.api_domains:
            yield "api", domain
        try:
            domains = self.jmcomic.JmModuleConfig.get_html_domain_all()[:3]
        except Exception as exc:
            logger.warning("网页域名发现失败: %s", str(exc)[:200])
            domains = ["18comic.vip", "18comic.org", "jm365.work"]
        for domain in domains:
            yield "html", domain

    def _option(self, impl, domain):
        return self.jmcomic.JmOption.construct({
            "log": False,
            "client": {"impl": impl, "cache": True, "retry_times": 1,
                       "postman": {"meta_data": {"timeout": 12}},
                       **({"domain": [domain]} if domain else {})},
        })

    def _plan(self, client) -> list:
        aid = self.state["album_id"]
        if not aid:
            rows = list(client.search_site(self.request["query"], page=1).iter_id_title())[:8]
            if not rows:
                raise ValueError("没有搜索结果")
            aid = str(rows[0][0])
            self.state["album_id"] = aid  # Keep the same selection during fallback/resume.
            self.state["candidates"] = [{"album_id": str(a), "title": str(t)[:120]} for a, t in rows[1:]]
            self.publish()
        if not re.fullmatch(r"[0-9]+", aid):
            raise ValueError("资源 ID 无效")
        album = client.get_album_detail(aid)
        if str(album.id) != aid:
            raise ValueError("站点返回了其他资源的元数据")
        chapters, plan = [], []
        for stub in album:
            photo = client.get_photo_detail(str(stub.id), fetch_album=False, fetch_scramble_id=False)
            chapter_id = str(photo.id)
            if chapter_id != str(stub.id) or not re.fullmatch(r"[0-9]+", chapter_id) or not len(photo):
                raise ValueError(f"章节 {stub.id} 为空或元数据不符")
            photo.from_album = album
            if not getattr(photo, "scramble_id", "") and hasattr(client, "get_scramble_id"):
                photo.scramble_id = client.get_scramble_id(chapter_id, aid)
            if not str(getattr(photo, "scramble_id", "")).isdigit():
                raise ValueError(f"章节 {chapter_id} 缺少图片解码参数")
            chapters.append({"id": chapter_id, "expected": len(photo)})
            for index, image in enumerate(photo, 1):
                suffix = ".gif" if image.is_gif else ".jpg"
                plan.append(({"chapter_id": chapter_id, "index": index,
                              "path": f"pages/{chapter_id}/{index:05}{suffix}", "status": "pending"}, image))
        advertised = int(getattr(album, "page_count", 0) or 0)
        if not plan or (advertised and len(plan) != advertised) or len(chapters) != len(album):
            raise ValueError(f"元数据页数不一致: 章节合计 {len(plan)}，站点标记 {advertised}")
        if len({c["id"] for c in chapters}) != len(chapters):
            raise ValueError("站点返回了重复章节")
        previous = {(p["chapter_id"], p["index"]): p for p in self.state["pages"]}
        pages = []
        for page, _image in plan:
            old = previous.get((page["chapter_id"], page["index"]))
            if old and old.get("status") == "saved" and old.get("path") == page["path"]:
                try:
                    actual = image_record(self.root / page["path"])
                    if all(old.get(k) == v for k, v in actual.items()):
                        page.update(status="saved", **actual)
                except (OSError, ValueError, SyntaxError):
                    pass
            pages.append(page)
        self.state.update(title=str(album.title), expected=len(pages), chapters=chapters,
                          metadata_complete=True, pages=pages)
        self.publish()
        return plan

    def _download_page(self, client, option, page, image):
        if page["status"] == "saved":
            return
        target = self.root / page["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.stem + ".part" + target.suffix)
        error = ""
        for _attempt in range(2):
            try:
                # Never allow the library's exists-only cache to accept empty,
                # truncated or error-response files. Publish only after decode.
                client.download_by_image_detail(image, str(temporary),
                                               decode_image=option.decide_download_image_decode(image))
                record = image_record(temporary)
                os.replace(temporary, target)
                with self.lock:
                    page.update(status="saved", error="", **record)
                    self.publish()
                return
            except Exception as exc:
                error = str(exc)[:400]
            finally:
                temporary.unlink(missing_ok=True)
        with self.lock:
            page.update(status="failed", error=error)
            self.publish()

    def run(self) -> bool:
        self.root.mkdir(parents=True, exist_ok=True)
        self.publish()
        for impl, domain in self._clients():
            label = f"{impl}:{domain}" if domain else impl
            self.state.update(stage="metadata", source=label)
            self.publish()
            try:
                option = self._option(impl, domain)
                client = option.build_jm_client()
                if impl == "api" and domain is None:
                    domains = list(client.get_domain_list())
                    self.api_domains = list(dict.fromkeys([
                        *domains[1:], *self.jmcomic.JmModuleConfig.DOMAIN_API_LIST,
                    ]))
                    if domains:
                        self.api_domains = [d for d in self.api_domains if d != domains[0]][:6]
                plan = self._plan(client)
            except Exception as exc:
                self.state["errors"].append(f"{label}: {str(exc)[:400]}")
                self.publish()
                logger.warning("下载 %s 失败: %s", label, str(exc)[:400])
                continue
            # Once metadata is complete, API/HTML switching cannot repair a
            # failed image CDN. Keep the verified pages for a bounded resume.
            self.state["stage"] = "downloading"
            self.publish()
            try:
                with ThreadPoolExecutor(max_workers=4, thread_name_prefix="jm-page") as pool:
                    futures = [pool.submit(self._download_page, client, option, page, image)
                               for page, image in plan if page["status"] != "saved"]
                    for future in as_completed(futures):
                        future.result()
                if all(p["status"] == "saved" for p in self.state["pages"]):
                    self.state["stage"] = "downloaded"
                    self.publish()
                    return True
                raise RuntimeError(f"缺少 {sum(p['status'] != 'saved' for p in self.state['pages'])} 页")
            except Exception as exc:
                self.state["errors"].append(f"{label}: {str(exc)[:400]}")
                self.publish()
                logger.warning("下载 %s 失败: %s", label, str(exc)[:400])
                return False
        return False


def _parent_lifeline(fd: int):
    # The supervisor owns stdin. EOF means it exited or crashed; network threads
    # must then stop too, even if Python's executor is waiting on a CDN.
    # A buffered stdin read in a daemon thread holds Python's BufferedReader
    # lock during normal interpreter shutdown, causing _enter_buffered_busy.
    try:
        while os.read(fd, 1):
            pass
    except OSError:
        pass
    if not _worker_stopping.is_set():
        os._exit(2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    args = parser.parse_args()
    atexit.register(_worker_stopping.set)
    threading.Thread(target=_parent_lifeline, args=(sys.stdin.fileno(),),
                     daemon=True, name="parent-lifeline").start()
    try:
        import jmcomic

        return 0 if DownloadWorker(read_json(Path(args.request)), jmcomic).run() else 1
    except Exception as exc:
        logger.exception("下载工作进程失败: %s", exc)
        return 1
    finally:
        _worker_stopping.set()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(main())

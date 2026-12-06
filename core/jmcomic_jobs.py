"""Durable JMComic jobs. Only the supervisor decides whether a download succeeded."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
import zipfile

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DOWNLOAD_ROOT = PROJECT_ROOT / "data" / "downloads" / "jmcomic"
ACTIVE = {"queued", "running", "verifying", "cancelling"}
RETRYABLE = {"partial", "failed", "timed_out", "cancelled", "unknown"}


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("任务记录必须是 JSON 对象")
    return value


def file_hash(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def image_record(path: Path) -> dict:
    """A nonempty HTTP error page or truncated image is not a downloaded page."""
    from PIL import Image

    if path.stat().st_size <= 0:
        raise ValueError(f"空图片: {path.name}")
    with Image.open(path) as image:
        image.verify()
    with Image.open(path) as image:
        image.load()
    return {"size": path.stat().st_size, "sha256": file_hash(path)}


def owner_scope(context) -> dict:
    group = str(getattr(context, "group_id", "") or "")
    kind = str(getattr(context, "message_type", "") or ("group" if group else "private"))
    if kind == "group":
        target = group
    elif kind == "channel":
        target = str(getattr(context, "channel_id", "") or group)
    else:
        kind = "private"
        target = str(getattr(context, "user_id", "") or getattr(context, "platform_user_id", "") or "")
    return {
        "platform": str(getattr(context, "platform", "") or ""),
        "kind": kind,
        "target": target,
        "session_id": str(getattr(context, "session_id", "") or ""),
    }


def _same_owner(left: dict, right: dict) -> bool:
    # Canonical user IDs may be used across private platforms. Groups/channels
    # remain bound to their platform and audience; sessions never fall back.
    if left.get("kind") != right.get("kind") or left.get("target") != right.get("target"):
        return False
    if left.get("session_id") != right.get("session_id"):
        return False
    if not left.get("target"):
        return bool(left.get("session_id")) and left.get("platform") == right.get("platform")
    return left.get("kind") == "private" or left.get("platform") == right.get("platform")


class JmcomicJobs:
    def __init__(self, store: Path | None = None, command=None):
        self.store = Path(store or DOWNLOAD_ROOT / ".jobs").resolve()
        self.command = command or self._worker_command
        self.jobs: dict[str, dict] = {}
        self.runs: dict[str, asyncio.Task] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        self.stops: dict[str, str] = {}
        self._load()

    def _load(self):
        for path in self.store.glob("*/manifest.json"):
            try:
                job = read_json(path)
                if job.get("job_id") != path.parent.name or not re.fullmatch(r"[a-f0-9]{16}", job["job_id"]):
                    continue
                if job.get("status") in ACTIVE:
                    progress = path.parent / f"progress-{int(job.get('attempt', 0))}.json"
                    if progress.is_file():
                        self._progress(job, progress)
                    job.update(status="unknown", error="守护进程重启，下载已中断；请恢复原任务", worker_pid=None)
                    atomic_json(path, job)
                self.jobs[job["job_id"]] = job
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("跳过损坏的下载任务记录: %s", path)

    def _save(self, job: dict):
        job["updated_at"] = time.time()
        atomic_json(self.store / job["job_id"] / "manifest.json", job)

    @staticmethod
    def _worker_command(request: Path) -> list[str]:
        return [sys.executable, "-m", "core.jmcomic_worker", "--request", str(request)]

    def get(self, job_id: str, owner: dict) -> dict:
        job = self.jobs.get(job_id)
        if job is None or not _same_owner(job.get("owner", {}), owner):
            raise ValueError("找不到当前会话的下载任务")
        return job

    def latest(self, owner: dict) -> dict | None:
        return max((j for j in self.jobs.values() if _same_owner(j.get("owner", {}), owner)),
                   key=lambda j: j["updated_at"], default=None)

    def start(self, *, album_id: str, query: str, save_dir: Path, owner: dict, timeout: int = 300) -> dict:
        def matches(job):
            return (_same_owner(job["owner"], owner)
                    and (album_id == job["album_id"] if album_id else
                         bool(query) and query.casefold() == job["query"].casefold()))

        # Prefer an already running job over older failures for the same input.
        for job in self.jobs.values():
            if job["status"] in ACTIVE and matches(job):
                return job
        for job in sorted(self.jobs.values(), key=lambda j: j["updated_at"], reverse=True):
            if job["status"] in RETRYABLE and matches(job):
                # A repeated request after CDN failures resumes the same
                # manifest instead of redownloading the complete album.
                return self.resume(job, timeout=timeout)
        job_id = uuid.uuid4().hex[:16]
        job = {
            "version": 1, "job_id": job_id, "album_id": album_id, "query": query,
            "owner": owner, "output_dir": str(save_dir.resolve() / ".jmcomic-jobs" / job_id / "files"),
            "status": "queued", "files": 0, "expected": 0, "chapters": [], "pages": [],
            "metadata_complete": False, "errors": [], "error": "", "timeout": timeout,
            "created_at": time.time(), "updated_at": time.time(), "attempt": 0,
            "worker_pid": None, "archive": "", "archive_sha256": "", "candidates": [],
            "stage": "queued", "source": "",
        }
        self.jobs[job_id] = job
        self._launch(job)
        return job

    def resume(self, job: dict, *, timeout: int | None = None) -> dict:
        if job["status"] in ACTIVE:
            return job
        if job["status"] == "succeeded":
            # Explicit resume also repairs an archive removed/modified after
            # completion, reusing page hashes instead of trusting stale state.
            job["status"] = "unknown"
        if job["status"] not in RETRYABLE:
            raise ValueError("当前任务不能恢复")
        if timeout is not None:
            job["timeout"] = timeout
        job.update(status="queued", stage="queued", errors=[], error="", archive="", archive_sha256="")
        self._launch(job)
        return job

    def _launch(self, job: dict):
        job["attempt"] += 1
        self.stops.pop(job["job_id"], None)
        self._save(job)
        future = asyncio.create_task(self._supervise(job), name=f"jmcomic-{job['job_id']}")
        self.runs[job["job_id"]] = future
        future.add_done_callback(lambda done: self.runs.pop(job["job_id"], None)
                                 if self.runs.get(job["job_id"]) is done else None)

    async def wait(self, job: dict, seconds: float | None = None):
        future = self.runs.get(job["job_id"])
        if future is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(future), seconds)
        except asyncio.TimeoutError:
            pass  # The bounded worker remains supervised after a short status poll.

    async def cancel(self, job: dict):
        if job["status"] in ACTIVE:
            self.stops[job["job_id"]] = "cancelled"
            job["status"] = "cancelling"
            self._save(job)
            await self.wait(job)

    async def _kill(self, proc: subprocess.Popen):
        if proc.poll() is not None:
            return
        if os.name == "nt":
            # A Windows virtualenv Python may be a launcher with another Python
            # beneath it. Killing only the launcher leaves the download running.
            try:
                await asyncio.to_thread(subprocess.run, ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        creationflags=subprocess.CREATE_NO_WINDOW, timeout=8)
            except subprocess.TimeoutExpired:
                logger.warning("终止下载进程树超时: %s", proc.pid)
        else:
            proc.kill()
        if proc.poll() is None:
            proc.kill()
        await asyncio.to_thread(proc.wait, timeout=5)

    def _progress(self, job: dict, path: Path):
        if not path.is_file():
            return
        progress = read_json(path)
        if progress.get("attempt") != job["attempt"]:
            return
        for key in ("album_id", "title", "expected", "chapters", "metadata_complete", "pages", "candidates", "errors",
                    "stage", "source"):
            if key in progress:
                job[key] = progress[key]
        job["files"] = sum(p.get("status") == "saved" for p in job["pages"])

    async def _supervise(self, job: dict):
        job_id = job["job_id"]
        directory = self.store / job_id
        progress = directory / f"progress-{job['attempt']}.json"
        request = directory / f"request-{job['attempt']}.json"
        proc = None
        log = None
        packing = None
        deadline = time.monotonic() + job["timeout"]

        def checkpoint():
            if job_id in self.stops:
                raise InterruptedError("已取消")
            if time.monotonic() >= deadline:
                raise TimeoutError("下载超过总时限，可恢复原任务补缺页")

        try:
            if job_id in self.stops:
                job.update(status="cancelled", error="已取消")
                return
            atomic_json(request, {**job, "progress_path": str(progress)})
            Path(job["output_dir"]).mkdir(parents=True, exist_ok=True)
            log = (directory / "worker.log").open("ab")
            proc = subprocess.Popen(self.command(request), cwd=PROJECT_ROOT, stdin=subprocess.PIPE,
                                    stdout=log, stderr=log,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.processes[job_id] = proc
            job.update(status="running", stage="starting", worker_pid=proc.pid)
            self._save(job)
            while proc.poll() is None:
                self._progress(job, progress)
                if job_id in self.stops or time.monotonic() >= deadline:
                    reason = self.stops.get(job_id, "timed_out")
                    await self._kill(proc)
                    self._progress(job, progress)
                    job.update(status=reason, error="已取消" if reason == "cancelled" else "下载超过总时限，可恢复原任务补缺页")
                    return
                self._save(job)
                await asyncio.sleep(0.25)
            self._progress(job, progress)
            if job_id in self.stops:
                job.update(status="cancelled", error="已取消")
                return
            if proc.returncode != 0:
                job.update(status="partial" if job["files"] else "failed",
                           error="；".join(job["errors"])[-1500:] or "下载工作进程异常退出，见 worker.log")
                return
            job.update(status="verifying", stage="verifying")
            self._save(job)
            # Hashing, decoding and packing may be slow and must not block the
            # event loop or stop cancellation/status calls reaching the worker.
            packing = asyncio.create_task(asyncio.to_thread(self._package, job, checkpoint))
            archive, archive_hash = await asyncio.shield(packing)
            checkpoint()
            if job_id in self.stops:
                job.update(status="cancelled", error="已取消", archive="", archive_sha256="")
                return
            job.update(status="succeeded", stage="complete", error="", archive=str(archive),
                       archive_sha256=archive_hash)
        except asyncio.CancelledError:
            self.stops[job_id] = "cancelled"
            if proc is not None:
                await self._kill(proc)
            if packing is not None:
                try:
                    await asyncio.shield(packing)
                except (InterruptedError, TimeoutError):
                    pass
            job.update(status="unknown", error="监督任务中断，可恢复原任务", archive="", archive_sha256="")
            raise
        except (TimeoutError, InterruptedError) as exc:
            if proc is not None:
                await self._kill(proc)
            job.update(status="cancelled" if job_id in self.stops else "timed_out", error=str(exc))
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                await self._kill(proc)
            job.update(status="partial" if job["files"] else "failed", error=str(exc)[:1500])
            logger.warning("下载任务 %s 失败: %s", job_id, exc)
        finally:
            if proc is not None and proc.stdin:
                proc.stdin.close()
            if log:
                log.close()
            job["worker_pid"] = None
            self.processes.pop(job_id, None)
            self._save(job)

    @staticmethod
    def _package(job: dict, checkpoint=None):
        check = checkpoint or (lambda: None)
        pages = job["pages"]
        chapters = job["chapters"]
        if not job.get("metadata_complete") or not chapters:
            raise ValueError("章节或页数元数据不完整，禁止报告成功")
        if not pages or job["expected"] != len(pages) or sum(c["expected"] for c in chapters) != len(pages):
            raise ValueError("逐页清单缺页或重复")
        keys = [(p["chapter_id"], p["index"]) for p in pages]
        expected_keys = [(c["id"], n) for c in chapters for n in range(1, c["expected"] + 1)]
        if (len(set(keys)) != len(keys) or set(keys) != set(expected_keys)
                or len({c["id"] for c in chapters}) != len(chapters)):
            raise ValueError("逐页清单缺页或重复")
        if not re.fullmatch(r"[0-9]{1,20}", str(job["album_id"])):
            raise ValueError("资源ID无效")
        root = Path(job["output_dir"]).resolve()
        paths = []
        for page in pages:
            check()
            path = (root / page["path"]).resolve()
            if not path.is_relative_to(root) or path in paths:
                raise ValueError("图片路径越界或重复")
            record = image_record(path)
            check()
            if page.get("status") != "saved" or any(record[k] != page.get(k) for k in record):
                raise ValueError(f"图片校验失败: {path.name}")
            paths.append(path)
        archive = root / f"album-{job['album_id']}.zip"
        temporary = archive.with_suffix(".zip.tmp")
        try:
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_STORED) as bundle:
                for path, page in zip(paths, pages, strict=True):
                    check()
                    bundle.write(path, path.relative_to(root).as_posix())
            with zipfile.ZipFile(temporary) as bundle:
                for info, page in zip(bundle.infolist(), pages, strict=True):
                    check()
                    if hashlib.sha256(bundle.read(info)).hexdigest() != page["sha256"]:
                        raise ValueError("打包校验失败")
            check()
            os.replace(temporary, archive)
        finally:
            temporary.unlink(missing_ok=True)
        return archive, file_hash(archive)

    def payload(self, job: dict) -> dict:
        status = job["status"]
        result = {
            "job_id": job["job_id"], "task_id": job["job_id"], "status": status,
            "success": True if status == "succeeded" else False if status in {"failed", "partial"} else None,
            "album_id": job["album_id"], "title": job.get("title", ""),
            "files": job["files"], "expected": job["expected"], "attempt": job["attempt"],
            "worker_pid": job["worker_pid"], "updated_at": job["updated_at"],
            "stage": job.get("stage", status), "source": job.get("source", ""),
            "metadata_complete": bool(job.get("metadata_complete")),
            "failed_pages": [{"chapter_id": p["chapter_id"], "index": p["index"], "error": p.get("error", "")}
                             for p in job["pages"] if p.get("status") != "saved"],
            "manifest": str(self.store / job["job_id"] / "manifest.json"), "error": job["error"],
            "archive": job["archive"] if status == "succeeded" else "", "candidates": job["candidates"],
            "delivery_status": "not_sent",
        }
        if status == "succeeded":
            result["next_action"] = "下载和打包已校验完整。需要发送时，调用 send_platform_file(source=local, file_path=archive)。发送成功前不要声称已发送。"
        elif status in ACTIVE:
            result["next_action"] = "任务仍在执行；请用 action=status 和 job_id 查询，不要重复下载、声称完成或发出与执行相矛盾的回复。"
        elif status in RETRYABLE:
            result["next_action"] = "先用 action=resume 和 job_id 复用已校验图片补缺页。持续失败时，将 diagnostic 交给 mcp_dsh_execute。"
            result["diagnostic"] = {
                "tool": "mcp_dsh_execute",
                "arguments": {
                    "working_dir": str(PROJECT_ROOT), "timeout": 120,
                    "task": f"诊断下载任务 {job['job_id']}。先只读检查 manifest: {result['manifest']} 和同目录 worker.log，"
                            "区分网络/CDN、元数据和依赖异常。不要重新创建下载任务、安装升级依赖或宣告下载成功；"
                            "恢复需通过 jmcomic_download(action=resume, job_id=原任务ID)，最后由下载器逐页校验。",
                },
            }
        return result

    def busy_for(self, target, kind="private", platform="") -> bool:
        return any(j["status"] in ACTIVE and j["owner"].get("target") == str(target)
                   and j["owner"].get("kind") == kind
                   and (kind == "private" or j["owner"].get("platform") == platform)
                   for j in self.jobs.values())

    def delivery_error(self, path: Path, owner: dict) -> str:
        path = path.resolve()
        for job in self.jobs.values():
            if not path.is_relative_to(Path(job["output_dir"]).resolve()):
                continue
            if not _same_owner(job["owner"], owner):
                return "下载文件属于其他会话"
            if job["status"] != "succeeded":
                return f"下载任务 {job['job_id']} 尚未完整校验（{job['status']}），禁止发送"
            if str(path) != job["archive"]:
                return "请发送下载器校验并生成的整本 ZIP"
            if file_hash(path) != job["archive_sha256"]:
                return "下载包已被修改，请恢复任务重新校验"
            return ""
        if ".jmcomic-jobs" in path.parts:
            return "找不到这份下载包对应的完整性清单，禁止发送"
        return ""


_manager: JmcomicJobs | None = None


def get_jmcomic_jobs() -> JmcomicJobs:
    global _manager
    if _manager is None:
        _manager = JmcomicJobs()
    return _manager


def download_busy(target, kind="private", platform="") -> bool:
    # Proactive polling does not create a task store or import the downloader.
    return _manager is not None and _manager.busy_for(target, kind, platform)

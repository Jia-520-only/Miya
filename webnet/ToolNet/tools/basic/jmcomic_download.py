"""JMComic public tool boundary; network work belongs to supervised processes."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import sys

from core.jmcomic_jobs import DOWNLOAD_ROOT, PROJECT_ROOT, get_jmcomic_jobs, owner_scope
from webnet.ToolNet.base import BaseTool, ToolContext


def _check_download(result):
    album, downloader = result
    photos = downloader.download_success_dict.get(album, {})
    if getattr(downloader, "download_failed_image", []) or getattr(downloader, "download_failed_photo", []):
        raise RuntimeError("部分图片或章节下载失败")
    paths = set()
    for photo, images in photos.items():
        if not len(photo) or len(images) != len(photo):
            raise RuntimeError(f"章节 {photo.id} 图片不完整")
        for filepath, _image in images:
            path = Path(filepath).resolve()
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError(f"图片未成功保存: {path.name}")
            paths.add(path)
    if not paths:
        raise RuntimeError("没有成功下载任何图片，站点可能返回了空章节")
    expected = int(getattr(album, "page_count", 0) or 0)
    if len(photos) != len(album) or len(paths) < expected:
        raise RuntimeError(f"图片不完整: 已保存 {len(paths)} 张，站点标记 {expected} 页")
    return album, paths


def _run_sync(func, *args, **kwargs):
    return asyncio.to_thread(func, *args, **kwargs)


class JmcomicDownloadTool(BaseTool):
    @property
    def config(self) -> dict:
        return {
            "name": "jmcomic_download",
            "description": (
                "禁漫搜索与整本下载。默认由专用下载器执行，不要委托 DSH 重复下载。"
                "action=download 创建任务；status 查询进度；cancel 取消；resume 复用已校验图片补缺页。"
                "默认等待最终结果，wait=false 可先返回任务ID。下载校验成功后返回 ZIP，"
                "需要发送时再调用 send_platform_file。持续失败才把 diagnostic 交给 DSH。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["download", "status", "cancel", "resume"],
                               "description": "默认 download"},
                    "job_id": {"type": "string", "description": "status/cancel/resume 的原任务ID；status 留空查询本会话最近任务"},
                    "task_id": {"type": "string", "description": "job_id 的兼容别名"},
                    "album_id": {"type": "string", "description": "资源数字ID；与 query 至少提供一项，优先使用 album_id"},
                    "query": {"type": "string", "description": "搜索关键词，下载第一项并列出其他候选"},
                    "save_dir": {"type": "string", "description": "保存根目录，默认 data/downloads/jmcomic；每个任务使用独立子目录"},
                    "wait": {"type": "boolean", "description": "是否等待完成，默认 true；status 时最多等5秒再返回进度"},
                    "timeout": {"type": "integer", "minimum": 30, "maximum": 1800,
                                "description": "download/resume 本次执行总时限（含域名探测和重试）；download 默认300秒，resume 默认沿用原任务"},
                },
                "required": [],
            },
        }

    async def execute(self, args: dict, context: ToolContext) -> str:
        def encode(value):
            return json.dumps(value, ensure_ascii=False)

        try:
            action = str(args.get("action") or "download").strip().lower()
            if action not in {"download", "status", "cancel", "resume"}:
                raise ValueError(f"不支持的操作: {action}")
            injected = sys.modules.get("jmcomic")
            if injected is not None and not getattr(injected, "__file__", None):
                return await self._legacy_execute(args, action)
            owner = owner_scope(context)
            if not owner["target"] and not owner["session_id"]:
                raise ValueError("缺少用户或会话信息，无法关联下载任务")
            jobs = get_jmcomic_jobs()
            job_id = str(args.get("job_id") or args.get("task_id") or "").strip()
            wait = args.get("wait", True)
            if isinstance(wait, str):
                wait = wait.lower() not in {"false", "0", "no"}
            if action == "status":
                job = jobs.get(job_id, owner) if job_id else jobs.latest(owner)
                if job is None:
                    return encode({"status": "unknown", "success": None, "message": "当前会话没有下载任务"})
                if wait:
                    await jobs.wait(job, 5)
                return encode(jobs.payload(job))
            if action == "cancel":
                job = jobs.get(job_id, owner)
                await jobs.cancel(job)
                return encode(jobs.payload(job))
            if importlib.util.find_spec("jmcomic") is None:
                raise ValueError("未安装 jmcomic，请在项目虚拟环境安装 jmcomic")
            timeout = None
            if action == "download" or "timeout" in args:
                timeout = int(args.get("timeout", 300))
                if not 30 <= timeout <= 1800:
                    raise ValueError("timeout 必须在30到1800秒之间")
            if action == "resume":
                job = jobs.get(job_id, owner)
                jobs.resume(job, timeout=timeout)
            else:
                aid = str(args.get("album_id") or "").strip()
                query = str(args.get("query") or "").strip()
                if not aid and not query:
                    raise ValueError("请提供 album_id 或 query")
                if aid and not re.fullmatch(r"[0-9]{1,20}", aid):
                    raise ValueError("album_id 必须是数字ID")
                save_dir = Path(str(args.get("save_dir") or DOWNLOAD_ROOT)).expanduser()
                if not save_dir.is_absolute():
                    save_dir = PROJECT_ROOT / save_dir
                job = jobs.start(album_id=aid, query=query, save_dir=save_dir, owner=owner, timeout=timeout)
            if wait:
                try:
                    await jobs.wait(job)
                except asyncio.CancelledError:
                    await jobs.cancel(job)
                    raise
            return encode(jobs.payload(job))
        except (ValueError, TypeError, OSError) as exc:
            return encode({"status": "failed", "success": False, "error": str(exc)})

    async def _legacy_execute(self, args: dict, action: str) -> str:
        if action != "download":
            return f"❌ mock jmcomic 不支持操作: {action}"
        jmcomic = sys.modules["jmcomic"]
        album_id = str(args.get("album_id") or "").strip()
        query = str(args.get("query") or "").strip()
        save_dir = str(args.get("save_dir") or "").strip()
        if not album_id and not query:
            return "❌ 请提供 album_id 或 query"
        base = Path(save_dir) if save_dir else DOWNLOAD_ROOT
        if not base.is_absolute():
            base = PROJECT_ROOT / base

        def work(aid: str) -> str:
            base.mkdir(parents=True, exist_ok=True)
            errors, candidates = [], []
            try:
                domains = jmcomic.JmModuleConfig.get_html_domain_all()[:4]
            except Exception:
                domains = ["18comic.vip", "18comic.org", "jm365.work"]
            for impl, domain in [("api", None), *(("html", d) for d in domains)]:
                try:
                    option = jmcomic.JmOption.construct({
                        "dir_rule": {"base_dir": str(base), "rule": "Bd_Pname"},
                        "client": {"impl": impl, "cache": True, "retry_times": 1,
                                   "postman": {"meta_data": {"timeout": 12}},
                                   **({"domain": [domain]} if domain else {})},
                    })
                    if not aid:
                        rows = list(option.build_jm_client().search_site(query, page=1).iter_id_title())[:8]
                        if not rows:
                            raise RuntimeError(f"未找到与「{query}」相关的本子")
                        aid = str(rows[0][0])
                        candidates = [f"{a} | {str(t)[:40]}" for a, t in rows[1:]]
                    for attempt in range(2 if impl == "html" else 1):
                        try:
                            album, images = _check_download(option.download_album(aid))
                            break
                        except Exception:
                            if attempt == (1 if impl == "html" else 0):
                                raise
                    output = Path(os.path.commonpath([str(path.parent) for path in images]))
                    lines = [f"✅ 本子下载完成\n📁 目录: {output}\n🖼 图片数: {len(images)}\n📖 ID: {aid}"]
                    if candidates:
                        lines.append("\n其他候选 (可用 album_id 继续下载):")
                        lines.extend(f" - {candidate}" for candidate in candidates[:5])
                    return "\n".join(lines)
                except Exception as exc:
                    errors.append(f"{impl}:{domain or ''}: {str(exc)[:120]}")
            return "❌ 下载失败: " + "；".join(errors)

        return await _run_sync(work, album_id)


def get_jmcomic_download_tool():
    return JmcomicDownloadTool()

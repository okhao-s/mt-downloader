from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse
from uuid import uuid4

import requests
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from urllib3.exceptions import InsecureRequestWarning

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
 format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("mt")

from core import (
    aggressive_hls_download,
    build_headers,
    build_proxies,
    choose_stream_url,
    detect_platform,
    discover_stream,
    route_proxy_for_url,
    download_with_ytdlp,
    ffmpeg_download,
    is_m3u8_url,
    load_config,
    normalize_filename,
    rewrite_m3u8_manifest,
    save_config,
    should_hint_bilibili_cookies,
    strip_site_name_suffixes,
    _resolve_trawl_values,
)
from wecom import WeComClient, WeComCrypto, build_passive_text_reply, is_wecom_send_ready, is_wecom_callback_ready

app = FastAPI(title="M3U8 Downloader")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])
BASE_DIR = Path(__file__).parent
APP_VERSION = os.getenv("APP_VERSION", "dev").strip() or "dev"
APP_COMMIT = os.getenv("APP_COMMIT", "").strip()
if not APP_COMMIT:
    try:
        APP_COMMIT = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=str(BASE_DIR), text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        APP_COMMIT = "unknown"
def _compute_static_asset_version() -> str:
    # 静态资源版本 = commit + 关键文件内容哈希:本地构建不传 --build-arg 时,旧的恒定值
    # 会让 ?v= 永不变化,反代/浏览器缓存可能一直服务旧 JS(旧版 saveConfig 正好有点保存无反应的 bug)
    import hashlib
    digest = hashlib.sha256()
    for rel in ("static/app.js", "static/style.css", "static/hls.min.js", "templates/index.html"):
        try:
            digest.update((BASE_DIR / rel).read_bytes())
        except Exception:
            pass
    return f"{APP_COMMIT[:8] or 'dev'}-{digest.hexdigest()[:10]}"


STATIC_ASSET_VERSION = _compute_static_asset_version()
DOWNLOAD_DIR = Path("/downloads")
DATA_DIR = Path("/app/data")
COOKIES_DIR = DATA_DIR / "cookies"
TWITTER_COOKIES_PATH = COOKIES_DIR / "twitter.cookies.txt"
YOUTUBE_COOKIES_PATH = COOKIES_DIR / "youtube.cookies.txt"
BILIBILI_COOKIES_PATH = COOKIES_DIR / "bilibili.cookies.txt"
DOUYIN_COOKIES_PATH = COOKIES_DIR / "douyin.cookies.txt"
DOUYIN_FRESH_COOKIES_PATH = COOKIES_DIR / "douyin.fresh.cookies.txt"
INTERNAL_BASE_URL = os.getenv("INTERNAL_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
MT_API_TOKEN = os.getenv("MT_API_TOKEN", "").strip()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_DIR.mkdir(parents=True, exist_ok=True)
PICTURE_ROOT_DIR = DOWNLOAD_DIR / "photo"
PICTURE_ROOT_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

jobs: list[dict] = []
jobs_lock = threading.Lock()
# 文件名分配占位：create_download_job 里 allocate_output_name 与 add_job 不在同一把
# 锁内，两个并发同标题请求会拿到同名互相覆盖。这里在分配时占位（keyed by
# (resolved_dir, name)），add_job 后释放，避免竞态。download_images 运行时逐片直写
# 磁盘且无 add_job，不占位（磁盘 iterdir 已覆盖同名检测）。
_reserved_output_names: set[tuple[str, str]] = set()
ACTIVE_JOB_STATUSES = {"queued", "downloading"}
MAX_CONCURRENT_DOWNLOADS = 3
download_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_DOWNLOADS, thread_name_prefix="mt-download")
PARSE_EXECUTOR_WORKERS = max(2, int(os.getenv("PARSE_EXECUTOR_WORKERS", "4")))
MEDIA_EXECUTOR_WORKERS = max(4, int(os.getenv("MEDIA_EXECUTOR_WORKERS", "12")))
parse_executor = ThreadPoolExecutor(max_workers=PARSE_EXECUTOR_WORKERS, thread_name_prefix="mt-parse")
media_executor = ThreadPoolExecutor(max_workers=MEDIA_EXECUTOR_WORKERS, thread_name_prefix="mt-media")
CONFIG_KEEP_SENTINEL = "__KEEP__"
WECOM_TITLE_MAX_LEN = 80
WECOM_FILE_MAX_LEN = 100
WECOM_STATUS_MAX_LEN = 120
WECOM_ERROR_MAX_LEN = 180
WECOM_URL_MAX_LEN = 96
WECOM_MESSAGE_MAX_LEN = 420


def clean_wecom_text(value: str | None) -> str:
    text = str(value or "")
    text = text.replace("\u200b", " ").replace("\xa0", " ")
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def truncate_wecom_text(value: str | None, limit: int, *, ellipsis: str = "…") -> str:
    text = clean_wecom_text(value)
    if not text or limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= len(ellipsis):
        return ellipsis[:limit]
    return text[: limit - len(ellipsis)].rstrip() + ellipsis


def shorten_wecom_url(url: str | None, limit: int = WECOM_URL_MAX_LEN) -> str:
    text = clean_wecom_text(url)
    if not text:
        return ""
    if len(text) <= limit:
        return text
    head = max(12, limit // 2 - 2)
    tail = max(12, limit - head - 1)
    if head + tail + 1 > limit:
        tail = max(1, limit - head - 1)
    return f"{text[:head].rstrip()}…{text[-tail:].lstrip()}"


def format_wecom_field(label: str, value: str | None, limit: int) -> str | None:
    text = truncate_wecom_text(value, limit)
    if not text:
        return None
    return f"{label}：{text}"


def compact_wecom_message(lines: list[str], max_len: int = WECOM_MESSAGE_MAX_LEN) -> str:
    filtered = [clean_wecom_text(line) for line in lines if clean_wecom_text(line)]
    if not filtered:
        return ""
    message = "\n".join(filtered)
    if len(message) <= max_len:
        return message
    compacted = []
    for line in filtered:
        if line.startswith("来源："):
            compacted.append(format_wecom_field("来源", line.split("：", 1)[1], 72) or "")
        elif line.startswith("原因："):
            compacted.append(format_wecom_field("原因", line.split("：", 1)[1], 120) or "")
        elif line.startswith("状态："):
            compacted.append(format_wecom_field("状态", line.split("：", 1)[1], 80) or "")
        else:
            compacted.append(line)
    compacted = [line for line in compacted if line]
    message = "\n".join(compacted)
    if len(message) <= max_len:
        return message
    for drop_prefix in ("来源：", "状态："):
        trimmed = [line for line in compacted if not line.startswith(drop_prefix)]
        candidate = "\n".join(trimmed)
        if candidate and len(candidate) <= max_len:
            return candidate
    return truncate_wecom_text(message, max_len)


def mask_secret(value: str | None, keep: int = 3) -> str:
    raw = str(value or "")
    if not raw:
        return ""
    if len(raw) <= keep * 2:
        return "*" * len(raw)
    return f"{raw[:keep]}***{raw[-keep:]}"


def is_wecom_ready(cfg: dict) -> bool:
    # 已拆分：请使用 is_wecom_send_ready / is_wecom_callback_ready。
    # 保留此函数仅为短期兼容。
    return is_wecom_callback_ready(cfg)


def get_wecom_crypto(cfg: dict) -> WeComCrypto:
    if not is_wecom_callback_ready(cfg):
        raise ValueError("企业微信回调未配置完整（需要 token + encoding_aes_key）")
    return WeComCrypto(
        token=str(cfg.get("wecom_token") or ""),
        encoding_aes_key=str(cfg.get("wecom_encoding_aes_key") or ""),
        corp_id=str(cfg.get("wecom_corp_id") or ""),
    )


def get_wecom_client(cfg: dict, *, api_base_url: str | None = None) -> WeComClient:
    if not is_wecom_send_ready(cfg):
        raise ValueError("企业微信发送未配置完整（需要 corp_id、agent_id、secret）")
    return WeComClient(
        corp_id=str(cfg.get("wecom_corp_id") or ""),
        agent_id=str(cfg.get("wecom_agent_id") or "0"),
        secret=str(cfg.get("wecom_secret") or ""),
        api_base_url=api_base_url,
    )


def send_wecom_job_notification(job: dict, kind: str, to_user: str, content: str) -> dict:
    return send_wecom_text(to_user, content)


def send_wecom_text(to_user: str, content: str) -> dict:
    target_user = str(to_user or "").strip()
    cfg = load_config()
    client = get_wecom_client(cfg)
    result = client.send_text(target_user, content)
    logger.info(f"[wecom] send_text ok: to={target_user} msgid={result.get('msgid')}")
    return result


def trigger_wecom_notification_async(kind: str, job: dict | None = None, job_id: str | None = None):
    active_job_id = str(job_id or (job or {}).get("id") or "").strip()
    if not active_job_id or kind not in {"started", "done", "failed"}:
        return

    def worker():
        snapshot = get_job_snapshot(active_job_id) or dict(job or {})
        if not snapshot:
            return
        if kind == "started":
            notify_wecom_job_started(snapshot)
        elif kind == "done":
            notify_wecom_job_done(snapshot)
        else:
            notify_wecom_job_failed(snapshot)

    threading.Thread(target=worker, name=f"wecom-notify-{kind}-{active_job_id[:6]}", daemon=True).start()


def send_wecom_text_async(to_user: str, content: str):
    def worker():
        try:
            send_wecom_text(to_user, content)
        except Exception as exc:
            logger.error(f"[wecom] send_text failed: to={to_user} error={exc}")

    threading.Thread(target=worker, name=f"wecom-msg-{uuid4().hex[:6]}", daemon=True).start()


def build_wecom_prefix(platform: str | None) -> str:
    return f"[{prettify_platform(platform)}]"


def prettify_platform(platform: str | None) -> str:
    mapping = {
        "douyin": "Douyin",
        "youtube": "YouTube",
        "bilibili": "Bilibili",
        "x": "X/Twitter",
        "generic": "通用链接",
    }
    key = str(platform or "generic").strip().lower()
    return mapping.get(key, key or "通用链接")


def resolve_job_display_name(job: dict | None = None, platform: str | None = None, fallback: str | None = None) -> str:
    candidates = []
    if job:
        candidates.extend([
            job.get("title"),
            job.get("output"),
            job.get("source_url"),
        ])
    if fallback:
        candidates.append(fallback)
    for candidate in candidates:
        value = clean_wecom_text(candidate)
        if value:
            return value
    pretty = prettify_platform(platform or (job or {}).get("platform"))
    return f"{pretty} 任务"


def build_wecom_passive_ack(url: str, platform: str) -> str:
    prefix = build_wecom_prefix(platform)
    return f"{prefix} 收到任务，正在创建任务，请稍等。"


def enrich_config_view(cfg: dict) -> dict:
    cfg = dict(cfg or {})
    cfg.setdefault("xck", cfg.get("twitter_cookies_path") or str(TWITTER_COOKIES_PATH))
    cfg.setdefault("youtubeck", cfg.get("youtube_cookies_path") or str(YOUTUBE_COOKIES_PATH))
    cfg.setdefault("bilibilick", cfg.get("bilibili_cookies_path") or str(BILIBILI_COOKIES_PATH))
    cfg.setdefault("douyinck", cfg.get("douyin_cookies_path") or str(DOUYIN_COOKIES_PATH))
    cfg["twitter_cookies_path"] = cfg.get("xck") or str(TWITTER_COOKIES_PATH)
    cfg["youtube_cookies_path"] = cfg.get("youtubeck") or str(YOUTUBE_COOKIES_PATH)
    cfg["bilibili_cookies_path"] = cfg.get("bilibilick") or str(BILIBILI_COOKIES_PATH)
    cfg["douyin_cookies_path"] = cfg.get("douyinck") or str(DOUYIN_COOKIES_PATH)
    cfg["xck_exists"] = Path(str(cfg.get("xck") or TWITTER_COOKIES_PATH)).exists()
    cfg["youtubeck_exists"] = Path(str(cfg.get("youtubeck") or YOUTUBE_COOKIES_PATH)).exists()
    cfg["bilibilick_exists"] = Path(str(cfg.get("bilibilick") or BILIBILI_COOKIES_PATH)).exists()
    cfg["douyinck_exists"] = Path(str(cfg.get("douyinck") or DOUYIN_COOKIES_PATH)).exists()
    cfg["twitter_cookies_exists"] = cfg["xck_exists"]
    cfg["youtube_cookies_exists"] = cfg["youtubeck_exists"]
    cfg["bilibili_cookies_exists"] = cfg["bilibilick_exists"]
    cfg["douyin_cookies_exists"] = cfg["douyinck_exists"]
    cfg["wecom_ready"] = is_wecom_ready(cfg)
    cfg["wecom_secret_masked"] = mask_secret(cfg.get("wecom_secret"))
    cfg["wecom_token_masked"] = mask_secret(cfg.get("wecom_token"))
    cfg["wecom_encoding_aes_key_masked"] = mask_secret(cfg.get("wecom_encoding_aes_key"), keep=4)
    # trawl（原 FlareSolverr 跳盾）：读新键，缺失回退旧键，再回退环境变量；
    # 写时新旧键并存，这里同步回填两套，兼容旧前端读 flaresolverr_*
    trawl_enabled, trawl_url, trawl_timeout = _resolve_trawl_values(cfg, default_url="http://trawl:8191")
    cfg["trawl_enabled"] = trawl_enabled
    cfg["trawl_url"] = trawl_url
    cfg["trawl_timeout"] = trawl_timeout
    cfg["flaresolverr_enabled"] = trawl_enabled
    cfg["flaresolverr_url"] = trawl_url
    cfg["flaresolverr_timeout"] = trawl_timeout
    return cfg


async def save_uploaded_cookie_file(file: UploadFile, target_path: Path, config_key: str, exists_key: str) -> dict:
    filename = (file.filename or "").lower()
    if not filename.endswith(".txt"):
        raise HTTPException(status_code=400, detail="只收浏览器导出的 cookies.txt")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="cookies 文件是空的")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(content)

    cfg = load_config()
    cfg[config_key] = str(target_path)
    save_config(cfg)

    return {
        "ok": True,
        "path": str(target_path),
        "size": len(content),
        exists_key: True,
    }


def build_wecom_job_status_feedback(job: dict, kind: str) -> str:
    prefix = build_wecom_prefix(job.get("platform"))
    title = clean_wecom_text(job.get("title"))
    output = clean_wecom_text(job.get("output"))
    display_name = resolve_job_display_name(job)
    status_line = {
        "started": "开始下载",
        "done": "下载完成",
        "failed": "下载失败",
    }.get(kind, "任务状态更新")
    lines = [f"{prefix} {status_line}"]
    if title and output and title != output:
        lines.append(format_wecom_field("标题", title, WECOM_TITLE_MAX_LEN) or "")
        lines.append(format_wecom_field("文件", output, WECOM_FILE_MAX_LEN) or "")
    else:
        lines.append(format_wecom_field("文件", display_name, WECOM_FILE_MAX_LEN) or f"文件：{prettify_platform(job.get('platform'))} 任务")
    if job.get("id"):
        lines.append(f"任务ID：{job.get('id')}")
    if kind == "started":
        status_text = clean_wecom_text(job.get("status_text"))
        if status_text:
            lines.append(format_wecom_field("状态", status_text, WECOM_STATUS_MAX_LEN) or "状态：任务已进入下载阶段")
        else:
            lines.append("状态：任务已进入下载阶段")
    elif kind == "failed":
        error = clean_wecom_text(job.get("error") or job.get("status_text") or "未知原因")
        lines.append(format_wecom_field("原因", error, WECOM_ERROR_MAX_LEN) or "原因：未知原因")
    source = shorten_wecom_url(job.get("source_url"))
    if source and kind == "failed" and not output:
        lines.append(f"来源：{source}")
    return compact_wecom_message(lines)


def build_wecom_job_started_feedback(job: dict) -> str:
    return build_wecom_job_status_feedback(job, "started")


def build_wecom_job_done_feedback(job: dict) -> str:
    return build_wecom_job_status_feedback(job, "done")


def build_wecom_job_failed_feedback(job: dict) -> str:
    return build_wecom_job_status_feedback(job, "failed")


def claim_wecom_notification(job_id: str | None, kind: str) -> dict | None:
    if not job_id:
        return None
    flag_key = f"wecom_{kind}_notified"
    inflight_key = f"wecom_{kind}_notifying"
    with jobs_lock:
        for job in jobs:
            if job.get("id") != job_id:
                continue
            if is_job_hidden(job):
                return None
            if job.get(flag_key) or job.get(inflight_key):
                return None
            job[inflight_key] = True
            job.setdefault("updated_at", iso_now())
            return job.copy()
    return None


def finish_wecom_notification(job_id: str | None, kind: str, success: bool):
    if not job_id:
        return
    flag_key = f"wecom_{kind}_notified"
    at_key = f"wecom_{kind}_notified_at"
    inflight_key = f"wecom_{kind}_notifying"
    with jobs_lock:
        for job in jobs:
            if job.get("id") != job_id:
                continue
            job[inflight_key] = False
            if success:
                job[flag_key] = True
                job[at_key] = iso_now()
                job["updated_at"] = iso_now()
            return


def get_job_snapshot(job_id: str | None) -> dict | None:
    if not job_id:
        return None
    with jobs_lock:
        for job in jobs:
            if job.get("id") == job_id:
                return job.copy()
    return None


def _post_job_callback(job_id: str, snapshot: dict) -> None:
    # 回调内容全从 snapshot（发送前拷贝）取，避免任务 dict 在发送途中被其他线程改写。
    url = str(snapshot.get("callback_url") or "").strip()
    token = str(snapshot.get("callback_token") or "").strip()
    body = {
        "job_id": str(snapshot.get("id") or ""),
        "status": str(snapshot.get("status") or ""),
        "progress": int(snapshot.get("progress") or 0),
        "title": str(snapshot.get("title") or ""),
        "output": str(snapshot.get("output") or ""),
        "error": str(snapshot.get("error") or ""),
        "finished_at": str(snapshot.get("finished_at") or ""),
        # 自动/手动重试会新建 job：带上重试关系，影匣才能把本地旧 job 的记录重绑到新 job，
        # 否则旧 job 永远停在 retried、新 job 的终态回调找不到本地行。
        "retry_of": str(snapshot.get("retry_of") or ""),
        "retried_by": str(snapshot.get("retried_by") or ""),
    }
    headers = {"X-MT-Callback-Token": token}
    try:
        requests.post(url, json=body, headers=headers, timeout=5)
    except Exception as exc:
        # 回调失败静默忽略：不阻塞下载主流程，也不重试。
        logger.debug(f"[callback] post failed job_id={job_id} error={exc}")


CALLBACK_MIN_INTERVAL = 5.0   # 同一任务两次回调的最小间隔（秒）


def trigger_callback_async(snapshot: dict) -> None:
    """后台发送状态回调；结束后若期间又有待发状态（pending）则补发一次，保证终态不丢。"""
    job_id = str(snapshot.get("id") or "").strip()

    def worker() -> None:
        pending_snapshot: dict | None = snapshot
        sent_status = ""
        while pending_snapshot is not None:
            _post_job_callback(job_id, pending_snapshot)
            sent_status = str(pending_snapshot.get("status") or "")
            pending_snapshot = None
            with jobs_lock:
                job = next((j for j in jobs if j.get("id") == job_id), None)
                if not job:
                    return
                job["callback_inflight"] = False
                if not job.get("callback_pending"):
                    continue
                job["callback_pending"] = False
                pend_status = str(job.get("callback_pending_status") or "")
                job["callback_pending_status"] = ""
                waited = time.monotonic() - float(job.get("callback_last_sent_at") or 0.0)
                # 纯进度更新在节流窗口内直接丢弃：5 秒后还会有新的进度；而终态（done/failed）
                # 一定以「状态变化」的形式再触发一次，所以丢进度不会丢结果。
                status_moved = bool(pend_status) and pend_status != sent_status
                if not status_moved and waited < CALLBACK_MIN_INTERVAL:
                    continue
                job["callback_inflight"] = True
                job["callback_last_sent_at"] = time.monotonic()
                job["callback_last_progress"] = int(job.get("progress") or 0)
                pending_snapshot = job.copy()

    threading.Thread(target=worker, name=f"job-callback-{job_id[:6]}", daemon=True).start()


def should_notify_wecom(job: dict | None, kind: str) -> bool:
    if not job or is_job_hidden(job):
        return False
    if not str(job.get("wecom_to_user") or "").strip():
        return False
    status = str(job.get("status") or "").strip().lower()
    if kind == "started":
        return status == "downloading" and not job.get("wecom_started_notified")
    if kind == "done":
        return status == "done" and not job.get("wecom_done_notified")
    if kind == "failed":
        return status == "failed" and not job.get("wecom_failed_notified")
    return False


def notify_wecom_job_status(job: dict, kind: str, feedback_builder):
    job_id = str(job.get("id") or "").strip()
    snapshot = get_job_snapshot(job_id) or job.copy()
    if not should_notify_wecom(snapshot, kind):
        return
    claimed_job = claim_wecom_notification(job_id, kind)
    if not claimed_job:
        return
    to_user = str(claimed_job.get("wecom_to_user") or "").strip()
    if not to_user:
        finish_wecom_notification(job_id, kind, success=False)
        return
    try:
        send_wecom_job_notification(claimed_job.copy(), kind, to_user, feedback_builder(claimed_job.copy()))
    except Exception as exc:
        logger.error(f"[wecom] job_{kind} notify failed: job_id={job_id} to={to_user} error={exc}")
        finish_wecom_notification(job_id, kind, success=False)
        return
    finish_wecom_notification(job_id, kind, success=True)


def notify_wecom_job_started(job: dict):
    notify_wecom_job_status(job, "started", build_wecom_job_started_feedback)


def notify_wecom_job_done(job: dict):
    notify_wecom_job_status(job, "done", build_wecom_job_done_feedback)


def notify_wecom_job_failed(job: dict):
    notify_wecom_job_status(job, "failed", build_wecom_job_failed_feedback)


def create_wecom_download_jobs(url: str, from_user: str) -> list[dict]:
    platform = get_platform(url)
    cfg = load_config()
    proxy = resolve_request_proxy(url, None, cfg)

    # 企业微信入口没有“选择第几个视频”的交互，X/Twitter 单帖多视频时默认全部接单。
    # 否则旧逻辑只会创建一个任务，导致 4 视频帖子只下载 1 个。
    if platform == "x":
        cookies_path = resolve_site_cookies_path(url, cfg)
        info = discover_stream(url, None, None, proxy, None, None, cookies_path)
        media_entries = info.get("media_entries") or []
        jobs_created: list[dict] = []
        if media_entries:
            raw_title = info.get("title") or f"x-video-{uuid4().hex[:8]}"
            # 把 author 拼到 title 前面
            author = info.get("author")
            if author and author not in raw_title:
                base_title = f"{author} - {raw_title}"
            else:
                base_title = raw_title
            for media_index, media_entry in enumerate(media_entries):
                best_stream = media_entry.get("best_stream_url") or choose_stream_url(media_entry)
                if not best_stream:
                    continue
                entry_streams = media_entry.get("streams") or []
                best_index = next((i for i, stream in enumerate(entry_streams) if stream == best_stream), 0)
                payload = DownloadPayload(
                    url=url,
                    output=base_title,
                    stream_url=best_stream,
                    stream_index=best_index,
                    media_index=media_index,
                    wecom_to_user=from_user,
                )
                jobs_created.append(create_download_job(payload))
            if jobs_created:
                return jobs_created

    payload = DownloadPayload(url=url, wecom_to_user=from_user)
    return [create_download_job(payload)]


def handle_wecom_download_message(msg: dict):
    from_user = str(msg.get("FromUserName") or "").strip()
    content = str(msg.get("Content") or "").strip()
    if not from_user:
        return
    url = normalize_input_url(content)
    if not url or not re.search(r"https?://", url, re.IGNORECASE):
        send_wecom_text_async(from_user, "没识别到可下载链接。直接发文本链接就行，我会自动接单。")
        return
    platform = get_platform(url)
    try:
        jobs_created = create_wecom_download_jobs(url, from_user)
        if len(jobs_created) > 1:
            send_wecom_text_async(from_user, f"{build_wecom_prefix(platform)} 已识别到 {len(jobs_created)} 个视频，已全部创建下载任务。")
    except Exception as exc:
        send_wecom_text_async(from_user, f"{build_wecom_prefix(platform)} 任务创建失败：{exc}")


def iso_now() -> str:
    return datetime.utcnow().isoformat() + "Z"


# ── 任务持久化（/app/data/jobs.db，SQLite）────────────────────────────
# jobs 以前只在进程内存，容器重建就清空历史。现在每条任务按行 upsert：
#   - add_job / 终态 / 删除 / 手动改元数据 立即落盘；
#   - downloading 的进度/状态文案按 JOBS_PERSIST_MIN_INTERVAL 节流（默认 2s），
#     避免直链下载每个 256KB chunk 都写一次 SQLite；
#   - 进程重启后 active 任务没有 worker 接着跑，统一标记 failed 并提示重试。
# MT_JOBS_DB="" 可关闭持久化（pytest conftest 用），路径可用 MT_JOBS_DB 覆盖。
JOBS_PERSIST_MIN_INTERVAL = max(0.0, float(os.getenv("JOBS_PERSIST_MIN_INTERVAL", "2.0")))
_jobs_persist_last_at: dict[str, float] = {}
_jobs_persist_dirty_ids: set[str] = set()
_jobs_persist_warn_at = 0.0


def _jobs_store_path() -> Path | None:
    raw = os.getenv("MT_JOBS_DB")
    if raw is not None:
        value = raw.strip()
        if value.lower() in {"", "0", "off", "false", "none", "disabled"}:
            return None
        return Path(value)
    return DATA_DIR / "jobs.db"


def _warn_jobs_persist(message: str, exc: Exception) -> None:
    global _jobs_persist_warn_at
    now = time.monotonic()
    if now - _jobs_persist_warn_at >= 60:
        _jobs_persist_warn_at = now
        logger.warning("[persist] %s：%s", message, exc)


def _jobs_store_connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            created_at TEXT,
            updated_at TEXT
        )"""
    )
    if path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return conn


def _persist_job_locked(job: dict) -> None:
    """调用方必须已持有 jobs_lock。单条 upsert；失败只告警不打断下载/接口。"""
    path = _jobs_store_path()
    if path is None or not isinstance(job, dict):
        return
    job_id = str(job.get("id") or "").strip()
    if not job_id:
        return
    try:
        data = json.dumps(job, ensure_ascii=False, separators=(",", ":"), default=str)
        conn = _jobs_store_connect(path)
        try:
            with conn:
                conn.execute(
                    """INSERT INTO jobs (id, data, created_at, updated_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                           data = excluded.data,
                           created_at = excluded.created_at,
                           updated_at = excluded.updated_at""",
                    (job_id, data, str(job.get("created_at") or ""), str(job.get("updated_at") or "")),
                )
        finally:
            conn.close()
        _jobs_persist_last_at[job_id] = time.monotonic()
        _jobs_persist_dirty_ids.discard(job_id)
    except Exception as exc:
        _warn_jobs_persist("保存任务失败", exc)


def _persist_delete_ids_locked(job_ids) -> None:
    """调用方必须已持有 jobs_lock。批量删除持久化行；空集合直接跳过。"""
    path = _jobs_store_path()
    ids = [str(job_id) for job_id in (job_ids or []) if str(job_id or "").strip()]
    if path is None or not ids:
        return
    try:
        conn = _jobs_store_connect(path)
        try:
            with conn:
                conn.executemany("DELETE FROM jobs WHERE id = ?", [(job_id,) for job_id in ids])
        finally:
            conn.close()
        for job_id in ids:
            _jobs_persist_last_at.pop(job_id, None)
            _jobs_persist_dirty_ids.discard(job_id)
    except Exception as exc:
        _warn_jobs_persist("删除任务记录失败", exc)


_JOBS_PERSIST_FORCE_KEYS = {
    "output", "saved_files", "image_count", "title", "download_dir", "error",
    "started_at", "finished_at", "retry_of", "retried_by", "deleted", "deleted_at",
    "retry_scheduled", "cancel_requested",
}


def _maybe_persist_updated_job_locked(job: dict, previous_status: str, updates: dict) -> None:
    """调用方必须已持有 jobs_lock。状态变化/终态/关键字段立即落盘，进度节流。"""
    if _jobs_store_path() is None:
        return
    job_id = str(job.get("id") or "").strip()
    if not job_id:
        return
    current_status = str(job.get("status") or "").strip().lower()
    force = (
        previous_status != current_status
        or current_status in {"done", "failed", "cancelled", "retried"}
        or any(key in updates for key in _JOBS_PERSIST_FORCE_KEYS)
    )
    if not force:
        last_at = _jobs_persist_last_at.get(job_id, 0.0)
        if time.monotonic() - last_at < JOBS_PERSIST_MIN_INTERVAL:
            _jobs_persist_dirty_ids.add(job_id)
            return
    _persist_job_locked(job)


def flush_persisted_jobs() -> int:
    """把节流窗口内还没落盘的任务补写一次（退出时调用）。"""
    if _jobs_store_path() is None:
        return 0
    with jobs_lock:
        if not _jobs_persist_dirty_ids:
            return 0
        dirty_ids = set(_jobs_persist_dirty_ids)
        pending = [job.copy() for job in jobs if str(job.get("id") or "") in dirty_ids]
        for job in pending:
            _persist_job_locked(job)
        _jobs_persist_dirty_ids.difference_update(dirty_ids)
        return len(pending)


def load_persisted_jobs() -> int:
    """启动时从 SQLite 恢复任务列表。损坏/旧 schema 一律容错不阻塞启动。"""
    path = _jobs_store_path()
    if path is None:
        return 0
    with jobs_lock:
        _jobs_persist_last_at.clear()
        _jobs_persist_dirty_ids.clear()
    if not path.exists():
        return 0
    try:
        conn = _jobs_store_connect(path)
        try:
            rows = conn.execute("SELECT data FROM jobs ORDER BY created_at ASC, id ASC").fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("[persist] 读取任务数据库失败，按空列表启动：%s", exc)
        return 0

    loaded: list[dict] = []
    for (raw,) in rows:
        try:
            job = json.loads(raw)
        except Exception:
            logger.warning("[persist] 跳过一条无法解析的任务记录")
            continue
        if isinstance(job, dict) and str(job.get("id") or "").strip():
            loaded.append(job)
        else:
            logger.warning("[persist] 跳过一条缺少 id 的任务记录")

    now = iso_now()
    interrupted = 0
    dirty_jobs: list[dict] = []
    with jobs_lock:
        jobs[:] = loaded
        for job in jobs:
            changed = False
            status = str(job.get("status") or "").strip().lower()
            if status in ACTIVE_JOB_STATUSES:
                # 重启后没有对应 worker 继续执行；保持 queued/downloading 会让影匣与面板
                # 永远以为任务还在跑，统一转 failed 并允许手动重试。
                job["status"] = "failed"
                job["status_text"] = "服务重启，任务已中断，请重试"
                if not str(job.get("error") or "").strip():
                    job["error"] = "服务重启，任务已中断，请重试"
                job["finished_at"] = job.get("finished_at") or now
                job["updated_at"] = now
                job["retry_scheduled"] = False
                job["cancel_requested"] = False
                interrupted += 1
                changed = True
            elif job.get("retry_scheduled"):
                # 自动重试线程随进程结束，不能让它一直卡在「将在 Ns 后自动重试…」
                job["retry_scheduled"] = False
                if status == "failed":
                    job["status_text"] = "下载失败（服务重启，自动重试已中断）"
                job["updated_at"] = now
                changed = True
            for field in ("callback_inflight", "callback_pending"):
                if job.get(field):
                    job[field] = False
                    changed = True
            if job.get("callback_pending_status"):
                job["callback_pending_status"] = ""
                changed = True
            for field in ("wecom_started_notifying", "wecom_done_notifying", "wecom_failed_notifying"):
                if job.get(field):
                    job[field] = False
                    changed = True
            if changed:
                dirty_jobs.append(job.copy())
        for job in dirty_jobs:
            _persist_job_locked(job)
    if interrupted:
        logger.warning("[persist] 已恢复 %d 条任务记录，其中 %d 条进行中任务标记为失败（等待重试）", len(loaded), interrupted)
    elif loaded:
        logger.info("[persist] 已恢复 %d 条任务记录", len(loaded))
    return len(loaded)


def add_job(job: dict):
    with jobs_lock:
        jobs.append(job)
        _persist_job_locked(job)
        # 释放 allocate_output_name 的占位（job 已进入列表，名字由 jobs 自身去重）
        output = str(job.get("output") or "").strip()
        if output:
            target_dir = Path(str(job.get("download_dir") or DOWNLOAD_DIR)).resolve()
            _reserved_output_names.discard((str(target_dir), output))
        # 历史裁剪不能只靠访问 /api/jobs 才触发（纯 lookup 场景内存只增不减）
        _maybe_trim_history()


def is_job_hidden(job: dict) -> bool:
    return bool(job.get("deleted"))


def update_job(job_id: str, **updates):
    notify_jobs: list[tuple[str, dict]] = []
    callback_snapshots: list[dict] = []
    with jobs_lock:
        for job in jobs:
            if job.get("id") == job_id:
                previous_status = str(job.get("status") or "").strip().lower()
                updates.setdefault("updated_at", iso_now())
                job.update(updates)
                current_status = str(job.get("status") or "").strip().lower()
                status_changed = current_status != previous_status
                if status_changed and job.get("wecom_to_user"):
                    if current_status == "downloading" and not job.get("wecom_started_notified"):
                        notify_jobs.append(("started", job.copy()))
                    elif current_status == "done" and not job.get("wecom_done_notified"):
                        notify_jobs.append(("done", job.copy()))
                    elif current_status == "failed" and not job.get("wecom_failed_notified"):
                        notify_jobs.append(("failed", job.copy()))
                # 状态回调：只认 http/https，防 file:// 等协议被 SSRF 利用；URL 空则整体跳过
                callback_url = str(job.get("callback_url") or "").strip()
                if callback_url.lower().startswith(("http://", "https://")):
                    should_callback = status_changed
                    if not status_changed:
                        progress = int(job.get("progress") or 0)
                        last_progress = job.get("callback_last_progress")
                        last_progress = int(last_progress) if last_progress is not None else None
                        last_sent_at = float(job.get("callback_last_sent_at") or 0.0)
                        # 进度节流：≥5 个百分点且距上次 ≥5s 才发
                        if last_progress is None or (progress - last_progress >= 5 and time.monotonic() - last_sent_at >= 5):
                            should_callback = True
                    if should_callback and not job.get("callback_inflight"):
                        job["callback_inflight"] = True
                        job["callback_pending"] = False
                        # 记录本次“已发”基线，供后续进度节流比较
                        job["callback_last_progress"] = int(job.get("progress") or 0)
                        job["callback_last_sent_at"] = time.monotonic()
                        callback_snapshots.append(job.copy())
                    elif should_callback:
                        # 已有回调在飞：先标记 pending（带状态），当前回调结束后补发
                        job["callback_pending"] = True
                        job["callback_pending_status"] = current_status
                _maybe_persist_updated_job_locked(job, previous_status, updates)
                result = job
                break
        else:
            return None
        # 历史裁剪触发点：任务状态每次推进都可能新增终态记录，节流裁剪避免纯 lookup 场景内存只增不减
        _maybe_trim_history()
    for kind, notify_job in notify_jobs:
        trigger_wecom_notification_async(kind, job=notify_job)
    for snapshot in callback_snapshots:
        trigger_callback_async(snapshot)
    return result


def _trim_jobs_history(limit: int | None = None) -> None:
    """把历史裁剪从 O(n²) 改成 O(n)：一次遍历重建列表，保留活跃任务与最近的非活跃任务。

    只裁剪终态（done/failed/cancelled），queued/downloading 活跃任务全保留，
    retried/隐藏（deleted）任务不参与裁剪，避免误删。调用方必须已持有 jobs_lock。
    """
    max_jobs = limit if limit is not None else int(os.getenv("MAX_JOBS_HISTORY", "5000"))
    if len(jobs) <= max_jobs:
        return
    active_ids = {job.get("id") for job in jobs if job.get("status") in ACTIVE_JOB_STATUSES}
    if len(active_ids) >= len(jobs):
        return  # 全是活跃任务，跳过清理（避免死循环）
    # 按创建时间从最老开始，标记最老的终态任务直到总量 ≤ 阈值
    sorted_jobs = sorted(jobs, key=lambda j: j.get("created_at") or "")
    to_delete = set()
    for job in sorted_jobs:
        if job.get("id") in active_ids:
            continue
        if job.get("status") in {"done", "failed", "cancelled"}:
            to_delete.add(job.get("id"))
        if len(jobs) - len(to_delete) <= max_jobs:
            break
    if not to_delete:
        return
    jobs[:] = [job for job in jobs if job.get("id") not in to_delete]
    _persist_delete_ids_locked(to_delete)


# 裁剪节流：add_job/update_job 高频触发，每 N 次才真正检查一次，
# 避免只靠访问 /api/jobs 才裁剪时，纯 lookup/回调场景内存只增不减。
_TRIM_EVERY = 64
_trim_counter = 0


def _maybe_trim_history() -> None:
    global _trim_counter
    _trim_counter += 1
    if _trim_counter % _TRIM_EVERY != 0:
        return
    _trim_jobs_history()


def list_recent_jobs(limit: int = 50):
    with jobs_lock:
        # 自动清理过旧的任务记录，防止内存泄漏（O(n)）
        _trim_jobs_history()
        visible_jobs = [job for job in jobs if not is_job_hidden(job)]
        # 活跃任务（queued/downloading）全量返回：批量推送 >limit 时最老的活跃 job
        # 若被截断，影匣会拿不到它的 id 而误判 unknown → 重复下载。非活跃只回最近 limit 条。
        active_jobs = [job for job in visible_jobs if job.get("status") in ACTIVE_JOB_STATUSES]
        inactive_jobs = [job for job in visible_jobs if job.get("status") not in ACTIVE_JOB_STATUSES]
        result = active_jobs + list(reversed(inactive_jobs[-limit:]))
        # 整体保持“最新在前”的原有顺序
        result.sort(key=lambda j: j.get("created_at") or "", reverse=True)
        # 对外一律剥敏感/大字段：/api/jobs 不再泄漏 callback_token/proxy/request_payload/wecom_to_user
        return [job_public_view_full(j) for j in result]


# ── 历史分页 / 汇总（修复「下载记录只显示 50 条」）──────────────────
# GET /api/jobs 仍回 list_recent_jobs(50)（活跃全量 + 最近 50 条非活跃），
# 外部调用方（影匣等）依赖这个形状与语义；这里另开 /history、/summary 供前端翻页与准确计数。
HISTORY_SAFE_FIELDS = (
    "id", "status", "progress", "status_text", "output", "source_url",
    "error", "retry_count", "created_at", "updated_at", "started_at", "finished_at",
)
VALID_HISTORY_FILTERS = {"all", "active", "failed", "done", "cancelled", "retried"}


def job_public_view(job: dict) -> dict:
    # 只放安全展示字段，绝不带 request_payload / callback_* / proxy / wecom_to_user 等敏感或大字段
    return {key: job.get(key) for key in HISTORY_SAFE_FIELDS}


# /api/jobs 与 /api/download 的对外字段：比历史分页（HISTORY_SAFE_FIELDS）多保留
# 前端/影匣实际使用的字段。影匣轮询 /api/jobs 需要 image_count/saved_files/status_text
# 驱动图片任务进度；lookup 需要 title/retry_of/retried_by；前端需要 download_dir 展示归档位置。
JOB_PUBLIC_FIELDS = (
    "id", "status", "progress", "status_text", "output", "source_url", "title",
    "download_dir", "image_count", "saved_files", "error", "retry_count",
    "created_at", "updated_at", "started_at", "finished_at", "retry_of", "retried_by",
    "media_type", "stream_index",
)


def job_public_view_full(job: dict) -> dict:
    """/api/jobs、/api/download 对外视图：保留展示+影匣所需字段，剔除 callback_token/proxy/request_payload 等。"""
    return {key: job.get(key) for key in JOB_PUBLIC_FIELDS}


def _job_recent_ts(job: dict) -> str:
    # 最近更新在前：updated_at → finished_at → started_at → created_at 回退，ISO 字符串可直接比较
    return str(
        job.get("updated_at")
        or job.get("finished_at")
        or job.get("started_at")
        or job.get("created_at")
        or ""
    )


def sort_jobs_by_recent(job_list: list[dict]) -> list[dict]:
    # 先按 id 稳定排序，再按时间戳降序（Timsort 稳定）：同时间戳用 id 确定性排序，避免翻页抖动
    by_id = sorted(job_list, key=lambda j: str(j.get("id") or ""))
    return sorted(by_id, key=_job_recent_ts, reverse=True)


def build_job_counts(job_list: list[dict]) -> dict:
    counts = {
        "all": 0, "active": 0, "downloading": 0, "queued": 0,
        "failed": 0, "done": 0, "cancelled": 0, "retried": 0,
    }
    for job in job_list:
        status = str(job.get("status") or "").strip().lower()
        counts["all"] += 1
        if status in ACTIVE_JOB_STATUSES:
            counts["active"] += 1
        if status == "downloading":
            counts["downloading"] += 1
        elif status == "queued":
            counts["queued"] += 1
        elif status == "failed":
            counts["failed"] += 1
        elif status == "done":
            counts["done"] += 1
        elif status == "cancelled":
            counts["cancelled"] += 1
        elif status == "retried":
            counts["retried"] += 1
    return counts


def list_jobs_history(filter: str = "all", offset: int = 0, limit: int = 50) -> dict:
    offset = max(0, int(offset or 0))
    limit = max(1, min(200, int(limit if limit is not None else 50)))
    with jobs_lock:
        visible_jobs = [job for job in jobs if not is_job_hidden(job)]
    counts = build_job_counts(visible_jobs)
    if filter == "active":
        filtered = [j for j in visible_jobs if j.get("status") in ACTIVE_JOB_STATUSES]
    elif filter in {"failed", "done", "cancelled", "retried"}:
        filtered = [j for j in visible_jobs if j.get("status") == filter]
    else:
        filtered = visible_jobs
    total = len(filtered)
    page = sort_jobs_by_recent(filtered)[offset:offset + limit]
    return {
        "jobs": [job_public_view(j) for j in page],
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < total,
        "counts": counts,
    }


def count_active_jobs() -> int:
    with jobs_lock:
        return sum(1 for job in jobs if not is_job_hidden(job) and job.get("status") == "downloading")


def count_queued_jobs() -> int:
    with jobs_lock:
        return sum(1 for job in jobs if not is_job_hidden(job) and job.get("status") == "queued")


def remove_job(job_id: str):
    with jobs_lock:
        for index, job in enumerate(jobs):
            if job.get("id") == job_id:
                removed = jobs.pop(index)
                _persist_delete_ids_locked([job_id])
                return removed
    return None


def clear_history_jobs() -> int:
    with jobs_lock:
        keep = []
        removed_ids = []
        for job in jobs:
            if not is_job_hidden(job) and job.get("status") in {"queued", "downloading"}:
                keep.append(job)
            else:
                removed_ids.append(str(job.get("id") or ""))
        removed = len(jobs) - len(keep)
        jobs[:] = keep
        _persist_delete_ids_locked(removed_ids)
        return removed


def get_download_dir() -> Path:
    return DOWNLOAD_DIR


def get_download_subdir(url: str | None = None, media_type: str | None = None,
                        subdir: str | None = None) -> Path:
    base_dir = get_download_dir()
    if media_type == "image":
        target = base_dir / "image"
    elif is_youtube_url(url):
        target = base_dir / "youtube"
    elif is_bilibili_url(url):
        target = base_dir / "bilibili"
    elif is_douyin_url(url):
        target = base_dir / "douyin"
    elif is_x_url(url):
        target = base_dir / "x"
    else:
        target = base_dir / "m3u8"
    # 归档子目录：复用图片那套清洗（斜杠换成下划线、去掉点位、按字节截断），
    # 天然挡掉 ../ 之类的路径穿越
    if subdir and str(subdir).strip():
        target = target / sanitize_video_subdir_name(subdir)
    target.mkdir(parents=True, exist_ok=True)
    return target


def normalize_image_download_url(url: str) -> str:
    value = str(url or "").strip()
    if not value:
        return value
    if "pbs.twimg.com/media/" not in value:
        return value
    base, _, query = value.partition('?')
    params = {}
    for part in query.split('&'):
        if '=' in part:
            k, v = part.split('=', 1)
            params[k] = v
    ext = params.get('format')
    if not ext:
        match = re.search(r'\.([a-zA-Z0-9]{3,5})$', urlparse(base).path or '')
        ext = match.group(1).lower() if match else 'jpg'
    return f"{base}?format={ext}&name=orig"


def infer_extension_from_url(url: str, default: str = ".jpg") -> str:
    value = str(url or "")
    parsed = urlparse(value)
    path = parsed.path or ""
    match = re.search(r'\.([A-Za-z0-9]{1,10})$', path)
    if match:
        return f".{match.group(1).lower()}"
    params = {}
    for part in (parsed.query or '').split('&'):
        if '=' in part:
            k, v = part.split('=', 1)
            params[k] = v
    fmt = str(params.get('format') or '').lower()
    if re.fullmatch(r'[a-z0-9]{1,10}', fmt):
        return f'.{fmt}'
    return default


def build_image_output_name(base_name: str, index: int, total: int, image_url: str, max_bytes: int = 150) -> str:
    ext = infer_extension_from_url(image_url, default='.jpg')
    suffix = f' - {index + 1}' if total > 1 else ''
    # 序号绝不能丢：normalize_filename 是从尾部截断的，长标题会把 " - N" 一起削掉，
    # 于是并发下载的多张图拿到同一个名字互相覆盖。先把 base_name 裁到剩余预算内。
    reserved = 5 + len(suffix.encode("utf-8")) + len(ext.encode("utf-8"))
    budget = max(1, max_bytes - reserved)
    base = str(base_name or "").strip() or "img"
    while base and len(base.encode("utf-8")) > budget:
        base = base[:-1]
    base = base.strip(" ._") or "img"
    return normalize_filename(f"{base}{suffix}{ext}", max_bytes=max_bytes)


def allocate_output_name(suggested_name: str, download_dir: Path | None = None, max_bytes: int = 150, reserve: bool = False) -> str:
    normalized = normalize_filename(suggested_name, max_bytes=max_bytes)
    candidate = Path(normalized)
    stem = candidate.stem or "output"
    suffix = candidate.suffix or ".mp4"
    target_dir = download_dir or DOWNLOAD_DIR
    target_resolved = target_dir.resolve()
    target_key = str(target_resolved)

    with jobs_lock:
        job_output_names = {
            str(job.get("output") or "").strip()
            for job in jobs
            if str(job.get("output") or "").strip()
            and Path(str(job.get("download_dir") or target_dir)).resolve() == target_resolved
        }

        taken_names = set(job_output_names)
        # 尚未 add_job 但已占位的名字也要避开（并发分配竞态）
        taken_names.update(name for key, name in _reserved_output_names if key == target_key)

        final_name = f"{stem}{suffix}"
        index = 1
        # 不再在 jobs_lock 内 iterdir 全目录（大下载目录会拖慢进度更新/列表查询）：
        # 只对候选文件名做 exists 检查；已占位/活跃 job 输出名仍由 taken_names 挡住，并发安全不变。
        while final_name in taken_names or (target_dir / final_name).exists():
            test_name = f"{stem} ({index}){suffix}"
            if len(test_name.encode("utf-8")) > max_bytes:
                reserved = 5 + len(f" ({index})")
                max_stem = max(1, max_bytes - len(suffix.encode("utf-8")) - reserved)
                short_stem = stem
                while short_stem and len(short_stem.encode("utf-8")) > max_stem:
                    short_stem = short_stem[:-1].rstrip(" ._")
                if not short_stem:
                    short_stem = "out"
                test_name = f"{short_stem} ({index}){suffix}"
            final_name = test_name
            index += 1

        if reserve:
            _reserved_output_names.add((target_key, final_name))
    return final_name


def release_output_name(name: str, download_dir: Path | None = None):
    """释放 allocate_output_name 的占位（未入 job 的分配在换名/异常时调用）。"""
    if not name:
        return
    target_dir = download_dir or DOWNLOAD_DIR
    with jobs_lock:
        _reserved_output_names.discard((str(target_dir.resolve()), name))


def build_suggested_output_name(display_title: str | None, fallback_prefix: str = "video") -> str:
    base_name = (display_title or "").strip() or f"{fallback_prefix}-{uuid4().hex[:8]}"
    return normalize_filename(base_name)


def sanitize_picture_subdir_name(name: str | None, max_bytes: int = 150) -> str:
    value = str(name or "").strip()
    value = re.sub(r"[\/]+", "_", value)
    value = re.sub(r"[^0-9A-Za-z一-鿿._ -]+", "_", value)
    value = re.sub(r"\s+", "_", value)
    value = re.sub(r"_+", "_", value).strip("._ ")
    while value and len(value.encode("utf-8")) > max_bytes:
        value = value[:-1].rstrip("._ ")
    return value or f"photo-{uuid4().hex[:8]}"


def resolve_picture_subdir_name(page_title: str | None, suggested_subdir: str | None, page_host: str | None = None) -> str:
    return page_title or suggested_subdir or page_host or "photo"


def sanitize_video_subdir_name(name: str | None, max_bytes: int = 150) -> str:
    """视频归档目录名：只挡路径穿越和非法字符，保留空格（图片那套会把空格变下划线）。"""
    value = str(name or "").strip()
    value = re.sub(r"[\\/]+", "_", value)
    value = re.sub(r'[<>:"|?*\x00-\x1f]+', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" ._")
    while value and len(value.encode("utf-8")) > max_bytes:
        value = value[:-1].rstrip(" ._")
    return value or f"video-{uuid4().hex[:8]}"


def get_picture_download_subdir(name: str | None) -> Path:
    target = PICTURE_ROOT_DIR / sanitize_picture_subdir_name(name)
    target.mkdir(parents=True, exist_ok=True)
    return target


def build_picture_base_name(page_title: str | None, page_host: str | None = None) -> str:
    candidate = str(page_title or "").strip() or str(page_host or "").strip() or f"picture-{uuid4().hex[:8]}"
    candidate = normalize_filename(candidate)
    candidate = Path(candidate).stem
    return candidate or f"picture-{uuid4().hex[:8]}"


def authorize_mt_request(request: Request):
    if not MT_API_TOKEN:
        return
    header_token = str(request.headers.get("x-mt-token") or "").strip()
    auth_header = str(request.headers.get("authorization") or "").strip()
    bearer_token = ""
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
    if header_token == MT_API_TOKEN or bearer_token == MT_API_TOKEN:
        return
    raise HTTPException(status_code=401, detail="mt token 无效")


def build_picture_request_payload(payload: PicturePushPayload) -> dict:
    return {
        "kind": "picture_push",
        "source": payload.source,
        "pageUrl": payload.pageUrl,
        "pageTitle": payload.pageTitle,
        "pageHost": payload.pageHost,
        "suggestedSubdir": payload.suggestedSubdir,
        "referer": payload.referer,
        "links": [item.model_dump() for item in payload.links],
    }


def create_picture_push_job(payload: PicturePushPayload, retry_of: str | None = None):
    page_url = normalize_input_url(payload.pageUrl)
    if not page_url:
        raise HTTPException(status_code=400, detail="请提供有效 pageUrl")

    image_urls: list[str] = []
    seen: set[str] = set()
    for item in payload.links:
        raw_url = normalize_image_download_url(str(item.url or "").strip())
        if not raw_url or raw_url in seen:
            continue
        seen.add(raw_url)
        image_urls.append(raw_url)
    if not image_urls:
        raise HTTPException(status_code=400, detail="links 里没有可下载图片")

    referer = str(payload.referer or page_url).strip() or page_url
    subdir_name = resolve_picture_subdir_name(payload.pageTitle, payload.suggestedSubdir, payload.pageHost)
    download_dir = get_picture_download_subdir(subdir_name)
    base_name = build_picture_base_name(payload.pageTitle, payload.pageHost)
    output_name = allocate_output_name(build_image_output_name(base_name, 0, len(image_urls), image_urls[0]), download_dir=download_dir, reserve=True)
    output_path = download_dir / output_name

    retry_count = 0
    if retry_of:
        with jobs_lock:
            source_job = next((item for item in jobs if item.get("id") == retry_of), None)
            retry_count = int(source_job.get("retry_count") or 0) + 1 if source_job else 1

    queued_ahead = count_queued_jobs()
    active_now = count_active_jobs()
    now = iso_now()
    sanitized_subdir = download_dir.name
    job = {
        "id": uuid4().hex[:10],
        "source_url": page_url,
        "stream_url": None,
        "stream_index": None,
        "media_index": None,
        "output": output_name,
        "download_dir": str(download_dir),
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "finished_at": None,
        "proxy": "",
        "status": "queued",
        "status_text": f"排队中 · 当前下载槽位 {active_now}/{MAX_CONCURRENT_DOWNLOADS}" + (f"，前面还有 {queued_ahead} 个任务" if queued_ahead else ""),
        "progress": 0,
        "title": payload.pageTitle or sanitized_subdir,
        "platform": "picture-push",
        "media_type": "image",
        "image_urls": image_urls,
        "image_count": len(image_urls),
        "saved_files": [],
        "output_base": base_name,
        "error": "",
        "retry_count": retry_count,
        "retry_of": retry_of or "",
        "retry_scheduled": False,
        "deleted": False,
        "deleted_at": None,
        "download_via": "image",
        "extractor": "plugin-picture-push",
        "request_payload": build_picture_request_payload(payload),
        "wecom_to_user": "",
        "wecom_started_notified": False,
        "wecom_started_notified_at": None,
        "wecom_started_notifying": False,
        "wecom_done_notified": False,
        "wecom_done_notified_at": None,
        "wecom_done_notifying": False,
        "wecom_failed_notified": False,
        "wecom_failed_notified_at": None,
        "wecom_failed_notifying": False,
        "picture_subdir": sanitized_subdir,
    }
    add_job(job)

    download_executor.submit(
        run_download_job,
        job["id"],
        page_url,
        output_path,
        True,
        None,
        referer,
        None,
        None,
        "image",
        page_url,
    )
    return job


async def run_in_executor(executor: ThreadPoolExecutor, func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    if kwargs:
        return await loop.run_in_executor(executor, lambda: func(*args, **kwargs))
    return await loop.run_in_executor(executor, func, *args)


def safe_requests_get(target: str, referer: str | None = None, user_agent: str | None = None, proxy: str | None = None, timeout: int | None = None, stream: bool = False, extra_headers: dict | None = None):
    if timeout is None:
        timeout = int(os.getenv("SAFE_REQUESTS_TIMEOUT", "60"))
    headers = build_headers(referer, user_agent)
    if extra_headers:
        headers.update(extra_headers)
    proxies = build_proxies(proxy)
    try:
        return requests.get(target, headers=headers, proxies=proxies, timeout=timeout, stream=stream)
    except requests.exceptions.SSLError:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", InsecureRequestWarning)
            return requests.get(target, headers=headers, proxies=proxies, timeout=timeout, verify=False, stream=stream)


def extract_first_url(text: str | None) -> str:
    value = str(text or '').strip()
    if not value:
        return ''
    match = re.search(r'https?://[^\s\u3000]+', value)
    if not match:
        return value
    candidate = match.group(0).strip().rstrip('，。；;,.!?！？”"”’\')）】>')
    return candidate


def normalize_input_url(text: str | None) -> str:
    candidate = extract_first_url(text).strip()
    if not candidate:
        return candidate
    if is_douyin_url(candidate) and "v.douyin.com/" in candidate:
        return candidate
    return candidate


def schedule_retry(job_id: str, delay_seconds: int):
    delay_seconds = max(1, int(delay_seconds or 0))

    def delayed_retry():
        time.sleep(delay_seconds)
        with jobs_lock:
            job = next((item for item in jobs if item.get("id") == job_id), None)
            if not job or job.get("status") != "failed":
                return
            job["retry_scheduled"] = False
        try:
            retry_job(job_id)
        except Exception:
            update_job(job_id, retry_scheduled=False)

    threading.Thread(target=delayed_retry, name=f"mt-retry-{job_id}", daemon=True).start()


def should_use_site_cookies(target_url: str | None, cookies_path: str | None) -> bool:
    return bool(cookies_path and Path(cookies_path).exists() and get_platform(target_url) in {"x", "youtube", "bilibili", "douyin"})


def resolve_request_proxy(url: str | None, requested_proxy: str | None = None, cfg: dict | None = None) -> str | None:
    active_cfg = cfg or load_config()
    configured_proxy = requested_proxy or active_cfg.get("default_proxy") or None
    return route_proxy_for_url(url, configured_proxy)


def resolve_download_mode(platform: str, stream_url: str | None, media_type: str = "video") -> str:
    if media_type == "image":
        return "image"
    # X/Twitter 多视频场景里，一旦前端/后端已经锁定了具体 stream_url，
    # 必须按这个流下载；否则走 yt-dlp 源链接会重新选择媒体，可能忽略用户选中的第 N 个视频。
    if platform == "x" and stream_url:
        return "hls" if is_m3u8_url(stream_url) else "direct"
    if platform in {"youtube", "bilibili", "x"}:
        return "ytdlp"
    if platform == "douyin":
        if stream_url and not is_m3u8_url(stream_url):
            return "direct"
        return "ytdlp"
    if stream_url and not is_m3u8_url(stream_url):
        return "direct"
    return "hls"


def build_preview_url(
    source_url: str,
    stream_url: str | None,
    referer: str | None = None,
    user_agent: str | None = None,
    proxy: str | None = None,
    stream_index: int | None = None,
) -> str:
    preview_url = f"{INTERNAL_BASE_URL}/api/preview.m3u8"
    if not stream_url:
        return preview_url

    preview_params = {"url": source_url, "stream_url": stream_url}
    if referer:
        preview_params["referer"] = referer
    if user_agent:
        preview_params["user_agent"] = user_agent
    if proxy:
        preview_params["proxy"] = proxy
    if stream_index is not None:
        preview_params["stream_index"] = str(stream_index)
    return requests.Request("GET", preview_url, params=preview_params).prepare().url


class ParsePayload(BaseModel):
    url: str
    referer: str | None = None
    user_agent: str | None = None
    proxy: str | None = None
    stream_url: str | None = None
    stream_index: int | None = None


class DownloadPayload(ParsePayload):
    output: str | None = None
    media_index: int | None = None
    wecom_to_user: str | None = None
    subdir: str | None = None      # 归档子目录（如 51吃瓜 的「每日大赛」），落在 m3u8/<subdir>/ 下
    # 状态回调：影匣（xc-saver）联动，下载进度/终态推送到这里
    callback_url: str | None = None
    callback_token: str | None = None
    dedupe: bool = False           # 同 URL 已有活跃任务时不重复建单


class BatchDownloadPayload(ParsePayload):
    """/api/download/all 的入参：解析后把全部流/图一起下（老接口，前端已不用）。"""

    output: str | None = None


class PicturePushLink(BaseModel):
    url: str
    source: str | None = None
    width: int | None = None
    height: int | None = None
    priority: int | None = None
    kind: str | None = None


class PicturePushPayload(BaseModel):
    source: str | None = None
    pageUrl: str
    pageTitle: str | None = None
    pageHost: str | None = None
    suggestedSubdir: str | None = None
    referer: str | None = None
    links: list[PicturePushLink]


class ConfigPayload(BaseModel):
    default_proxy: str | None = ""
    auto_retry_enabled: bool = False
    auto_retry_delay_seconds: int = 30
    auto_retry_max_attempts: int = 2
    xck: str | None = str(TWITTER_COOKIES_PATH)
    youtubeck: str | None = str(YOUTUBE_COOKIES_PATH)
    bilibilick: str | None = str(BILIBILI_COOKIES_PATH)
    douyinck: str | None = None  # 前端不发送该字段;None 时回退到已保存值,避免每次保存被重置为默认路径
    twitter_cookies_path: str | None = None
    youtube_cookies_path: str | None = None
    bilibili_cookies_path: str | None = None
    douyin_cookies_path: str | None = None
    wecom_enabled: bool = False
    wecom_corp_id: str | None = ""
    wecom_agent_id: str | None = ""
    wecom_secret: str | None = CONFIG_KEEP_SENTINEL
    wecom_token: str | None = CONFIG_KEEP_SENTINEL
    wecom_encoding_aes_key: str | None = CONFIG_KEEP_SENTINEL
    wecom_callback_url: str | None = ""
    # trawl（原 FlareSolverr 跳盾服务）
    trawl_enabled: bool | None = None
    trawl_url: str | None = None
    trawl_timeout: int | None = None
    # 旧名保留为可选输入，兼容旧前端/旧镜像仍发送 flaresolverr_*
    flaresolverr_enabled: bool | None = None
    flaresolverr_url: str | None = None
    flaresolverr_timeout: int | None = None


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    cfg = load_config()
    recent = list_recent_jobs(20)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "config": cfg,
            "jobs": recent,
            "asset_version": STATIC_ASSET_VERSION,
            "app_version": APP_VERSION,
            "app_commit": APP_COMMIT,
        },
    )


def get_platform(url: str | None) -> str:
    return detect_platform(url)


def is_x_url(url: str | None) -> bool:
    return get_platform(url) == "x"


def is_youtube_url(url: str | None) -> bool:
    return get_platform(url) == "youtube"


def is_bilibili_url(url: str | None) -> bool:
    return get_platform(url) == "bilibili"


def is_douyin_url(url: str | None) -> bool:
    return get_platform(url) == "douyin"


def resolve_site_cookies_path(url: str | None, cfg: dict) -> str | None:
    if is_x_url(url):
        return cfg.get('xck') or cfg.get('twitter_cookies_path') or str(TWITTER_COOKIES_PATH)
    if is_youtube_url(url):
        return cfg.get('youtubeck') or cfg.get('youtube_cookies_path') or str(YOUTUBE_COOKIES_PATH)
    if is_bilibili_url(url):
        return cfg.get('bilibilick') or cfg.get('bilibili_cookies_path') or str(BILIBILI_COOKIES_PATH)
    if is_douyin_url(url):
        configured = cfg.get('douyinck') or cfg.get('douyin_cookies_path') or str(DOUYIN_COOKIES_PATH)
        fresh_path = DOUYIN_FRESH_COOKIES_PATH
        configured_path = Path(str(configured))
        if fresh_path.exists():
            if not configured_path.exists():
                return str(fresh_path)
            try:
                if fresh_path.stat().st_mtime >= configured_path.stat().st_mtime:
                    return str(fresh_path)
            except Exception:
                return str(fresh_path)
        return str(configured_path)
    return cfg.get('xck') or cfg.get('twitter_cookies_path') or str(TWITTER_COOKIES_PATH)


@app.post("/api/parse")
async def parse_url(payload: ParsePayload):
    cfg = load_config()
    input_url = normalize_input_url(payload.url)
    proxy = resolve_request_proxy(input_url, payload.proxy, cfg)
    if not input_url:
        raise HTTPException(status_code=400, detail="请提供有效链接")
    cookies_path = resolve_site_cookies_path(input_url, cfg)
    info = await run_in_executor(
        parse_executor,
        discover_stream,
        input_url,
        payload.referer,
        payload.user_agent,
        proxy,
        payload.stream_url,
        payload.stream_index,
        cookies_path,
    )
    has_video = bool(info.get("resolved_url"))
    has_image = bool(info.get("images"))
    if not has_video and not has_image:
        detail = "未解析到可下载媒体"
        if info.get("errors"):
            detail = "解析失败：\n" + "\n".join(info["errors"][-2:])
            if get_platform(input_url) == "bilibili" and should_hint_bilibili_cookies(detail):
                detail += "\n建议：上传有效的 Bilibili cookies.txt 后重试（当前大概率被 412 风控拦了）"
        if get_platform(input_url) == "douyin" and "fresh cookies" in detail.lower():
            detail += "\n建议：重新在浏览器打开目标抖音链接，过完风控/验证码后，立刻导出最新 cookies.txt 覆盖 /app/data/cookies/douyin.fresh.cookies.txt 再重试"
        raise HTTPException(status_code=404, detail=detail)
    chosen_stream = choose_stream_url(info, payload.stream_url, payload.stream_index)
    preview_parts = [f"url={quote(input_url, safe='')}" ]
    if chosen_stream:
        preview_parts.append(f"stream_url={quote(chosen_stream, safe='')}")
    if payload.referer:
        preview_parts.append(f"referer={quote(payload.referer, safe='')}")
    if payload.user_agent:
        preview_parts.append(f"user_agent={quote(payload.user_agent, safe='')}")
    if proxy:
        preview_parts.append(f"proxy={quote(proxy, safe='')}")
    info["preview_url"] = "/api/preview.m3u8?" + "&".join(preview_parts) if chosen_stream else None
    info["stream_count"] = len(info.get("streams") or [])
    info["image_count"] = len(info.get("images") or [])
    # 和 create_download_job 保持一致，把 author 拼到 title 前面
    raw_title = info.get("title")
    author = info.get("author")
    if author and raw_title and author not in raw_title:
        info["title"] = f"{author} - {raw_title}"
    elif author and not raw_title:
        info["title"] = author

    fallback_prefix = get_platform(input_url) or "video"
    if info.get("media_type") == "image":
        fallback_prefix = f"{fallback_prefix}-image"
    info["suggested_output"] = build_suggested_output_name(info.get("title"), fallback_prefix=fallback_prefix)
    return info



def direct_download(
    target_url: str,
    output_path: Path,
    referer: str | None = None,
    user_agent: str | None = None,
    proxy: str | None = None,
    progress_callback=None,
    should_cancel=None,
):
    output_path.parent.mkdir(parents=True, exist_ok=True)
    effective_user_agent = user_agent
    effective_referer = referer
    platform = get_platform(target_url)
    if platform == "douyin":
        effective_user_agent = effective_user_agent or "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        effective_referer = effective_referer or "https://www.iesdouyin.com/"
    elif platform == "xchina":
        effective_referer = effective_referer or "https://www.xchina.co/"
    headers = build_headers(effective_referer, effective_user_agent)
    proxies = build_proxies(proxy)
    # 流式下载超时：默认 7200s，可通过环境变量覆盖
    _DIRECT_DOWNLOAD_TIMEOUT = int(os.getenv("DIRECT_DOWNLOAD_TIMEOUT", "7200"))
    # 断点续传：读超时/连接中断时带 Range 从已下字节继续，不再整任务报废
    _MAX_ATTEMPTS = int(os.getenv("DIRECT_DOWNLOAD_RETRIES", "5"))
    start_time = time.time()
    downloaded = 0
    total = 0
    last_exc: Exception | None = None
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        # 续传基准 = 落盘文件大小（不是内存计数）：断流时 urllib3 会把不满一个 chunk
        # 的已读数据整个丢弃（IncompleteRead），内存计数不可信，文件里有什么才是什么
        try:
            downloaded = output_path.stat().st_size if output_path.exists() else 0
        except OSError:
            downloaded = 0
        # 末次尝试绕过代理直连：代理链路对部分 CDN 不稳（如 ONE 影片直链走 clash 会 SSL 失败/慢速卡断），
        # 直连反而快；前几次仍按配置走代理（Cloudflare 盾站点必须代理）
        # 直连放在「倒数第二次」而不是最后一次：最后一次仍走代理兜底。
        # 某些站点（sehuatang 的附件）解析到 IPv6，容器没有 v6 路由 → 直连直接
        # Errno 101 Network unreachable，如果最后一次才直连就永远没有代理兜底，整任务失败。
        attempt_proxies = None if (proxies and attempt == _MAX_ATTEMPTS - 1) else proxies
        req_headers = dict(headers)
        if downloaded > 0:
            req_headers["Range"] = f"bytes={downloaded}-"
        try:
            with requests.get(target_url, headers=req_headers, proxies=attempt_proxies, timeout=(15, 90), stream=True) as resp:
                resp.raise_for_status()
                if downloaded > 0 and resp.status_code != 206:
                    # 服务器不支持 Range，只能从头来
                    downloaded = 0
                remaining = int(resp.headers.get('content-length') or 0)
                total = downloaded + remaining if (resp.status_code == 206 and remaining) else remaining
                mode = 'ab' if (downloaded > 0 and resp.status_code == 206) else 'wb'
                if mode == 'wb':
                    downloaded = 0
                with open(output_path, mode) as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 256):
                        if should_cancel and should_cancel():
                            raise RuntimeError('下载已取消')
                        if not chunk:
                            continue
                        # 每次读取前检查总超时
                        if time.time() - start_time > _DIRECT_DOWNLOAD_TIMEOUT:
                            raise RuntimeError(f"直链下载超时（>{_DIRECT_DOWNLOAD_TIMEOUT}s）")
                        f.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback:
                            percent = int(downloaded * 100 / total) if total > 0 else min(99, max(8, downloaded // (1024 * 1024)))
                            percent = max(8, min(99, percent))
                            mb = downloaded / 1024 / 1024
                            total_mb = total / 1024 / 1024 if total > 0 else None
                            status = f"已下载 {mb:.1f}MB"
                            if total_mb:
                                status += f" / {total_mb:.1f}MB"
                            if attempt > 1:
                                status += f"（第 {attempt} 次续传）"
                            progress_callback(percent, status)
            # 完整性校验：已知总大小但没下满 → 继续续传
            if total > 0 and downloaded < total:
                last_exc = RuntimeError(f"下载不完整（{downloaded}/{total} 字节）")
                logger.warning(f"[direct] 第 {attempt} 次下载不完整 {downloaded}/{total}，续传重试")
                continue
            if progress_callback:
                progress_callback(100, '下载完成')
            return
        except RuntimeError:
            raise  # 取消/总超时直接上抛，不续传
        except requests.RequestException as exc:
            last_exc = exc
            logger.warning(f"[direct] 第 {attempt} 次中断于 {downloaded} 字节：{exc}")
            if attempt < _MAX_ATTEMPTS:
                time.sleep(min(2 ** attempt, 10))
    raise RuntimeError(f"直链下载失败（{_MAX_ATTEMPTS} 次尝试，中断于 {downloaded / 1024 / 1024:.1f}MB）：{last_exc}")


def download_images(
    image_urls: list[str],
    output_dir: Path,
    base_name: str,
    referer: str | None = None,
    user_agent: str | None = None,
    proxy: str | None = None,
    progress_callback=None,
    should_cancel=None,
    max_workers: int | None = None,
) -> list[str]:
    """逐张抓图。**并发下载**：一张 300~500KB 的图单线程要 4 秒左右，
    51 张的套图串行就是 3 分半（用户体感「下载很慢」）。并发 4 路约快 3 倍，
    顺序仍按原图序回填，文件名不受影响。
    """
    total = len(image_urls)
    if total <= 0:
        raise RuntimeError('未解析到可下载图片')

    output_dir.mkdir(parents=True, exist_ok=True)
    workers = max_workers or int(os.environ.get("MT_IMAGE_CONCURRENCY", "4") or 4)
    workers = max(1, min(workers, total))
    names: list[str | None] = [None] * total
    done = [0]
    guard = threading.Lock()

    def one(index: int) -> None:
        if should_cancel and should_cancel():
            raise RuntimeError('下载已取消')
        image_url = normalize_image_download_url(image_urls[index])
        # reserve=True：并发 worker 在文件落盘前互相看不到对方的名字，不占位就会撞名互相覆盖
        output_name = allocate_output_name(
            build_image_output_name(base_name, index, total, image_url),
            download_dir=output_dir, reserve=True)
        # 落盘前就记录名字：任一张失败时能把本次（含失败 worker 的部分写入）全部清掉，
        # 而不是只删第一张；allocate_output_name 已避开目录里已存在的旧文件，不会误删旧文件。
        names[index] = output_name
        try:
            direct_download(
                image_url,
                output_dir / output_name,
                referer=referer,
                user_agent=user_agent,
                proxy=proxy,
                progress_callback=None,
                should_cancel=should_cancel,
            )
        finally:
            release_output_name(output_name, download_dir=output_dir)
        with guard:
            done[0] += 1
            if progress_callback:
                progress_callback(max(1, min(99, int(done[0] * 100 / total))),
                                  f'已下载图片 {done[0]}/{total}')

    if progress_callback:
        progress_callback(1, f'开始下载 {total} 张图片（{workers} 路并发）')

    def cleanup_downloaded():
        # 任一张失败时把本次已落盘（或部分写入）的图片全部清理，避免孤儿文件（P1-3）。
        # 只删本次分配的名字，绝不碰目录里已有的旧文件。
        for name in names:
            if not name:
                continue
            try:
                (output_dir / name).unlink(missing_ok=True)
            except Exception:
                pass

    try:
        if workers == 1:
            for i in range(total):
                one(i)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(one, i) for i in range(total)]
                for fut in futures:
                    fut.result()      # 任一张彻底失败就整体报错（和原来串行的语义一致）
    except Exception:
        cleanup_downloaded()
        raise
    if progress_callback:
        progress_callback(100, '图片下载完成')
    return [n for n in names if n]

def _cleanup_ytdlp_residuals(output_path: Path) -> None:
    """清理 yt-dlp 失败/取消残留的分片文件。

    yt-dlp 分离音视频时会把 `-o name` 写成 `name.f137.mp4`、`name.f140.m4a`（下载中是
    `name.f137.mp4.part` 等），非 force_mp4 时则写 `name.mp4.part`。旧的按
    `str(output_path)+".part"` 去删永远命中不到。这里用「限定目标目录 + 前缀精确匹配 +
    后缀白名单」只删本任务派生的残留，绝不影响同目录其它任务（如 name (1).mp4）。
    """
    if not output_path:
        return
    base = output_path.with_suffix("")
    base_name = base.name
    out_ext = output_path.suffix or ""
    out_ext_pat = re.escape(out_ext) if out_ext else r"\.[a-z0-9]{2,5}"
    residual_re = re.compile(
        r"^\.(?:part|ytdl|temp)$"                                      # name.part
        + f"|^{out_ext_pat}\\.(?:part|ytdl|temp)$"                      # name.mp4.part
        + r"|^\.f\d+\.[a-z0-9]+(?:\.(?:part|ytdl|temp))?$"              # name.f137.mp4(.part)
    )
    parent = base.parent
    if not parent.is_dir():
        return
    try:
        for p in parent.glob(base_name + ".*"):
            if not p.is_file():
                continue
            remainder = p.name[len(base_name):]
            if residual_re.match(remainder):
                p.unlink(missing_ok=True)
    except Exception:
        pass


def run_download_job(
    job_id: str,
    preview_url: str,
    output_path: Path,
    aggressive: bool = True,
    stream_url: str | None = None,
    referer: str | None = None,
    user_agent: str | None = None,
    proxy: str | None = None,
    download_via: str = "hls",
    source_url: str | None = None,
):
    with jobs_lock:
        target_job = next((job for job in jobs if job.get("id") == job_id), None)
        if not target_job:
            logger.debug(f"[job] skip start: job missing job_id={job_id}")
            return
        if is_job_hidden(target_job) or target_job.get("cancel_requested"):
            logger.debug(f"[job] skip start: job deleted/cancelled before run job_id={job_id}")
            return

    active_slot = min(MAX_CONCURRENT_DOWNLOADS, count_active_jobs() + 1)
    updated = update_job(job_id, status="downloading", started_at=iso_now(), progress=8, status_text=f"开始下载 · 当前下载槽位 {active_slot}/{MAX_CONCURRENT_DOWNLOADS}")
    if not updated:
        logger.warning(f"[job] skip start: update_job missed job_id={job_id}")
        return

    def on_progress(progress: int, status_text: str):
        update_job(job_id, status="downloading", progress=progress, status_text=status_text)

    def should_cancel() -> bool:
        with jobs_lock:
            for job in jobs:
                if job.get("id") == job_id:
                    return bool(job.get("cancel_requested"))
        return False

    try:
        if download_via == "image":
            if not target_job.get("image_urls"):
                raise RuntimeError("未解析到可下载图片")
            update_job(job_id, status="downloading", progress=8, status_text=f"开始下载图片 · 当前下载槽位 {active_slot}/{MAX_CONCURRENT_DOWNLOADS}")
            saved_files = download_images(
                target_job.get("image_urls") or [],
                Path(str(target_job.get("download_dir") or output_path.parent)),
                str(target_job.get("output_base") or output_path.stem or "image"),
                referer=referer,
                user_agent=user_agent,
                proxy=proxy,
                progress_callback=on_progress,
                should_cancel=should_cancel,
            )
            final_output = saved_files[0] if len(saved_files) == 1 else f"{saved_files[0]} 等 {len(saved_files)} 张"
            update_job(job_id, output=final_output, saved_files=saved_files, image_count=len(saved_files))
        elif download_via == "ytdlp":
            target_url = source_url or stream_url or preview_url
            cfg = load_config()
            cookies_path = resolve_site_cookies_path(source_url or target_url, cfg)
            use_cookies = should_use_site_cookies(source_url or target_url, cookies_path)
            status_note = "（带 cookies）" if use_cookies else ""
            force_mp4 = get_platform(source_url or target_url) == "youtube"
            update_job(job_id, status="downloading", progress=8, status_text=f"开始抓取视频{status_note} · 当前下载槽位 {active_slot}/{MAX_CONCURRENT_DOWNLOADS}")
            download_with_ytdlp(target_url, output_path, referer=referer, user_agent=user_agent, proxy=proxy, cookies_path=cookies_path if use_cookies else None, progress_callback=on_progress, should_cancel=should_cancel, force_mp4=force_mp4)
        elif download_via == "direct":
            update_job(job_id, status="downloading", progress=8, status_text=f"开始直连下载 · 当前下载槽位 {active_slot}/{MAX_CONCURRENT_DOWNLOADS}")
            direct_download(stream_url or preview_url, output_path, referer=referer, user_agent=user_agent, proxy=proxy, progress_callback=on_progress, should_cancel=should_cancel)
        elif aggressive and stream_url:
            try:
                aggressive_hls_download(stream_url, output_path, referer=referer, user_agent=user_agent, proxy=proxy, progress_callback=on_progress, should_cancel=should_cancel)
            except Exception as exc:
                if should_cancel():
                    raise RuntimeError("下载已取消")
                update_job(job_id, status="downloading", progress=6, status_text=f"主方案失败，已切到兼容下载 · {exc}")
                ffmpeg_download(stream_url or preview_url, output_path, referer=referer, user_agent=user_agent, proxy=proxy, progress_callback=on_progress, should_cancel=should_cancel)
        else:
            ffmpeg_download(stream_url or preview_url, output_path, referer=referer, user_agent=user_agent, proxy=proxy, progress_callback=on_progress, should_cancel=should_cancel)
        if should_cancel():
            raise RuntimeError("下载已取消")
        update_job(job_id, status="done", progress=100, status_text="下载完成", finished_at=iso_now(), retry_scheduled=False)
    except Exception as exc:
        cancelled = "取消" in str(exc)
        # 清理不完整文件：取消或失败都删除输出文件及其残留半成品
        if output_path.exists() and output_path.is_file():
            try:
                output_path.unlink(missing_ok=True)
            except Exception:
                pass
        # yt-dlp 分离音视频/YouTube force_mp4 的派生名（name.f137.mp4.part 等）也要清掉
        _cleanup_ytdlp_residuals(output_path)
        updated = update_job(
            job_id,
            status="failed" if not cancelled else "cancelled",
            progress=100 if not cancelled else 0,
            status_text="下载失败" if not cancelled else "已取消",
            error="" if cancelled else str(exc),
            finished_at=iso_now(),
            retry_scheduled=False,
        )
        if not cancelled and updated:
            cfg = load_config()
            retry_enabled = bool(cfg.get("auto_retry_enabled"))
            retry_delay = max(1, int(cfg.get("auto_retry_delay_seconds") or 30))
            retry_max_attempts = max(0, int(cfg.get("auto_retry_max_attempts") or 0))
            current_retry_count = int(updated.get("retry_count") or 0)
            if retry_enabled and current_retry_count < retry_max_attempts and not updated.get("retry_scheduled"):
                update_job(job_id, retry_scheduled=True, status_text=f"下载失败，将在 {retry_delay}s 后自动重试…")
                schedule_retry(job_id, retry_delay)


def build_video_output_name(base_name: str, media_index: int | None = None, total: int | None = None, ext: str = ".mp4", max_bytes: int = 150) -> str:
    suffix = f' - {media_index + 1}' if media_index is not None and (total or 0) > 1 else ''
    # 用户自己写了扩展名时不要再补一个，否则会出现 xxx.mp4.mp4
    if re.search(r"\.(mp4|mkv|ts|flv|mov|avi|webm)$", str(base_name or ""), re.IGNORECASE):
        ext = ""
    candidate = f"{base_name}{suffix}{ext}"
    result = normalize_filename(candidate, max_bytes=max_bytes)
    # 如果 normalize 后比原候选短很多，说明被截断了，需要确保最终不超过 max_bytes
    if len(result.encode("utf-8")) > max_bytes:
        stem = Path(result).stem
        suffix_part = Path(result).suffix
        reserved = 5
        max_stem = max(1, max_bytes - len(suffix_part.encode("utf-8")) - reserved)
        while stem and len(stem.encode("utf-8")) > max_stem:
            stem = stem[:-1].rstrip(" ._")
        if not stem:
            stem = "vid"
        result = f"{stem}{suffix_part}"
    return result


def create_download_job(payload: DownloadPayload, retry_of: str | None = None):
    cfg = load_config()
    input_url = normalize_input_url(payload.url)
    proxy = resolve_request_proxy(input_url, payload.proxy, cfg)
    if not input_url:
        raise HTTPException(status_code=400, detail="请提供有效链接")
    # 去重：同 URL 已有 queued/downloading 任务时直接复用，避免影匣重复推送重复下载。
    # 放在 discover_stream 之前，命中时不解析不占下载槽位。
    if payload.dedupe:
        with jobs_lock:
            for existing in jobs:
                if (
                    str(existing.get("source_url") or "") == input_url
                    and str(existing.get("status") or "") in ACTIVE_JOB_STATUSES
                    and not is_job_hidden(existing)
                ):
                    deduped = job_public_view_full(existing)
                    deduped["deduped"] = True
                    return deduped
    if payload.stream_url:
        selected_is_m3u8 = is_m3u8_url(payload.stream_url)
        info = {
            "source_url": input_url,
            "resolved_url": payload.stream_url,
            "title": None,
            "thumbnail": None,
            "is_m3u8": selected_is_m3u8,
            "extractor": "selected-stream",
            "streams": [payload.stream_url],
            "stream_options": [],
        }
    else:
        cookies_path = resolve_site_cookies_path(input_url, cfg)
        info = discover_stream(
            input_url,
            payload.referer,
            payload.user_agent,
            proxy,
            payload.stream_url,
            payload.stream_index,
            cookies_path,
        )
    media_type = str(info.get("media_type") or "video")
    media_entries = info.get("media_entries") or []
    selected_media_entry = None
    if payload.media_index is not None and 0 <= payload.media_index < len(media_entries):
        selected_media_entry = media_entries[payload.media_index]
    download_dir = get_download_subdir(input_url, media_type=media_type, subdir=payload.subdir)
    # 当指定了 media_index 且有 media_entries 时，优先从 media_entry 取 best_stream_url
    if selected_media_entry and payload.stream_url is None:
        stream_url = selected_media_entry.get("best_stream_url")
    else:
        stream_url = payload.stream_url or choose_stream_url(selected_media_entry or info, payload.stream_url, payload.stream_index)
    image_urls = info.get("images") or []
    extractor = str(info.get("extractor") or "")
    platform = get_platform(input_url)
    x_url = platform == "x"
    youtube_url = platform == "youtube"
    bilibili_url = platform == "bilibili"
    use_ytdlp_fallback = (not stream_url and x_url and media_type != "image") or youtube_url or bilibili_url or platform == "douyin"
    if media_type == "image":
        if not image_urls:
            raise HTTPException(status_code=404, detail="未解析到可下载图片")
    elif not stream_url and not use_ytdlp_fallback:
        # 把最后一次失败原因带上：过盾失败/403/超时 vs 真的没有播放器，运维要能一眼分清
        _errs = [str(e) for e in (info.get("errors") or []) if str(e).strip()]
        _why = f"（{_errs[-1][:120]}）" if _errs else ""
        raise HTTPException(status_code=404, detail=f"未解析到可下载视频{_why}")

    # 如果有 author，拼接到 title 前面
    raw_title = info.get("title")
    author = info.get("author")
    if author and raw_title and author not in raw_title:
        info["title"] = f"{author} - {raw_title}"
    elif author and not raw_title:
        info["title"] = author

    suggested_name = payload.output or info.get("title") or (f"{platform}-image-{uuid4().hex[:8]}" if media_type == "image" else f"video-{uuid4().hex[:8]}")
    suggested_name = strip_site_name_suffixes(suggested_name) or suggested_name
    output_candidate = build_image_output_name(suggested_name, 0, len(image_urls), image_urls[0]) if media_type == "image" else build_video_output_name(suggested_name, payload.media_index, len(media_entries) or 1)
    output_name = allocate_output_name(output_candidate, download_dir=download_dir, reserve=True)
    output_path = download_dir / output_name

    resp_url = build_preview_url(
        input_url,
        stream_url,
        payload.referer,
        payload.user_agent,
        proxy,
        payload.stream_index,
    )

    retry_count = 0
    if retry_of:
        with jobs_lock:
            source_job = next((item for item in jobs if item.get("id") == retry_of), None)
            retry_count = int(source_job.get("retry_count") or 0) + 1 if source_job else 1

    queued_ahead = count_queued_jobs()
    active_now = count_active_jobs()
    download_via = resolve_download_mode(platform, stream_url, media_type=media_type)
    if download_via == "ytdlp" and not payload.output and x_url:
        # x 平台的 ytdlp 路径会用 title 重新分配输出名，先释放首次分配的占位，
        # 避免旧名字永久残留导致后续同标题任务被错误加 " (1)" 后缀。
        release_output_name(output_name, download_dir)
        base_name = info.get("title") or f"x-video-{uuid4().hex[:8]}"
        output_name = allocate_output_name(build_video_output_name(base_name, payload.media_index, len(media_entries) or 1), download_dir=download_dir, reserve=True)
        output_path = download_dir / output_name
    # 如果 stream_url 仍然为空（media_entry 没有 best_stream_url），尝试从 media_entry.streams 取第一个
    if not stream_url and selected_media_entry:
        entry_streams = selected_media_entry.get("streams") or []
        if entry_streams:
            stream_url = entry_streams[0]

    now = iso_now()
    job = {
        "id": uuid4().hex[:10],
        "source_url": input_url,
        "stream_url": stream_url,
        "stream_index": payload.stream_index,
        "media_index": payload.media_index,
        "output": output_name,
        "download_dir": str(download_dir),
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "finished_at": None,
        "proxy": proxy or "",
        "status": "queued",
        "status_text": f"排队中 · 当前下载槽位 {active_now}/{MAX_CONCURRENT_DOWNLOADS}" + (f"，前面还有 {queued_ahead} 个任务" if queued_ahead else ""),
        "progress": 0,
        "title": info.get("title"),
        "platform": platform,
        "media_type": media_type,
        "image_urls": image_urls,
        "image_count": len(image_urls),
        "saved_files": [],
        "output_base": Path(output_name).stem if media_type == "image" else "",
        "error": "",
        "retry_count": retry_count,
        "retry_of": retry_of or "",
        "retry_scheduled": False,
        "deleted": False,
        "deleted_at": None,
        "download_via": download_via,
        "extractor": extractor,
        "request_payload": payload.model_dump(),
        "wecom_to_user": str(payload.wecom_to_user or "").strip(),
        "wecom_started_notified": False,
        "wecom_started_notified_at": None,
        "wecom_started_notifying": False,
        "wecom_done_notified": False,
        "wecom_done_notified_at": None,
        "wecom_done_notifying": False,
        "wecom_failed_notified": False,
        "wecom_failed_notified_at": None,
        "wecom_failed_notifying": False,
        "callback_url": str(payload.callback_url or "").strip(),
        "callback_token": str(payload.callback_token or "").strip(),
        "callback_inflight": False,
        "callback_pending": False,
        "callback_pending_status": "",
        "callback_last_progress": None,
        "callback_last_sent_at": 0.0,
    }
    add_job(job)

    download_executor.submit(
        run_download_job,
        job["id"],
        resp_url,
        output_path,
        True,
        stream_url,
        payload.referer,
        payload.user_agent,
        proxy,
        download_via,
        payload.url,
    )
    # 返回对外视图：绝不把 callback_token/proxy/request_payload/wecom_to_user 发给新调用方
    return job_public_view_full(job)


def retry_job(job_id: str):
    with jobs_lock:
        source_job = next((item for item in jobs if item.get("id") == job_id), None)
        if not source_job:
            raise HTTPException(status_code=404, detail="任务不存在")
        if source_job.get("status") not in {"failed", "cancelled"}:
            raise HTTPException(status_code=400, detail="当前任务状态不支持重试")
        # 建新任务要跑一遍完整解析（可能几十秒），期间状态还是 failed，
        # 不在这里原子占位的话连点会建出多个重复任务。
        if source_job.get("retry_scheduled"):
            raise HTTPException(status_code=409, detail="该任务正在重试中，请稍候")
        source_job["retry_scheduled"] = True
        payload = dict(source_job.get("request_payload") or {})

    try:
        # 通过 pageUrl 字段判断是否为 picture_push 任务（PicturePushPayload 有 pageUrl，DownloadPayload 没有）
        if payload.get("pageUrl"):
            new_job = create_picture_push_job(PicturePushPayload(**payload), retry_of=job_id)
        else:
            if not payload.get("url"):
                raise HTTPException(status_code=400, detail="原始任务缺少重试参数")
            # payload 中已包含 wecom_to_user（来自 original DownloadPayload.model_dump()），无需重复传参
            new_job = create_download_job(DownloadPayload(**payload), retry_of=job_id)
    except Exception:
        with jobs_lock:
            source_job["retry_scheduled"] = False
        raise
    update_job(
        job_id,
        status="retried",
        status_text=f"已发起重试，新任务：{new_job['output']}",
        error="",
        progress=100,
        finished_at=iso_now(),
        retried_by=new_job["id"],
    )
    with jobs_lock:
        source_job["retry_scheduled"] = False
        _persist_job_locked(source_job)
    # 重试返回也走对外白名单：图片任务原始 job 带 request_payload，不能原样泄漏
    return job_public_view_full(new_job)


@app.post("/api/download")
async def download(request: Request, payload: DownloadPayload):
    return await run_in_executor(parse_executor, create_download_job, payload)


@app.post("/api/picture/push")
async def picture_push(request: Request, payload: PicturePushPayload):
    authorize_mt_request(request)
    job = await run_in_executor(parse_executor, create_picture_push_job, payload)
    return {
        "ok": True,
        # 对外只回白名单字段；accepted/download_dir 用内部 job 计算
        "job": job_public_view_full(job),
        "accepted": len(job.get("image_urls") or []),
        "download_dir": f"photo/{job.get('picture_subdir')}",
    }


@app.post("/api/download/all")
async def download_all(request: Request, payload: BatchDownloadPayload):
    cfg = load_config()
    input_url = normalize_input_url(payload.url)
    proxy = resolve_request_proxy(input_url, payload.proxy, cfg)
    if not input_url:
        raise HTTPException(status_code=400, detail="请提供有效链接")
    cookies_path = resolve_site_cookies_path(input_url, cfg)
    info = await run_in_executor(
        parse_executor,
        discover_stream,
        input_url,
        payload.referer,
        payload.user_agent,
        proxy,
        payload.stream_url,
        payload.stream_index,
        cookies_path,
    )
    streams = info.get("streams") or []
    images = info.get("images") or []
    if not streams and not images:
        raise HTTPException(status_code=404, detail="未解析到可下载媒体")

    platform = get_platform(payload.url)
    if info.get("media_type") == "image":
        job_payload = DownloadPayload(
            url=payload.url,
            output=payload.output or info.get("title") or f"x-image-{uuid4().hex[:8]}",
            referer=payload.referer,
            user_agent=payload.user_agent,
            proxy=payload.proxy,
        )
        job = await run_in_executor(parse_executor, create_download_job, job_payload)
        return {"ok": True, "title": info.get("title") or job_payload.output, "stream_count": 0, "image_count": len(images), "jobs": [job]}

    jobs_created = []
    media_entries = info.get("media_entries") or []
    base_title = payload.output or info.get("title") or f"video-{uuid4().hex[:8]}"

    if platform == "x" and media_entries:
        for media_index, media_entry in enumerate(media_entries):
            best_stream = media_entry.get("best_stream_url") or choose_stream_url(media_entry)
            if not best_stream:
                continue
            entry_streams = media_entry.get("streams") or []
            best_index = next((i for i, s in enumerate(entry_streams) if s == best_stream), 0)
            job_payload = DownloadPayload(
                url=payload.url,
                output=base_title,
                referer=payload.referer,
                user_agent=payload.user_agent,
                proxy=payload.proxy,
                stream_url=best_stream,
                stream_index=best_index,
                media_index=media_index,
            )
            jobs_created.append(await run_in_executor(parse_executor, create_download_job, job_payload))
        if not jobs_created:
            raise HTTPException(status_code=404, detail="未解析到可下载视频")
        return {"ok": True, "title": info.get("title") or base_title, "stream_count": len(jobs_created), "jobs": jobs_created}

    for index, stream in enumerate(streams):
        suffix_name = f"{base_title} - {index + 1}" if len(streams) > 1 else base_title
        job_payload = DownloadPayload(
            url=payload.url,
            output=suffix_name,
            referer=payload.referer,
            user_agent=payload.user_agent,
            proxy=payload.proxy,
            stream_url=stream,
            stream_index=index,
        )
        jobs_created.append(await run_in_executor(parse_executor, create_download_job, job_payload))
    return {"ok": True, "title": info.get("title") or base_title, "stream_count": len(streams), "jobs": jobs_created}


@app.get("/api/jobs")
async def list_jobs():
    return list_recent_jobs(50)


@app.get("/api/jobs/history")
def list_jobs_history_api(
    filter: str = "all",
    offset: int = 0,
    limit: int = 50,
):
    # 必须注册在 /api/jobs/{job_id} 之前，避免 "history" 被当成 job_id
    if filter not in VALID_HISTORY_FILTERS:
        raise HTTPException(status_code=400, detail=f"未知的筛选条件：{filter}")
    return list_jobs_history(filter=filter, offset=offset, limit=limit)


@app.get("/api/jobs/summary")
def get_jobs_summary():
    # 主面板计数独立于被截断的 /api/jobs 快照，历史超过 50 条时仍准确
    with jobs_lock:
        visible_jobs = [job for job in jobs if not is_job_hidden(job)]
    return {"counts": build_job_counts(visible_jobs)}


# 影匣按本地记录的 job_id 批量核对是否成功下载：不受 /api/jobs 最近 50 条窗口限制；
# 只回展示所需字段 + 重试关系，绝不带 request_payload / callback_token / proxy 等敏感字段。
LOOKUP_SAFE_FIELDS = HISTORY_SAFE_FIELDS + ("title", "retry_of", "retried_by")
LOOKUP_MAX_IDS = 500


class JobLookupPayload(BaseModel):
    ids: list[str] = []


def _job_lookup_view(job: dict) -> dict:
    return {key: job.get(key) for key in LOOKUP_SAFE_FIELDS}


@app.post("/api/jobs/lookup")
def lookup_jobs(payload: JobLookupPayload):
    ids: list[str] = []
    seen: set[str] = set()
    for raw in payload.ids or []:
        jid = str(raw or "").strip()
        if jid and jid not in seen:
            seen.add(jid)
            ids.append(jid)
    if len(ids) > LOOKUP_MAX_IDS:
        raise HTTPException(status_code=400, detail=f"一次最多查询 {LOOKUP_MAX_IDS} 个任务")
    found: dict[str, dict] = {}
    if ids:
        wanted = set(ids)
        with jobs_lock:
            for job in jobs:
                jid = str(job.get("id") or "")
                if jid in wanted and jid not in found and not is_job_hidden(job):
                    found[jid] = _job_lookup_view(job)
    return {
        "jobs": [found[jid] for jid in ids if jid in found],
        "missing": [jid for jid in ids if jid not in found],
    }


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    # 单任务查询：与 /api/jobs 同名结构；已删除/不存在一律 404，口径同 delete 接口
    with jobs_lock:
        for job in jobs:
            if job.get("id") == job_id and not is_job_hidden(job):
                # 对外视图：单任务查询也绝不带 callback_token/proxy/request_payload 等敏感字段
                return job_public_view_full(job)
    raise HTTPException(status_code=404, detail="任务不存在")


@app.post("/api/jobs/{job_id}/delete")
def delete_job(job_id: str):
    with jobs_lock:
        target = next((job for job in jobs if job.get("id") == job_id), None)
        if not target or is_job_hidden(target):
            raise HTTPException(status_code=404, detail="任务不存在")

        target["deleted"] = True
        target["deleted_at"] = iso_now()
        target["cancel_requested"] = True

        if target.get("status") == "downloading":
            target["status_text"] = "已请求取消，等待任务停止…"
            _persist_job_locked(target)
            return {"ok": True, "job_id": job_id, "cancelling": True}

    job = remove_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")

    deleted_files = 0
    output_name = job.get("output") or ""
    target_dir = Path(str(job.get("download_dir") or DOWNLOAD_DIR))
    # 多图任务：output 是 "x.jpg 等 N 张" 摘要而非真实文件名，必须按 job.saved_files
    # 里实际落盘的文件名逐个删除，否则删除后图片仍堆在磁盘（P1-2）。
    for name in (job.get("saved_files") or []):
        if not name or str(name).startswith("__"):
            continue
        fpath = target_dir / str(name)
        if fpath.exists() and fpath.is_file():
            try:
                fpath.unlink(missing_ok=True)
                deleted_files += 1
            except Exception:
                pass
    if output_name and not output_name.startswith("__"):
        output_path = target_dir / output_name
        if output_path.exists() and output_path.is_file():
            output_path.unlink(missing_ok=True)
            deleted_files += 1
        # 失败任务会保留 .parts 目录以便续传；用户删任务时一并清掉，避免磁盘堆积
        parts_dir = target_dir / f".{output_path.stem}.parts"
        if parts_dir.is_dir():
            shutil.rmtree(parts_dir, ignore_errors=True)

    return {"ok": True, "job_id": job_id, "deleted_file": deleted_files > 0, "output": output_name}


@app.post("/api/jobs/{job_id}/retry")
def retry_job_api(job_id: str):
    job = retry_job(job_id)
    return {"ok": True, "job_id": job_id, "new_job": job}


@app.post("/api/jobs/clear-history")
def clear_history():
    removed = clear_history_jobs()
    return {"ok": True, "removed": removed}


@app.get("/api/preview.m3u8")
async def preview_m3u8(
    request: Request,
    url: str,
    referer: str | None = None,
    user_agent: str | None = None,
    proxy: str | None = None,
    stream_url: str | None = None,
    stream_index: int | None = None,
):
    cfg = load_config()
    actual_proxy = resolve_request_proxy(url, proxy, cfg)
    if stream_url:
        selected_stream = stream_url
    else:
        cookies_path = resolve_site_cookies_path(url, cfg)
        info = await run_in_executor(
            parse_executor,
            discover_stream,
            url,
            referer,
            user_agent,
            actual_proxy,
            stream_url,
            stream_index,
            cookies_path,
        )
        selected_stream = choose_stream_url(info, stream_url, stream_index)
    if not selected_stream:
        raise HTTPException(status_code=404, detail="未解析到 m3u8 流")

    resp = None
    try:
        resp = await run_in_executor(
            media_executor,
            safe_requests_get,
            selected_stream,
            referer,
            user_agent,
            actual_proxy,
            30,
        )
        resp.raise_for_status()
    except Exception as exc:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        status_code = 0
        response_attr = getattr(exc, "response", None)
        if response_attr is not None:
            try:
                status_code = int(response_attr.status_code or 0)
            except Exception:
                status_code = 0
        if 400 <= status_code < 500:
            raise HTTPException(status_code=404, detail="上游拒绝访问（可能已过期）")
        raise HTTPException(status_code=502, detail=f"上游 m3u8 拉取失败：{exc}")
    proxy_prefix = f"{str(request.base_url)}api/media/"
    content = rewrite_m3u8_manifest(resp.text, selected_stream, proxy_prefix, referer, user_agent, actual_proxy)
    return Response(content=content, media_type="application/vnd.apple.mpegurl")


@app.get("/api/media")
@app.get("/api/media/{name:path}")
async def media_proxy(request: Request, name: str = "", target: str = "", referer: str | None = None, user_agent: str | None = None, proxy: str | None = None):
    cfg = load_config()
    actual_proxy = resolve_request_proxy(target, proxy, cfg)
    response = None
    range_header = request.headers.get("range")
    try:
        response = await run_in_executor(
            media_executor,
            safe_requests_get,
            target,
            referer,
            user_agent,
            actual_proxy,
            60,
            True,
            {"Range": range_header} if range_header else None,
        )
        response.raise_for_status()
    except Exception as exc:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        raise HTTPException(status_code=502, detail=f"媒体分片拉取失败：{exc}")

    # 子播放列表(master → variant)同样经过本代理,必须在这里再重写一次:
    # 否则 variant 里的相对分片路径会被解析成 /api/media/<seg> 而丢失 target,
    # 播放器表现为"m3u8 解析失败"。
    content_type = (response.headers.get("content-type") or "").lower()
    target_path = (target or "").split("?")[0].lower()
    if "mpegurl" in content_type or target_path.endswith(".m3u8") or name.lower().endswith(".m3u8"):
        try:
            text = response.text
        finally:
            response.close()
        if "#EXTM3U" in text[:256]:
            proxy_prefix = f"{str(request.base_url)}api/media/"
            rewritten = rewrite_m3u8_manifest(text, target, proxy_prefix, referer, user_agent, actual_proxy)
            return Response(
                content=rewritten,
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-cache"},
            )
        return Response(content=text, media_type="application/vnd.apple.mpegurl")

    headers = {}
    for key in ("content-length", "content-range", "accept-ranges", "cache-control", "etag", "last-modified"):
        value = response.headers.get(key)
        if value:
            headers[key] = value

    def iter_media():
        try:
            for chunk in response.iter_content(chunk_size=1024 * 256):
                if chunk:
                    yield chunk
        finally:
            response.close()

    return StreamingResponse(
        iter_media(),
        media_type=response.headers.get("content-type", "application/octet-stream"),
        headers=headers,
        status_code=response.status_code,
    )


@app.get("/api/config")
async def get_config():
    return enrich_config_view(load_config())


@app.get("/api/version")
async def get_version():
    return {"version": APP_VERSION, "commit": APP_COMMIT}


@app.post("/api/config")
def set_config(payload: ConfigPayload):
    cfg = load_config()
    cfg["default_proxy"] = payload.default_proxy or ""
    cfg["auto_retry_enabled"] = bool(payload.auto_retry_enabled)
    cfg["auto_retry_delay_seconds"] = max(1, int(payload.auto_retry_delay_seconds or 30))
    cfg["auto_retry_max_attempts"] = max(0, int(payload.auto_retry_max_attempts or 0))
    cfg["xck"] = payload.xck or payload.twitter_cookies_path or cfg.get("xck") or str(TWITTER_COOKIES_PATH)
    cfg["youtubeck"] = payload.youtubeck or payload.youtube_cookies_path or cfg.get("youtubeck") or str(YOUTUBE_COOKIES_PATH)
    cfg["bilibilick"] = payload.bilibilick or payload.bilibili_cookies_path or cfg.get("bilibilick") or str(BILIBILI_COOKIES_PATH)
    cfg["douyinck"] = payload.douyinck or payload.douyin_cookies_path or cfg.get("douyinck") or str(DOUYIN_COOKIES_PATH)
    cfg["twitter_cookies_path"] = cfg["xck"]
    cfg["youtube_cookies_path"] = cfg["youtubeck"]
    cfg["bilibili_cookies_path"] = cfg["bilibilick"]
    cfg["douyin_cookies_path"] = cfg["douyinck"]
    cfg["wecom_enabled"] = bool(payload.wecom_enabled)
    cfg["wecom_corp_id"] = str(payload.wecom_corp_id or "").strip()
    cfg["wecom_agent_id"] = str(payload.wecom_agent_id or "").strip()

    secret = str(payload.wecom_secret or "").strip()
    token = str(payload.wecom_token or "").strip()
    aes_key = str(payload.wecom_encoding_aes_key or "").strip()
    if secret != CONFIG_KEEP_SENTINEL:
        cfg["wecom_secret"] = secret
    if token != CONFIG_KEEP_SENTINEL:
        cfg["wecom_token"] = token
    if aes_key != CONFIG_KEEP_SENTINEL:
        cfg["wecom_encoding_aes_key"] = aes_key

    cfg["wecom_callback_url"] = str(payload.wecom_callback_url or "").strip()

    # trawl（原 FlareSolverr 跳盾）：新键优先，旧键作为可选输入回退
    trawl_enabled = payload.trawl_enabled if payload.trawl_enabled is not None else payload.flaresolverr_enabled
    trawl_url = payload.trawl_url if payload.trawl_url is not None else payload.flaresolverr_url
    trawl_timeout = payload.trawl_timeout if payload.trawl_timeout is not None else payload.flaresolverr_timeout
    trawl_enabled = True if trawl_enabled is None else bool(trawl_enabled)
    trawl_url = str(trawl_url or "").strip()
    trawl_timeout = max(10, int(trawl_timeout or 60))
    # 同时写新键与旧键，旧键保留一段时间，避免用户回滚镜像后配置读不到
    cfg["trawl_enabled"] = trawl_enabled
    cfg["trawl_url"] = trawl_url
    cfg["trawl_timeout"] = trawl_timeout
    cfg["flaresolverr_enabled"] = trawl_enabled
    cfg["flaresolverr_url"] = trawl_url
    cfg["flaresolverr_timeout"] = trawl_timeout

    save_config(cfg)
    return enrich_config_view(cfg)


@app.get("/api/wecom/callback")
def wecom_callback_verify(msg_signature: str = "", timestamp: str = "", nonce: str = "", echostr: str = ""):
    cfg = load_config()
    try:
        crypto = get_wecom_crypto(cfg)
        plain = crypto.decrypt_echostr(msg_signature, timestamp, nonce, echostr)
        return PlainTextResponse(content=plain)
    except Exception as exc:
        raise HTTPException(status_code=403, detail=f"企业微信 URL 校验失败：{exc}")


@app.post("/api/wecom/callback")
async def wecom_callback_receive(request: Request, msg_signature: str = "", timestamp: str = "", nonce: str = ""):
    cfg = load_config()
    body = await request.body()
    try:
        crypto = get_wecom_crypto(cfg)
        msg = crypto.decrypt_message_xml(body.decode("utf-8"), msg_signature, timestamp, nonce)
    except Exception as exc:
        raise HTTPException(status_code=403, detail=f"企业微信消息解密失败：{exc}")

    msg_type = str(msg.get("MsgType") or "").strip().lower()
    event = str(msg.get("Event") or "").strip().lower()

    if msg_type == "text":
        from_user = str(msg.get("FromUserName") or "").strip()
        to_user = str(msg.get("ToUserName") or "").strip()
        content = str(msg.get("Content") or "").strip()
        url = normalize_input_url(content)
        platform = get_platform(url) if url and re.search(r"https?://", url, re.IGNORECASE) else "generic"
        ack = build_wecom_passive_ack(url, platform) if url and re.search(r"https?://", url, re.IGNORECASE) else "没识别到可下载链接。直接发文本链接就行，我会自动接单。"
        threading.Thread(target=handle_wecom_download_message, args=(msg,), name=f"wecom-job-{uuid4().hex[:6]}", daemon=True).start()
        passive_plain = build_passive_text_reply(to_user=from_user, from_user=to_user, content=ack)
        encrypted = crypto.encrypt(passive_plain, nonce=nonce, timestamp=timestamp)
        return Response(content=encrypted["xml"], media_type="application/xml")
    elif msg_type == "event":
        logger.info(f"[wecom] event received: {event}")
    else:
        logger.warning(f"[wecom] unsupported msg type: {msg_type}")

    return PlainTextResponse(content="success")


@app.post("/api/upload/twitter-cookies")
async def upload_twitter_cookies(file: UploadFile = File(...)):
    return await save_uploaded_cookie_file(file, TWITTER_COOKIES_PATH, "twitter_cookies_path", "twitter_cookies_exists")


@app.post("/api/upload/youtube-cookies")
async def upload_youtube_cookies(file: UploadFile = File(...)):
    return await save_uploaded_cookie_file(file, YOUTUBE_COOKIES_PATH, "youtube_cookies_path", "youtube_cookies_exists")


@app.post("/api/upload/bilibili-cookies")
async def upload_bilibili_cookies(file: UploadFile = File(...)):
    return await save_uploaded_cookie_file(file, BILIBILI_COOKIES_PATH, "bilibili_cookies_path", "bilibili_cookies_exists")


@app.on_event("startup")
def startup_event():
    """启动时恢复 /app/data/jobs.db 中的任务历史（旧版本只有内存）。"""
    load_persisted_jobs()


@app.on_event("shutdown")
def shutdown_event():
    """Gracefully shutdown thread pools on application exit."""
    try:
        flush_persisted_jobs()
    except Exception as exc:
        logger.warning("[persist] 退出前补写任务失败：%s", exc)
    parse_executor.shutdown(wait=False)
    media_executor.shutdown(wait=False)
    download_executor.shutdown(wait=False)

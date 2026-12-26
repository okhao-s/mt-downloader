import copy
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urljoin, urlparse, urlsplit

import requests
from requests.adapters import HTTPAdapter

try:  # pycryptodome 在 requirements 里，容器内一定有；缺了就明确回退 ffmpeg
    from Crypto.Cipher import AES as _AES_CIPHER
except Exception:  # pragma: no cover
    _AES_CIPHER = None

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("mt")


# ── Trawl Client（FlareSolverr 协议兼容） ─────────────────────────────
# trawl 是 FlareSolverr API 兼容的跳盾服务（同 /v1 请求体 {cmd:...}），
# 只换了名字与实例。当 requests/curl 遇到 Cloudflare 盾时回退到 trawl 跳盾解析。
# 配置键与环境变量保留新旧两套：新键 trawl_* 优先，缺失回退旧键 flaresolverr_*。

_DEFAULT_TRAWL_URL = "http://localhost:8191"


def _env_first(*keys: str, default: str = "") -> str:
    """按顺序读取环境变量，返回第一个非空值；都没有则返回 default。"""
    for key in keys:
        value = (os.getenv(key) or "").strip()
        if value:
            return value
    return default


def _env_enabled() -> bool:
    """TRAWL_ENABLED 优先，缺失回退 FLARESOLVERR_ENABLED，都没有默认开启。"""
    value = _env_first("TRAWL_ENABLED", "FLARESOLVERR_ENABLED")
    return value.lower() in ("1", "true", "yes") if value else True


def _env_timeout() -> int:
    """TRAWL_TIMEOUT 优先，缺失回退 FLARESOLVERR_TIMEOUT，都没有默认 60。"""
    value = _env_first("TRAWL_TIMEOUT", "FLARESOLVERR_TIMEOUT")
    try:
        return int(value) if value else 60
    except (TypeError, ValueError):
        return 60


def _resolve_trawl_values(cfg: dict | None, default_url: str = _DEFAULT_TRAWL_URL) -> tuple[bool, str, int]:
    """按 新键(trawl_*) → 旧键(flaresolverr_*) → 环境变量(TRAWL_* → FLARESOLVERR_*) 解析配置。"""
    cfg = cfg or {}

    def _first(*keys: str) -> Any:
        for key in keys:
            value = cfg.get(key)
            if value not in (None, ""):
                return value
        return None

    # enabled：新键优先，回退旧键，再回退环境变量
    enabled = _first("trawl_enabled", "flaresolverr_enabled")
    if enabled is None:
        enabled = _env_enabled()
    elif isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes")
    else:
        enabled = bool(enabled)

    # url：新键优先，回退旧键，再回退环境变量
    url = _first("trawl_url", "flaresolverr_url")
    if not url:
        url = _env_first("TRAWL_URL", "FLARESOLVERR_URL", default=default_url)
    url = str(url).strip()

    # timeout：新键优先，回退旧键，再回退环境变量
    timeout = _first("trawl_timeout", "flaresolverr_timeout")
    if timeout in (None, ""):
        timeout = _env_timeout()
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        timeout = 60

    return bool(enabled), url.rstrip("/") if url else "", timeout


def _resolve_trawl_config() -> tuple[bool, str, int]:
    """从配置文件读取 trawl（原 flaresolverr）设置，优先于环境变量。"""
    try:
        return _resolve_trawl_values(load_config())
    except Exception:
        return _resolve_trawl_values({})


# 向后兼容别名：旧诊断脚本/代码仍可调用 _resolve_flare_config
_resolve_flare_config = _resolve_trawl_config


class TrawlClient:
    """轻量级 trawl API 客户端（FlareSolverr 协议兼容）。"""

    @staticmethod
    def default_proxy() -> Optional[str]:
        """请求级没有代理时，沿用本容器自己的出网代理。

        trawl 是独立容器，读不到 MT 容器的 HTTP_PROXY；机房直连 IP 解 xchina
        这类 Cloudflare 盾会一直卡在挑战页直到超时（500），经代理 13s 就能拿到正文。
        """
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            value = (os.getenv(key) or "").strip()
            if value:
                return value
        return None

    @staticmethod
    def solve(url: str, referer: Optional[str] = None, user_agent: Optional[str] = None, proxy: Optional[str] = None) -> Optional[str]:
        """
        通过 trawl 解析受 Cloudflare 保护的页面，返回 HTML 正文。
        失败返回 None。
        """
        enabled, flare_url, timeout = _resolve_trawl_config()
        if not enabled or not flare_url:
            return None

        payload = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": 60000,
        }
        headers = {}
        if referer:
            headers["Referer"] = referer
        if headers:
            # FlareSolverr v3 没有顶层 referrer 字段,自定义 header 必须走 headers;
            # 旧代码把 referer 塞进 "referrer",服务端直接忽略,防盗链站点因此拿不到页面。
            # 不传 User-Agent:必须让 trawl 用自己浏览器版本对应的 UA,否则盾认不一致更难解。
            payload["headers"] = headers
        if proxy:
            payload["proxy"] = {"url": proxy}
        else:
            fallback_proxy = TrawlClient.default_proxy()
            if fallback_proxy:
                payload["proxy"] = {"url": fallback_proxy}

        try:
            resp = requests.post(
                f"{flare_url}/v1",
                json=payload,
                # maxTimeout 是 trawl 解盾的上限,requests 的超时必须比它长,
                # 否则解盾还没返回就先超时(旧代码 timeout == maxTimeout,难盾必超时)。
                timeout=(10, max(timeout, 60) + 20),
            )
            resp.raise_for_status()
            data = resp.json()
            status = data.get("status")
            if status != "ok":
                logger.warning(f"[trawl] solve failed for {url}: {status} {data.get('message', '')}")
                return None
            solution = data.get("solution") or {}
            # 优先返回解析后的 HTML
            return solution.get("response") or solution.get("url")
        except Exception as exc:
            logger.warning(f"[trawl] 请求失败({flare_url}): {type(exc).__name__}: {exc}")
            return None

    @staticmethod
    def is_cf_shield(html: str) -> bool:
        """
        检测 HTML 是否为 Cloudflare 挑战页。
        常见特征：cf-challenge、__cfduid、cf-ray、"Sorry, you have been blocked"
        """
        if not html:
            return False
        lower = html.lower()
        indicators = [
            "cf-challenge", "__cfduid", "cf-ray", "cf_chl_opt",
            "just a moment...", "checking your browser before accessing",
            "attention required! | cloudflare", "enable javascript and cookies to continue",
            "sorry, you have been blocked", "ddos protection by cloudflare",
            "cdn-cgi/challenge-platform",
        ]
        return any(ind in lower for ind in indicators)


# 向后兼容别名：旧代码/外部脚本仍可用 FlareSolverrClient 名称访问同一个类
FlareSolverrClient = TrawlClient


CONFIG_PATH = Path(os.getenv("APP_CONFIG_PATH", "/app/data/config.json"))
DEFAULT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36"
INSTAGRAM_FALLBACK_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
X_GQL_BEARER = os.getenv("X_GQL_BEARER", "").strip() or "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
X_TWEET_RESULT_BY_REST_ID_QUERY = "sBoAB5nqJTOyR9sZ5qVLsw"
DEFAULT_PROXY_BYPASS_PLATFORMS = {"douyin", "bilibili"}
YTDLP_INFO_TIMEOUT = int(os.getenv("YTDLP_INFO_TIMEOUT", "45"))
YTDLP_SOCKET_TIMEOUT = int(os.getenv("YTDLP_SOCKET_TIMEOUT", "30"))
YTDLP_DOWNLOAD_TIMEOUT = int(os.getenv("YTDLP_DOWNLOAD_TIMEOUT", "1800"))
AGGRESSIVE_HLS_TIMEOUT = int(os.getenv("AGGRESSIVE_HLS_TIMEOUT", "1800"))
# 解析成功缓存 TTL:15s 太短,前端超时后重试会重新付整条探测链的代价;120s 内重试直接命中
DISCOVER_STREAM_CACHE_TTL = max(1, int(os.getenv("DISCOVER_STREAM_CACHE_TTL", "120")))
_DISCOVER_STREAM_CACHE: dict[tuple, tuple[float, dict]] = {}
_DISCOVER_STREAM_CACHE_LOCK = threading.Lock()


def ensure_parent(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)


def _keep_sentinel(value: str) -> bool:
    return value == "__KEEP__"


def normalize_cookie_config(cfg: dict | None) -> dict:
    cfg = dict(cfg or {})
    xck = cfg.get("xck") or cfg.get("twitter_cookies_path") or "/app/data/cookies/twitter.cookies.txt"
    youtubeck = cfg.get("youtubeck") or cfg.get("youtube_cookies_path") or "/app/data/cookies/youtube.cookies.txt"
    bilibilick = cfg.get("bilibilick") or cfg.get("bilibili_cookies_path") or "/app/data/cookies/bilibili.cookies.txt"
    douyinck = cfg.get("douyinck") or cfg.get("douyin_cookies_path") or "/app/data/cookies/douyin.cookies.txt"
    cfg["xck"] = xck
    cfg["youtubeck"] = youtubeck
    cfg["bilibilick"] = bilibilick
    cfg["douyinck"] = douyinck
    cfg["twitter_cookies_path"] = xck
    cfg["youtube_cookies_path"] = youtubeck
    cfg["bilibili_cookies_path"] = bilibilick
    cfg["douyin_cookies_path"] = douyinck
    cfg["wecom_enabled"] = bool(cfg.get("wecom_enabled", False))
    cfg["wecom_corp_id"] = str(cfg.get("wecom_corp_id") or "")
    cfg["wecom_agent_id"] = str(cfg.get("wecom_agent_id") or "")
    # 历史版本可能把 __KEEP__ 哨兵写进文件;哨兵不是真实凭据,清空并提示重新保存。
    # "留空保留"的语义由 set_config 的 guard 负责;原 else 分支回读同一个 key,等于原样保留哨兵,属无效代码。
    for secret_key in ("wecom_secret", "wecom_token", "wecom_encoding_aes_key"):
        value = str(cfg.get(secret_key) or "")
        if _keep_sentinel(value):
            logger.warning(f"[config] {secret_key} 存在 __KEEP__ 哨兵残留,已清空;请在设置页重新填写并保存")
            cfg[secret_key] = ""
        else:
            cfg[secret_key] = value
    cfg["wecom_callback_url"] = str(cfg.get("wecom_callback_url") or "")
    # Remove deprecated config keys (if any)
    if "wecom_forward_token" in cfg:
        logger.warning("Config key 'wecom_forward_token' is deprecated and will be ignored. Please remove it from config.json.")
        cfg.pop("wecom_forward_token", None)
    return cfg


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return normalize_cookie_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:
            logger.error(f"[config] config.json 解析失败({exc});已备份为 config.json.bad 并回退默认配置")
            try:
                CONFIG_PATH.rename(CONFIG_PATH.with_name(CONFIG_PATH.name + ".bad"))
            except Exception:
                logger.error("[config] config.json.bad 备份失败,原损坏文件保留")
    return normalize_cookie_config({
        "default_proxy": "",
        "auto_retry_enabled": False,
        "auto_retry_delay_seconds": 30,
        "auto_retry_max_attempts": 2,
        "xck": "/app/data/cookies/twitter.cookies.txt",
        "youtubeck": "/app/data/cookies/youtube.cookies.txt",
        "bilibilick": "/app/data/cookies/bilibili.cookies.txt",
        "douyinck": "/app/data/cookies/douyin.cookies.txt",
        "wecom_enabled": False,
        "wecom_corp_id": "",
        "wecom_agent_id": "",
        "wecom_secret": "",
        "wecom_token": "",
        "wecom_encoding_aes_key": "",
        "wecom_callback_url": "",
    })


def save_config(cfg: dict):
    ensure_parent(CONFIG_PATH)
    normalized = normalize_cookie_config(cfg)
    # 原子写:先写临时文件再 rename,避免磁盘满/进程中途被杀留下半截 JSON
    tmp_path = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, CONFIG_PATH)


def _sanitize_header_value(value: str | None) -> str:
    """剥除 header 值里的换行/空字节，防止 CRLF 注入伪造额外 header。

    referer/user_agent 若含 \\r\\n 会被拼进 ffmpeg -headers、yt-dlp --add-header、
    curl -e 的单行 header 里，攻击者可借此注入任意额外 header。
    """
    if not value:
        return ""
    return str(value).replace("\r", "").replace("\n", "").replace("\x00", "")


def build_headers(referer: Optional[str] = None, user_agent: Optional[str] = None) -> dict:
    headers = {"User-Agent": user_agent or DEFAULT_UA}
    if referer:
        headers["Referer"] = referer
    return headers


def build_proxies(proxy: Optional[str]) -> Optional[dict]:
    if not proxy:
        return None
    proxy = proxy.strip()
    if not proxy:
        return None
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", proxy):
        proxy = f"http://{proxy}"
    return {"http": proxy, "https": proxy}


def route_proxy_for_url(url: Optional[str], proxy: Optional[str]) -> Optional[str]:
    normalized_proxy = (proxy or "").strip()
    if not normalized_proxy:
        return None
    platform = detect_platform(url)
    if platform in DEFAULT_PROXY_BYPASS_PLATFORMS:
        return None
    return normalized_proxy


def is_m3u8_url(url: str) -> bool:
    parsed = urlparse(url)
    path = (parsed.path or "").lower()
    # 收紧:路径必须含 .m3u8(带扩展名);旧逻辑 "m3u8" in path 会把 /m3u8-guide.html 这类普通网页误判为直链,
    # 导致跳过真实探测、下载报错。query 形如 a.m3u8?token=x 时 path 仍为 a.m3u8,不受影响。
    return ".m3u8" in path


def is_direct_media_url(url: str) -> bool:
    parsed = urlparse(url)
    path = (parsed.path or "").lower()
    return any(path.endswith(ext) for ext in (".mp4", ".m4v", ".mov", ".webm", ".mkv", ".flv", ".avi"))


def is_direct_image_url(url: str) -> bool:
    parsed = urlparse(url)
    path = (parsed.path or "").lower()
    if any(path.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif")):
        return True
    query = parsed.query or ""
    if "format=" in query and "pbs.twimg.com/media/" in url:
        return True
    return False


def detect_platform(url: Optional[str]) -> str:
    value = str(url or "").lower()
    if "x.com/" in value or "twitter.com/" in value:
        return "x"
    if "youtube.com/" in value or "youtu.be/" in value:
        return "youtube"
    if "bilibili.com/" in value or "b23.tv/" in value:
        return "bilibili"
    if any(token in value for token in [
        "instagram.com/",
        "instagr.am/",
        "cdninstagram.com/",
    ]):
        return "instagram"
    if any(token in value for token in [
        "douyin.com/",
        "iesdouyin.com/",
        "v.douyin.com/",
        "aweme.snssdk.com/aweme/v1/play",
        "/aweme/v1/play/",
        "/aweme/v1/playwm/",
        "douyinvod.com/",
        ".zjcdn.com/",
        "douyincdn.com/",
        "byteimg.com/",
        "douyinpic.com/",
    ]):
        return "douyin"
    if "xchina" in value:
        return "xchina"
    return "generic"


def prefers_best_stream(url: Optional[str]) -> bool:
    return detect_platform(url) in {"x", "youtube", "bilibili", "douyin", "instagram"}


def dedupe_keep_order(items: list[str]) -> list[str]:
    seen = set()
    result = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def dedupe_stream_options(items: list[dict]) -> list[dict]:
    seen = set()
    result = []
    for item in items:
        url = item.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        result.append(item)
    return result


def is_probably_audio_only_format(fmt: dict) -> bool:
    if not isinstance(fmt, dict):
        return False
    width = fmt.get("width")
    height = fmt.get("height")
    resolution = str(fmt.get("resolution") or "").lower()
    vcodec = str(fmt.get("vcodec") or "").lower()
    acodec = str(fmt.get("acodec") or "").lower()
    format_note = str(fmt.get("format_note") or "").lower()
    format_id = str(fmt.get("format_id") or "").lower()
    ext = str(fmt.get("ext") or "").lower()
    url = str(fmt.get("url") or "").lower()

    if width or height:
        return False
    if vcodec and vcodec not in {"none", "null", "unknown"}:
        return False
    if resolution == "audio only":
        return True
    if "audio" in format_note or "audio" in format_id:
        return True
    if "/mp4a/" in url:
        return True
    if acodec and acodec not in {"none", "null", "unknown"} and ext in {"m4a", "mp3", "aac"}:
        return True
    return False


def extract_title_from_html(html: str) -> Optional[str]:
    meta_candidates = []
    other_candidates = []

    generic_markers = [
        "想爱爱就上有爱爱",
        "uaa.com｜有爱爱",
        "在线观看 | UAA视频",
        "有爱爱为您提供优质的成人内容",
    ]

    failure_title_markers = [
        "javascript is not available",
        "please enable javascript",
        "something went wrong, but don’t fret",
        "something went wrong, but don't fret",
        "x.com",
        "twitter",
    ]

    suffix_patterns = [
        r"\s*[|｜]\s*51吃瓜网.*$",
        r"\s*[|｜]\s*UAA视频\s*$",
        r"\s*[|｜]\s*有爱爱\s*$",
        r"\s*[|｜]\s*抖音\s*$",
        r"\s*[|｜]\s*西瓜视频\s*$",
        r"\s*[-—–]\s*YouTube\s*$",
        r"\s*[-—–]\s*Bilibili\s*$",
    ]

    def collect_meta_title_candidates(source_html: str) -> list[str]:
        candidates = []
        for tag in re.findall(r"<meta\b[^>]*>", source_html, re.IGNORECASE):
            attrs = {
                key.lower(): value
                for key, _, value in re.findall(
                    r"([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*([\"'])(.*?)\2",
                    tag,
                    re.IGNORECASE | re.DOTALL,
                )
            }
            meta_key = (attrs.get("property") or attrs.get("name") or "").strip().lower()
            if meta_key in {"og:title", "twitter:title", "title"}:
                content = (attrs.get("content") or "").strip()
                if content:
                    candidates.append(content)
        return candidates

    def clean_title(raw: str) -> str:
        title = unescape(re.sub(r"<[^>]+>", " ", raw or ""))
        title = title.replace("\u200b", " ").replace("\xa0", " ")
        title = re.sub(r"[\r\n\t]+", " ", title)
        title = re.sub(r"\s+", " ", title).strip(" \t\r\n-_|｜")
        for suffix_pat in suffix_patterns:
            title = re.sub(suffix_pat, "", title, flags=re.IGNORECASE).strip(" \t\r\n-_|｜")
        return title

    def is_noise_title(title: str) -> bool:
        normalized = re.sub(r"\s+", " ", str(title or "")).strip().lower()
        if not normalized:
            return True
        return any(marker in normalized for marker in failure_title_markers)

    for match in collect_meta_title_candidates(html):
        title = clean_title(match)
        if title:
            meta_candidates.append(title)

    for match in re.findall(r'<h1[^>]*>(.*?)</h1>', html, re.IGNORECASE | re.DOTALL):
        title = clean_title(match)
        if title:
            other_candidates.append(title)

    for match in re.findall(r'<title>(.*?)</title>', html, re.IGNORECASE | re.DOTALL):
        title = clean_title(match)
        if title:
            other_candidates.append(title)

    candidates = meta_candidates + other_candidates
    if not candidates:
        return None

    non_generic = [
        title for title in candidates
        if not any(marker in title for marker in generic_markers) and not is_noise_title(title)
    ]
    if meta_candidates:
        preferred = [
            title for title in dedupe_keep_order(meta_candidates)
            if not any(marker in title for marker in generic_markers) and not is_noise_title(title)
        ]
        if preferred:
            preferred.sort(key=lambda x: (len(x) >= 4, len(x)), reverse=True)
            return preferred[0]
    pool = dedupe_keep_order(non_generic or [title for title in candidates if not is_noise_title(title)] or candidates)
    pool.sort(key=lambda x: (len(x) >= 4, len(x)), reverse=True)
    chosen = pool[0]
    return None if is_noise_title(chosen) else chosen


def extract_xchina_author(html: str) -> Optional[str]:
    # 从 xchina 视频页面提取作者名（模特/女优）
    # 新版 xchina.co 页面结构：JSON-LD "actor":[{"@type":"Person","name":"..."}] 最可靠
    for block in re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.IGNORECASE | re.DOTALL):
        try:
            data = json.loads(block.strip())
        except Exception:
            continue
        for item in (data if isinstance(data, list) else [data]):
            if not isinstance(item, dict):
                continue
            actors = item.get("actor") or item.get("actors")
            if isinstance(actors, dict):
                actors = [actors]
            if isinstance(actors, list):
                for actor in actors:
                    if isinstance(actor, dict):
                        name = str(actor.get("name") or "").strip()
                        if name:
                            return name
                    elif isinstance(actor, str) and actor.strip():
                        return actor.strip()

    # 页面作者链接：<a href="/video-person/223">…半碗奶盖</a>
    m = re.search(
        r'<a[^>]*href=["\']/video-person/[^"\']*["\'][^>]*>(.*?)</a>',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        author = unescape(re.sub(r"<[^>]+>", " ", m.group(1)))
        author = re.sub(r"\s+", " ", author).strip()
        if author and not _looks_like_site_brand(author):
            return author

    # 旧版页面：<a class="model-item">作者</a> / <div class="model-item">作者</div>
    m = re.search(r'<a[^>]*class=["\'][^"\']*model-item[^"\']*["\'][^>]*>([^<]+)</a>', html, re.IGNORECASE)
    if m:
        author = m.group(1).strip()
        if author:
            return author
    m = re.search(r'<div class="model-item"[^>]*>([^<]+)</div>', html, re.IGNORECASE)
    if m:
        author = m.group(1).strip()
        if author:
            return author

    # 最后兜底：meta description 形如「标题，系列，作者，时长 33:09，2026-10-19 发布」
    for meta in re.findall(r'<meta\b[^>]*(?:name|property)=["\'](?:description|og:description)["\'][^>]*>', html, re.IGNORECASE):
        content = re.search(r'content=["\'](.*?)["\']', meta, re.IGNORECASE | re.DOTALL)
        if not content:
            continue
        text = unescape(content.group(1))
        m = re.search(r'[，,]\s*([^，,]{1,40})\s*[，,]\s*时长', text)
        if m:
            author = m.group(1).strip()
            if author and not _looks_like_site_brand(author):
                return author
    return None


# 下载文件名里不该残留的站点品牌词（按长度倒序匹配，避免短词先吃掉长词）
DEFAULT_SITE_NAME_SUFFIXES = [
    "小黄书", "xchina", "51吃瓜网", "51吃瓜", "uaa视频", "有爱爱",
    "糖心vlog", "海角社区", "黑料网", "91porn", "91自拍", "吃瓜网",
    "香蕉视频", "香蕉tv", "麻豆视频", "javbus", "javdb", "missav",
]

# 番号：XJX-0615 / ABF380 / HEYZO-2706 这类，标题尾部的「（番号）」不是标题内容
CODE_TOKEN_RE = re.compile(r"^[A-Za-z]{2,8}[-_ ]?\d{2,7}(?:[-_][A-Za-z]{1,3})?$")
CODE_BRACKET_PATTERNS = [
    re.compile(r"\s*[（(\[【［]\s*([^（()）\[\]【】［］]{3,24})\s*[)）\]】］]\s*$"),
]

# 标题尾巴上的「状态词」，不是标题内容（UAA 等站写成「标题 - 在线观看 | UAA视频」）
DEFAULT_TITLE_NOISE_SUFFIXES = [
    "高清在线观看", "免费在线观看", "手机在线观看", "在线观看免费",
    "视频在线观看", "在线观看", "在线播放", "免费播放", "高清播放",
    "高清完整版", "完整版", "在线看",
]


def site_name_suffixes() -> list[str]:
    """站点品牌词列表：config.site_name_suffixes 可覆盖（列表或逗号分隔字符串）。"""
    try:
        raw = load_config().get("site_name_suffixes")
    except Exception:
        raw = None
    if isinstance(raw, str):
        names = [part.strip() for part in re.split(r"[,，\s]+", raw) if part.strip()]
    elif isinstance(raw, (list, tuple)):
        names = [str(part).strip() for part in raw if str(part).strip()]
    else:
        names = []
    return names or DEFAULT_SITE_NAME_SUFFIXES


def _site_suffix_patterns(names: list[str]) -> list[re.Pattern]:
    tokens = sorted({n for n in names if n}, key=len, reverse=True)
    if not tokens:
        return []
    brand = "|".join(re.escape(token) for token in tokens)
    # 允许一个尾段里连写多个品牌词，如「- 小黄书 xChina」
    tail = rf"(?:{brand})(?:\s+(?:{brand}))*"
    return [
        re.compile(rf"\s*[-–—|｜:：]\s*{tail}\s*$", re.IGNORECASE),
        re.compile(rf"\s*[（(]\s*{tail}\s*[)）]\s*$", re.IGNORECASE),
        re.compile(rf"\s*{tail}\s*$", re.IGNORECASE),
    ]


def strip_site_name_suffixes(title: Optional[str], names: Optional[list[str]] = None) -> Optional[str]:
    """去掉标题尾部站点品牌段（「- 小黄书 xChina」「| 51吃瓜网」）和状态词（「- 在线观看」），只削尾部。"""
    text = str(title or "").strip()
    if not text:
        return title
    patterns = _site_suffix_patterns(names or site_name_suffixes()) + _site_suffix_patterns(DEFAULT_TITLE_NOISE_SUFFIXES)
    for _ in range(8):
        before = text
        for pattern in patterns:
            stripped = pattern.sub("", text)
            stripped = stripped.strip(" \t\r\n-–—|｜:：_")
            # 全被削空说明整条标题就是站点名，保留原文
            if stripped and stripped != text:
                text = stripped
        if text == before:
            break

    # 尾部番号：「（XJX-0615）」「［ABF-380］」「 - HEYZO-2706」
    for _ in range(4):
        before = text
        for pattern in CODE_BRACKET_PATTERNS:
            match = pattern.search(text)
            if match and CODE_TOKEN_RE.match(match.group(1).strip()):
                stripped = text[: match.start()].strip(" \t\r\n-–—|｜:：_")
                if stripped:
                    text = stripped
        match = re.search(r"\s*[-–—|｜]\s*([A-Za-z]{2,8}[-_ ]?\d{2,7}(?:[-_][A-Za-z]{1,3})?)\s*$", text)
        if match and CODE_TOKEN_RE.match(match.group(1)):
            stripped = text[: match.start()].strip(" \t\r\n-–—|｜:：_")
            if stripped:
                text = stripped
        if text == before:
            break
    return text


def _looks_like_site_brand(value: str) -> bool:
    normalized = re.sub(r"\s+", "", str(value or "")).lower()
    if not normalized:
        return True
    for name in site_name_suffixes():
        key = re.sub(r"\s+", "", name).lower()
        if key and normalized == key:
            return True
    return False


_STREAM_BAD_CHARS = re.compile(r"""[\s"'\\<>{},]""")


_URL_BAD_CHARS = re.compile(r"""[\s"'\\<>{}]""")


def _is_clean_http_url(url: str) -> bool:
    """必须是干净 URL：http(s) 开头、长度合理、不含引号/尖括号/空白等危险字符。

    不限制逗号：直链媒体/图床 URL 的 path 或 query 合法地可能包含逗号。
    """
    if not url or len(url) > 2048:
        return False
    if not re.match(r"^https?://", url, re.I):
        return False
    return not _URL_BAD_CHARS.search(url)


def _is_clean_stream_url(url: str) -> bool:
    """播放地址必须是干净 URL 且为 m3u8：不含引号/反斜杠/逗号/空白，长度合理。"""
    return _is_clean_http_url(url) and "," not in url and ".m3u8" in url.lower()


def extract_m3u8_from_html(html: str, base_url: Optional[str] = None):
    r"""从页面提取 m3u8 地址。

    JSON 内嵌地址常写成 https:\/\/...，且同一段 JSON 里可能先出现图片地址。
    旧实现用 https?:\\/\\/.*?\.m3u8 跨字段匹配，会把“图片地址 + 整段 JSON”
    一起当成播放地址（ffmpeg 报 Invalid data found when processing input）。
    现在先归一化转义斜杠，只匹配不跨引号/空白的 URL，并把干净短地址排前面。
    """
    if not html:
        return []
    text = html.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")

    patterns = [
        r'''https?://[^"'\s>]+\.m3u8(?:\?[^"'\s>]*)?''',
        r'''"(//[^"']+\.m3u8(?:\?[^"']*)?)"''',
        r"""'(//[^']+\.m3u8(?:\?[^']*)?)'""",
        # 播放器常见的相对/根路径写法，例如 data-src="/hls/<id>/master.m3u8"
        r'''(?:data-src|data-url|data-playlist|data-video|data-source|src|href)\s*=\s*["']([^"']*\.m3u8[^"']*)["']''',
        r'''["']((?:\.{0,2}/|/)[^"'\s>]*\.m3u8(?:[^"'\s>]*)?)["']''',
    ]
    found = []
    for pat in patterns:
        for match in re.findall(pat, text, re.IGNORECASE):
            candidate = match if isinstance(match, str) else match[0]
            candidate = candidate.replace("\\/", "/").strip().rstrip("\\").rstrip(",")
            if candidate.startswith("//"):
                candidate = "https:" + candidate
            elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
                # 相对路径必须基于页面地址补全，否则下游会把它当成本地路径
                if not base_url:
                    continue
                candidate = urljoin(base_url, candidate)
            if _is_clean_stream_url(candidate):
                found.append(candidate)

    for raw_cfg in re.findall(r"data-config='([^']+)'", text, re.IGNORECASE):
        try:
            cfg = json.loads(raw_cfg)
            video = cfg.get("video") or {}
            candidate = video.get("url")
            if isinstance(candidate, str):
                candidate = candidate.replace("\\/", "/")
                if _is_clean_stream_url(candidate):
                    found.append(candidate)
        except Exception:
            pass

    # 干净的短地址优先（旧贪心匹配会产出超长垃圾串）
    unique = dedupe_keep_order(found)
    unique.sort(key=lambda u: (len(u), u.count("/")))
    return unique


def fetch_webpage_html(url: str, referer: Optional[str] = None, user_agent: Optional[str] = None, proxy: Optional[str] = None) -> str:
    headers = build_headers(referer, user_agent)
    proxies = build_proxies(proxy)
    html = ""
    try:
        resp = requests.get(url, headers=headers, proxies=proxies, timeout=(10, 30))
        resp.raise_for_status()
        html = resp.text or ""
        if html.strip():
            # 检测到 CF 盾 → 回退 trawl
            if TrawlClient.is_cf_shield(html):
                logger.debug(f"[fetch_webpage_html] CF shield detected, retrying via trawl: {url}")
                cf_html = TrawlClient.solve(url, referer, user_agent, proxy)
                if cf_html:
                    return cf_html
                logger.debug("[fetch_webpage_html] trawl fallback failed, returning original HTML")
            return html
    except Exception:
        pass

    # requests 失败 → 尝试 curl
    cmd = ["curl", "-L", "--max-time", "30"]
    if user_agent:
        cmd += ["-A", _sanitize_header_value(user_agent)]
    else:
        cmd += ["-A", "Mozilla/5.0"]
    if referer:
        cmd += ["-e", _sanitize_header_value(referer)]
    if proxy:
        cmd += ["-x", proxy]
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="ignore")
    if proc.returncode == 0 and proc.stdout.strip():
        curl_html = proc.stdout
        # curl 也检测 CF 盾
        if TrawlClient.is_cf_shield(curl_html):
            logger.debug(f"[fetch_webpage_html] CF shield detected (curl), retrying via trawl: {url}")
            cf_html = TrawlClient.solve(url, referer, user_agent, proxy)
            if cf_html:
                return cf_html
        return curl_html
    return html


def extract_twitter_fallback_streams(html: str) -> list[str]:
    patterns = [
        # video.twimg.com (传统视频域)
        r'https?://video\.twimg\.com/[^"\'\s>]+\.(?:m3u8|mp4)(?:\?[^"\'\s>]*)?',
        r'https?:\\/\\/video\.twimg\.com\\/.*?\.(?:m3u8|mp4)(?:[^"\\]*)?',
        # pbs.twimg.com 的视频（e.g., /ext_tw_video/.../pu/vid/.../abcd.mp4）
        r'https?://pbs\.twimg\.com/ext_tw_video/[^"\'\s>]+\.mp4(?:\?[^"\'\s>]*)?',
        r'https?:\\/\\/pbs\.twimg\.com\\/ext_tw_video\\/.*?\.mp4(?:[^"\\]*)?',
        # 通用 playbackUrl
        r'"playbackUrl"\s*:\s*"(https?:\\/\\/video\.twimg\.com\\/.*?(?:m3u8|mp4)(?:[^"\\]*)?)"',
        # variants 块
        r'"video_info".*?"variants"\s*:\s*\[(.*?)\]',
    ]
    found = []
    for pat in patterns[:4]:
        for match in re.findall(pat, html, re.IGNORECASE):
            candidate = match if isinstance(match, str) else match[0]
            candidate = candidate.replace('\\/', '/')
            found.append(candidate)

    # playbackUrl:patterns[4] 自带捕获组,直接提取(此前被误用在下面的 variants 循环里)
    for match in re.findall(patterns[4], html, re.IGNORECASE):
        candidate = match if isinstance(match, str) else match[0]
        found.append(candidate.replace('\\/', '/'))

    # video_info / variants 块:真正的 variants 正则是 patterns[5];旧代码误用 patterns[4],导致 [5] 成为死代码
    variants_blocks = re.findall(patterns[5], html, re.IGNORECASE | re.DOTALL)
    for block in variants_blocks:
        # Match both video.twimg.com and pbs.twimg.com
        for url in re.findall(r'https?:\\/\\/(?:video|pbs)\.twimg\.com\\/.*?(?:m3u8|mp4)(?:[^"\\]*)?', block, re.IGNORECASE):
            found.append(url.replace('\\/', '/'))

    # 过滤有效视频域
    cleaned = []
    for candidate in found:
        if not isinstance(candidate, str):
            continue
        if 'video.twimg.com/' in candidate or 'pbs.twimg.com/' in candidate:
            cleaned.append(candidate)
    return dedupe_keep_order(cleaned)



def extract_douyin_share_streams(html: str) -> tuple[list[str], list[dict]]:
    found = []
    options = []
    for match in re.finditer(r'"play_addr"\s*:\s*\{.*?"url_list"\s*:\s*\[(.*?)\]', html, re.IGNORECASE | re.DOTALL):
        block = match.group(1)
        urls = re.findall(r'"(https:\\u002F\\u002F[^"]+)"', block)
        for raw in urls:
            playwm = raw.replace('\\u002F', '/').replace('\\u0026', '&')
            play = playwm.replace('/playwm/', '/play/') if '/playwm/' in playwm else playwm
            preferred = play or playwm
            source = 'douyin-mobile-play' if preferred == play else 'douyin-mobile-playwm'
            if preferred and preferred not in found:
                found.append(preferred)
                options.append(build_stream_option(preferred, source=source))
    return dedupe_keep_order(found), dedupe_stream_options(options)


def extract_douyin_title_from_html(html: str) -> Optional[str]:
    patterns = [
        r'"desc"\s*:\s*"((?:\\.|[^"\\])+)"',
        r'"share_info"\s*:\s*\{.*?"share_desc"\s*:\s*"((?:\\.|[^"\\])+)"',
    ]

    def clean_text(raw: str) -> str:
        try:
            text = json.loads(f'"{raw}"')
        except Exception:
            text = raw.encode('utf-8', 'ignore').decode('unicode_escape', 'ignore')
        text = re.sub(r'\s+', ' ', str(text or '')).strip()
        return text

    for pat in patterns:
        for match in re.findall(pat, html, re.IGNORECASE | re.DOTALL):
            title = clean_text(match)
            if title:
                return title
    return None


def normalize_douyin_share_url(url: str) -> str:
    match = re.search(r'/video/(\d+)', url)
    if match:
        return f'https://www.iesdouyin.com/share/video/{match.group(1)}/'
    modal = re.search(r'[?&]modal_id=(\d+)', url)
    if modal:
        return f'https://www.iesdouyin.com/share/video/{modal.group(1)}/'
    return url


def probe_webpage(url: str, referer: Optional[str] = None, user_agent: Optional[str] = None, proxy: Optional[str] = None) -> dict:
    effective_ua = user_agent
    effective_url = url
    is_douyin = detect_platform(url) == 'douyin'
    if is_douyin:
        effective_url = normalize_douyin_share_url(url)
        if not effective_ua:
            effective_ua = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'
    html = fetch_webpage_html(effective_url, referer, effective_ua, proxy)
    streams = extract_m3u8_from_html(html, effective_url)
    stream_options = [{"url": s, "source": "html"} for s in streams]
    title = extract_title_from_html(html)
    author = None
    if 'xchina' in effective_url:
        author = extract_xchina_author(html)
    if is_douyin:
        dy_streams, dy_options = extract_douyin_share_streams(html)
        streams = dedupe_keep_order(streams + dy_streams)
        stream_options = dedupe_stream_options(stream_options + dy_options)
        title = extract_douyin_title_from_html(html) or title
    return {
        "streams": streams,
        "stream_options": stream_options,
        "title": title,
        "author": author,
    }


def parse_netscape_cookies(cookies_path: Optional[str]) -> dict:
    cookies = {}
    if not cookies_path:
        return cookies
    path = Path(cookies_path)
    if not path.exists():
        return cookies
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) >= 7:
            cookies[parts[5]] = parts[6]
    return cookies


def dig_first(value, predicate):
    if predicate(value):
        return value
    if isinstance(value, dict):
        for item in value.values():
            found = dig_first(item, predicate)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = dig_first(item, predicate)
            if found is not None:
                return found
    return None


def extract_x_images_from_graphql_payload(payload: dict) -> dict:
    result = {"title": None, "thumbnail": None, "images": [], "image_options": []}

    legacy = dig_first(payload, lambda x: isinstance(x, dict) and isinstance(x.get('extended_entities'), dict)) or {}
    extended = legacy.get('extended_entities') or {}
    media_list = extended.get('media') or []

    for media in media_list:
        if not isinstance(media, dict):
            continue
        media_type = str(media.get('type') or '').lower()
        image_url = media.get('media_url_https') or media.get('media_url')
        if media_type != 'photo' or not isinstance(image_url, str):
            continue
        result['thumbnail'] = result['thumbnail'] or image_url
        result['images'].append(image_url)
        result['image_options'].append({
            'url': image_url,
            'source': 'x-graphql-photo',
            'type': media_type,
            'width': media.get('original_info', {}).get('width') if isinstance(media.get('original_info'), dict) else None,
            'height': media.get('original_info', {}).get('height') if isinstance(media.get('original_info'), dict) else None,
        })

    note_tweet = dig_first(payload, lambda x: isinstance(x, dict) and (x.get('full_text') or x.get('text')))
    if isinstance(note_tweet, dict):
        result['title'] = note_tweet.get('full_text') or note_tweet.get('text')

    result['images'] = dedupe_keep_order(result['images'])
    return result


def extract_x_streams_from_graphql_payload(payload: dict) -> dict:
    result = {"title": None, "thumbnail": None, "author": None, "streams": [], "stream_options": [], "media_entries": []}

    # 提取作者/用户名
    core_result = dig_first(payload, lambda x: isinstance(x, dict) and isinstance(x.get('core'), dict) and isinstance(x.get('core').get('user_results'), dict)) or {}
    user_results = (core_result.get('core') or {}).get('user_results') or {}
    user_info = user_results.get('result') or {}
    legacy_user = user_info.get('legacy') or {}
    if legacy_user.get('name'):
        result['author'] = legacy_user['name']
    elif legacy_user.get('screen_name'):
        result['author'] = f"@{legacy_user['screen_name']}"

    legacy = dig_first(payload, lambda x: isinstance(x, dict) and isinstance(x.get('extended_entities'), dict)) or {}
    extended = legacy.get('extended_entities') or {}
    media_list = extended.get('media') or []

    for media_index, media in enumerate(media_list):
        if not isinstance(media, dict):
            continue
        media_type = str(media.get('type') or '').lower()
        if media_type not in {'video', 'animated_gif'}:
            continue
        result["thumbnail"] = result["thumbnail"] or media.get('media_url_https') or media.get('media_url')
        video_info = media.get('video_info') or {}
        variants = video_info.get('variants') or []
        media_options = []
        for variant in variants:
            variant_url = variant.get('url')
            if not isinstance(variant_url, str):
                continue
            if '.m3u8' not in variant_url and '.mp4' not in variant_url:
                continue
            bitrate = variant.get('bitrate')
            width = variant.get('width')
            height = variant.get('height')
            if (not width or not height) and isinstance(variant_url, str):
                size_match = re.search(r'/vid/[^/]+/(\d+)x(\d+)/', variant_url)
                if size_match:
                    width = int(size_match.group(1))
                    height = int(size_match.group(2))
            option = build_stream_option(variant_url, {
                'tbr': (float(bitrate) / 1000.0) if bitrate else None,
                'width': width,
                'height': height,
            }, source='x-graphql')
            media_options.append(option)

        if not media_options:
            continue

        media_info = {
            'streams': [item['url'] for item in media_options],
            'stream_options': media_options,
        }
        best_url = choose_best_stream_url(media_info)
        best_option = next((item for item in media_options if item.get('url') == best_url), media_options[0])
        media_entry = {
            'media_index': len(result['media_entries']),
            'tweet_media_index': media_index,
            'media_key': media.get('media_key') or media.get('id_str') or media.get('id'),
            'thumbnail': media.get('media_url_https') or media.get('media_url'),
            'streams': [item['url'] for item in media_options],
            'stream_options': dedupe_stream_options(media_options),
            'best_stream_url': best_option['url'],
            'best_stream_option': best_option,
        }
        result['media_entries'].append(media_entry)
        result['streams'].append(best_option['url'])
        result['stream_options'].append(best_option)

    note_tweet = dig_first(payload, lambda x: isinstance(x, dict) and (x.get('full_text') or x.get('text')))
    if isinstance(note_tweet, dict):
        result['title'] = note_tweet.get('full_text') or note_tweet.get('text')

    result['streams'] = dedupe_keep_order(result['streams'])
    result['stream_options'] = dedupe_stream_options(result['stream_options'])
    return result


def fetch_x_graphql_tweet_result(rest_id: str, cookies_path: Optional[str] = None, user_agent: Optional[str] = None, proxy: Optional[str] = None) -> dict:
    cookies = parse_netscape_cookies(cookies_path)
    ct0 = cookies.get('ct0')
    auth_token = cookies.get('auth_token')
    if not ct0 or not auth_token:
        raise RuntimeError('缺少 X 登录 cookies（ct0/auth_token）')

    variables = {
        'tweetId': str(rest_id),
        'withCommunity': False,
        'includePromotedContent': False,
        'withVoice': True,
    }
    features = {
        'responsive_web_graphql_exclude_directive_enabled': True,
        'verified_phone_label_enabled': False,
        'creator_subscriptions_tweet_preview_api_enabled': True,
        'responsive_web_graphql_timeline_navigation_enabled': True,
        'responsive_web_graphql_skip_user_profile_image_extensions_enabled': False,
        'premium_content_api_read_enabled': True,
        'communities_web_enable_tweet_community_results_fetch': True,
        'c9s_tweet_anatomy_moderator_badge_enabled': True,
        'responsive_web_grok_analyze_button_fetch_trends_enabled': False,
        'responsive_web_grok_analyze_post_followups_enabled': True,
        'responsive_web_jetfuel_frame': False,
        'responsive_web_grok_share_attachment_enabled': True,
        'responsive_web_grok_annotations_enabled': True,
        'articles_preview_enabled': True,
        'responsive_web_edit_tweet_api_enabled': True,
        'graphql_is_translatable_rweb_tweet_is_translatable_enabled': True,
        'view_counts_everywhere_api_enabled': True,
        'longform_notetweets_consumption_enabled': True,
        'responsive_web_twitter_article_tweet_consumption_enabled': True,
        'tweet_awards_web_tipping_enabled': False,
        'responsive_web_grok_show_grok_translated_post': False,
        'responsive_web_grok_analysis_button_from_backend': True,
        'creator_subscriptions_quote_tweet_preview_enabled': False,
        'freedom_of_speech_not_reach_fetch_enabled': True,
        'standardized_nudges_misinfo': True,
        'tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled': True,
        'longform_notetweets_rich_text_read_enabled': True,
        'longform_notetweets_inline_media_enabled': True,
        'responsive_web_media_download_video_enabled': False,
        'responsive_web_enhance_cards_enabled': False,
    }
    field_toggles = {
        'withArticleRichContentState': True,
        'withArticlePlainText': False,
        'withGrokAnalyze': False,
        'withDisallowedReplyControls': False,
    }
    endpoint = f'https://x.com/i/api/graphql/{X_TWEET_RESULT_BY_REST_ID_QUERY}/TweetResultByRestId'
    headers = {
        'authorization': X_GQL_BEARER,
        'x-csrf-token': ct0,
        'x-twitter-active-user': 'yes',
        'x-twitter-auth-type': 'OAuth2Session',
        'x-twitter-client-language': 'zh-cn',
        'user-agent': user_agent or DEFAULT_UA,
        'accept': '*/*',
        'referer': f'https://x.com/i/status/{rest_id}',
    }
    proxies = build_proxies(proxy)
    response = requests.get(
        endpoint,
        params={
            'variables': json.dumps(variables, separators=(',', ':')),
            'features': json.dumps(features, separators=(',', ':')),
            'fieldToggles': json.dumps(field_toggles, separators=(',', ':')),
        },
        headers=headers,
        cookies={
            'auth_token': auth_token,
            'ct0': ct0,
        },
        proxies=proxies,
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def extract_info_with_ytdlp(url: str, referer: Optional[str] = None, user_agent: Optional[str] = None, proxy: Optional[str] = None, cookies_path: Optional[str] = None) -> dict:
    cmd = [
        "yt-dlp",
        "--ignore-config",
        "-J",
        "--no-warnings",
        "--skip-download",
        "--socket-timeout",
        str(YTDLP_SOCKET_TIMEOUT),
    ]
    # Auto-set Referer for xchina if not provided
    effective_referer = referer
    if 'xchina' in (url or '').lower():
        effective_referer = effective_referer or 'https://www.xchina.co/'
    if effective_referer:
        cmd += ["--add-header", f"Referer:{_sanitize_header_value(effective_referer)}"]
    if user_agent:
        cmd += ["--add-header", f"User-Agent:{_sanitize_header_value(user_agent)}"]
    if proxy:
        cmd += ["--proxy", proxy]
    if cookies_path and Path(cookies_path).exists():
        cmd += ["--cookies", cookies_path]
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=YTDLP_INFO_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"yt-dlp 探测超时（>{YTDLP_INFO_TIMEOUT}s）") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "yt-dlp failed")
    return json.loads(proc.stdout)


def extract_info_with_ytdlp_flare(url: str, referer: Optional[str] = None, user_agent: Optional[str] = None, proxy: Optional[str] = None, cookies_path: Optional[str] = None) -> Optional[dict]:
    """
    yt-dlp 探测的 trawl 增强版。
    当 yt-dlp 失败且疑似 CF 盾时，先用 trawl 解析页面获得 cookies，
    然后注入到 yt-dlp 的 --cookies 参数中重试。
    """
    # 先正常尝试
    try:
        return extract_info_with_ytdlp(url, referer, user_agent, proxy, cookies_path)
    except Exception as exc:
        error_text = str(exc).lower()
        # 检查是否是 CF 相关问题
        if not any(kw in error_text for kw in ["cloudflare", "cf-", "challenge", "blocked", "captcha", "access denied", "http error 403"]):
            raise  # 不是 CF 问题，直接抛异常

        # 通过 trawl 获取有效 cookies
        logger.debug(f"[ytdlp-flare] CF detected ({error_text[:100]}), trying trawl: {url}")
        enabled, flare_url, timeout = _resolve_trawl_config()
        if not enabled or not flare_url:
            raise

        try:
            flare_payload = {"cmd": "request.get", "url": url, "maxTimeout": 60000}
            flare_proxy = proxy or TrawlClient.default_proxy()
            if flare_proxy:
                flare_payload["proxy"] = {"url": flare_proxy}
            resp = requests.post(
                f"{flare_url}/v1",
                json=flare_payload,
                timeout=(10, max(timeout, 60) + 20),
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") != "ok":
                raise RuntimeError(f"trawl status: {data.get('message', 'unknown')}")
        except Exception as e:
            raise RuntimeError(f"trawl failed: {e}") from e

        # 从 trawl 响应中提取 cookies
        solution = data.get("solution") or {}
        cookies_text = ""
        # trawl 可能返回 cookies 列表
        for cookie in solution.get("cookies") or []:
            name = cookie.get("name", "")
            value = cookie.get("value", "")
            domain = cookie.get("domain", "")
            # Netscape 格式要求 domain 以 . 开头
            if not domain.startswith("."):
                domain = "." + domain
            path = cookie.get("path", "/")
            expires = cookie.get("expires", 0)
            # trawl 的 expires 可能是秒级时间戳，转为 Unix timestamp
            # expires 可能是秒级时间戳，保持原值直传（旧版本这里有一句自赋值，是死代码）
            cookies_text += f"{domain}\tTRUE\t{path}\tFALSE\t{expires}\t{name}\t{value}\n"

        if not cookies_text:
            # 后备：从 HTML 中尝试提取 Set-Cookie
            html = solution.get("response") or ""
            for m in re.finditer(r'Set-Cookie:\s*([^;]+)', html, re.IGNORECASE):
                cookies_text += f".\tTRUE\t/\tFALSE\t0\t{m.group(1).split('=')[0].strip()}\t{m.group(1).strip()}\n"

        if not cookies_text:
            raise RuntimeError("trawl returned no cookies")

        # 写入临时 cookies 文件
        tmp_cookies = Path("/tmp") / f"trawl_{uuid.uuid4().hex[:8]}.txt"
        tmp_cookies.write_text("# Netscape HTTP Cookie File\n" + cookies_text, encoding="utf-8")
        try:
            return extract_info_with_ytdlp(url, referer, user_agent, proxy, str(tmp_cookies))
        finally:
            tmp_cookies.unlink(missing_ok=True)


def should_retry_youtube_without_cookies(error_text: str) -> bool:
    text = str(error_text or "").lower()
    return (
        "requested format is not available" in text
        or "sign in to confirm you're not a bot" in text
        or "use --cookies-from-browser or --cookies for the authentication" in text
    )


def should_hint_bilibili_cookies(error_text: str) -> bool:
    text = str(error_text or "").lower()
    return (
        "412" in text
        or "precondition failed" in text
        or "risk control" in text
        or "风控" in text
    )


def download_with_ytdlp(
    url: str,
    output_path: Path,
    referer: Optional[str] = None,
    user_agent: Optional[str] = None,
    proxy: Optional[str] = None,
    cookies_path: Optional[str] = None,
    progress_callback=None,
    should_cancel=None,
    force_mp4: bool = False,
):
    output_path.parent.mkdir(parents=True, exist_ok=True)

    ytdlp_output = output_path
    if force_mp4 and output_path.suffix.lower() == '.mp4':
        ytdlp_output = output_path.with_suffix('')

    progress_re = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
    size_re = re.compile(r"\[download\]\s+\d+(?:\.\d+)?%\s+of\s+([^\s]+)")
    speed_re = re.compile(r"at\s+([^\s]+)")
    speed_unit_re = re.compile(r"([\d.]+)\s*(B|KiB|MiB|GiB)/s")
    eta_re = re.compile(r"ETA\s+([0-9:]+)")

    def run_once(active_cookies_path: Optional[str]):
        cmd = [
            "yt-dlp",
            "--ignore-config",
            "--newline",
            "--progress",
            "--continue",
            "--no-playlist",
            "--concurrent-fragments",
            "4",
            "--retries",
            "10",
            "--fragment-retries",
            "10",
            "--restrict-filenames",
            "--socket-timeout",
            str(YTDLP_SOCKET_TIMEOUT),
            "-o",
            str(ytdlp_output),
        ]
        if force_mp4:
            # remux 只换容器不重编码；recode 会把整条视频重新压一遍
            cmd += ["--merge-output-format", "mp4", "--remux-video", "mp4"]
        # Auto-set Referer for xchina if not provided
        effective_referer = referer
        if 'xchina' in (url or '').lower():
            effective_referer = effective_referer or 'https://www.xchina.co/'
        if effective_referer:
            cmd += ["--add-header", f"Referer:{_sanitize_header_value(effective_referer)}"]
        if user_agent:
            cmd += ["--add-header", f"User-Agent:{_sanitize_header_value(user_agent)}"]
        if proxy:
            cmd += ["--proxy", proxy]
        if active_cookies_path and Path(active_cookies_path).exists():
            cmd += ["--cookies", active_cookies_path]
        cmd.append(url)

        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        lines = []
        last_progress = 8
        returncode = None

        # 读 stdout 必须放线程里：for line in process.stdout 是阻塞的，网络静默卡死时
        # 主线程永远走不到下面的取消/超时检查，一个卡死就永久占一个下载槽位
        # （同 ffmpeg 路径的做法：读线程 + queue + 滑动超时 + should_cancel）。
        _sliding_timeout = int(os.getenv("YTDLP_SLIDING_TIMEOUT", "600"))
        _line_q: "queue.Queue[Optional[str]]" = queue.Queue()

        def _pump_stdout(pipe) -> None:
            try:
                for raw in pipe:
                    _line_q.put(raw)
            except Exception:  # 管道被关等，按 EOF 处理
                pass
            finally:
                _line_q.put(None)

        if process.stdout is not None:
            threading.Thread(target=_pump_stdout, args=(process.stdout,), daemon=True,
                             name="ytdlp-progress").start()

        last_output_time = time.time()
        try:
            if process.stdout is not None:
                while True:
                    try:
                        raw_line = _line_q.get(timeout=5)
                    except queue.Empty:
                        # 静默期也要能取消 / 触发滑动超时
                        if should_cancel and should_cancel():
                            raise RuntimeError("下载已取消")
                        if time.time() - last_output_time > _sliding_timeout:
                            raise RuntimeError(
                                f"yt-dlp 下载超时（{max(1, _sliding_timeout // 60)} 分钟无输出）")
                        continue
                    if raw_line is None:
                        break
                    if should_cancel and should_cancel():
                        raise RuntimeError("下载已取消")
                    line = raw_line.rstrip()
                    if line:
                        lines.append(line)
                        last_output_time = time.time()
                    match = progress_re.search(line)
                    if match and progress_callback:
                        pct = max(8, min(99, int(float(match.group(1)))))
                        last_progress = pct
                        parts = []
                        size_match = size_re.search(line)
                        speed_match = speed_re.search(line)
                        eta_match = eta_re.search(line)
                        if size_match:
                            parts.append(f"总大小 {size_match.group(1)}")
                        if speed_match:
                            raw_speed = speed_match.group(1)
                            # 统一转为 MB/s
                            m = speed_unit_re.match(raw_speed)
                            if m:
                                val = float(m.group(1))
                                unit = m.group(2)
                                if unit == "KiB":
                                    val /= 1024.0
                                elif unit == "GiB":
                                    val *= 1024.0
                                parts.append(f"速度 {val:.2f} MB/s")
                            else:
                                parts.append(f"速度 {raw_speed}")
                        if eta_match:
                            parts.append(f"剩余 {eta_match.group(1)}")
                        status = f"已下载 {match.group(1)}%"
                        if parts:
                            status += " · " + " · ".join(parts)
                        progress_callback(pct, status)
                    elif progress_callback and line:
                        lower_line = line.lower()
                        if "destination:" in lower_line:
                            progress_callback(max(last_progress, 8), "已开始下载视频")
                        elif "merging formats into" in lower_line or "recoding video to" in lower_line:
                            progress_callback(99, "正在合并并转成 MP4")
            # stdout 已 EOF：等进程真正退出（整体兜底超时，语义同旧 process.wait）
            try:
                returncode = process.wait(timeout=YTDLP_DOWNLOAD_TIMEOUT)
            except subprocess.TimeoutExpired:
                try:
                    process.terminate()
                    process.wait(timeout=5)
                except (subprocess.TimeoutExpired, OSError):
                    process.kill()
                    process.wait()
                raise RuntimeError(f"yt-dlp 下载超时（>{YTDLP_DOWNLOAD_TIMEOUT}s）")
        finally:
            # 读取超时/取消路径已 raise，这里兜底回收进程，避免僵尸与永久占槽
            if process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=5)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        process.kill()
                        process.wait()
                    except Exception:
                        pass

        if returncode != 0:
            detail = "\n".join(lines[-80:]).strip() or f"yt-dlp exited with code {returncode}"
            raise RuntimeError(detail[-4000:])

    is_youtube = detect_platform(url) == "youtube"
    try:
        run_once(cookies_path)
    except Exception as exc:
        if is_youtube and cookies_path and Path(cookies_path).exists() and should_retry_youtube_without_cookies(str(exc)):
            if progress_callback:
                progress_callback(8, "YouTube cookies 可能失效，正在切换无 cookies 重试…")
            run_once(None)
        else:
            raise

    if progress_callback:
        progress_callback(100, "yt-dlp 下载完成")


def build_stream_option(url: str, meta: Optional[dict] = None, source: str = "unknown") -> dict:
    meta = meta or {}
    filesize = meta.get("filesize") or meta.get("filesize_approx")
    width = meta.get("width")
    height = meta.get("height")
    format_note = meta.get("format_note") or meta.get("format_id")
    duration = meta.get("duration")
    tbr = meta.get("tbr")
    acodec = meta.get("acodec")
    vcodec = meta.get("vcodec")
    return {
        "url": url,
        "source": source,
        "filesize": filesize,
        "width": width,
        "height": height,
        "resolution": f"{width}x{height}" if width and height else None,
        "format_note": format_note,
        "duration": duration,
        "tbr": tbr,
        "acodec": acodec,
        "vcodec": vcodec,
    }


def choose_best_stream_url(info: dict) -> Optional[str]:
    streams = info.get("streams") or []
    options = info.get("stream_options") or []
    if not streams:
        return None

    best_stream = streams[0]
    best_score = -1
    for stream in streams:
        option = next((item for item in options if item.get("url") == stream), {})
        width = int(option.get("width") or 0)
        height = int(option.get("height") or 0)
        pixels = width * height
        tbr = float(option.get("tbr") or 0)
        filesize = float(option.get("filesize") or option.get("filesize_approx") or 0)
        acodec = str(option.get("acodec") or "").lower()
        has_audio = int(acodec not in {"", "none", "null", "unknown"})
        score = has_audio * 10_000_000_000_000_000 + pixels * 1_000_000 + tbr * 1_000 + filesize
        if score > best_score:
            best_score = score
            best_stream = stream
    return best_stream


def choose_stream_url(info: dict, selected_url: Optional[str] = None, selected_index: Optional[int] = None) -> Optional[str]:
    streams = info.get("streams") or []
    if selected_url:
        for stream in streams:
            if stream == selected_url:
                return stream
        if ".m3u8" in selected_url:
            return selected_url
    if selected_index is not None and 0 <= selected_index < len(streams):
        return streams[selected_index]

    source_url = str(info.get("source_url") or "")
    if prefers_best_stream(source_url):
        return choose_best_stream_url(info)
    return streams[0] if streams else None


def extract_youtube_streams(meta: dict) -> tuple[list[str], list[dict]]:
    streams = []
    options = []
    for fmt in meta.get('formats', []) or []:
        fmt_url = fmt.get('url')
        if not isinstance(fmt_url, str):
            continue
        vcodec = str(fmt.get('vcodec') or 'none')
        if vcodec == 'none':
            continue
        width = fmt.get('width')
        height = fmt.get('height')
        ext = str(fmt.get('ext') or '')
        protocol = str(fmt.get('protocol') or '')
        if not width and not height and '.m3u8' not in fmt_url:
            continue
        if ext not in {'mp4', 'webm', 'm4v'} and '.m3u8' not in fmt_url and protocol not in {'https', 'http', 'm3u8_native', 'm3u8'}:
            continue
        streams.append(fmt_url)
        options.append(build_stream_option(fmt_url, fmt, source='yt-dlp-youtube'))
    return dedupe_keep_order(streams), dedupe_stream_options(options)


def extract_bilibili_streams(meta: dict) -> tuple[list[str], list[dict]]:
    streams = []
    options = []
    for fmt in meta.get('formats', []) or []:
        fmt_url = fmt.get('url')
        if not isinstance(fmt_url, str):
            continue
        vcodec = str(fmt.get('vcodec') or 'none')
        if vcodec == 'none':
            continue
        width = fmt.get('width')
        height = fmt.get('height')
        ext = str(fmt.get('ext') or '')
        protocol = str(fmt.get('protocol') or '')
        if not width and not height and '.m3u8' not in fmt_url:
            continue
        if ext not in {'mp4', 'flv', 'm4v', 'webm'} and '.m3u8' not in fmt_url and protocol not in {'https', 'http', 'm3u8_native', 'm3u8'}:
            continue
        streams.append(fmt_url)
        options.append(build_stream_option(fmt_url, fmt, source='yt-dlp-bilibili'))
    return dedupe_keep_order(streams), dedupe_stream_options(options)


def extract_douyin_streams(meta: dict) -> tuple[list[str], list[dict]]:
    streams = []
    options = []
    for fmt in meta.get('formats', []) or []:
        fmt_url = fmt.get('url')
        if not isinstance(fmt_url, str):
            continue
        vcodec = str(fmt.get('vcodec') or 'none')
        if vcodec == 'none':
            continue
        width = fmt.get('width')
        height = fmt.get('height')
        ext = str(fmt.get('ext') or '')
        protocol = str(fmt.get('protocol') or '')
        if not width and not height and '.m3u8' not in fmt_url:
            continue
        if ext not in {'mp4', 'flv', 'm4v', 'webm'} and '.m3u8' not in fmt_url and protocol not in {'https', 'http', 'm3u8_native', 'm3u8'}:
            continue
        streams.append(fmt_url)
        options.append(build_stream_option(fmt_url, fmt, source='yt-dlp-douyin'))
    return dedupe_keep_order(streams), dedupe_stream_options(options)


def extract_generic_ytdlp_streams(meta: dict) -> tuple[list[str], list[dict]]:
    streams = []
    options = []
    direct = meta.get("url")
    if isinstance(direct, str) and ".m3u8" in direct:
        streams.append(direct)
        options.append(build_stream_option(direct, meta, source="yt-dlp-direct"))
    for fmt in meta.get("formats", []) or []:
        fmt_url = fmt.get("url")
        if not isinstance(fmt_url, str) or ".m3u8" not in fmt_url:
            continue
        if is_probably_audio_only_format(fmt):
            continue
        streams.append(fmt_url)
        options.append(build_stream_option(fmt_url, fmt, source="yt-dlp-format"))
    return dedupe_keep_order(streams), dedupe_stream_options(options)


def is_instagram_image_candidate(url: str | None) -> bool:
    value = str(url or '').lower()
    if not value:
        return False
    # Exclude static assets and non-media resources
    if 'static.cdninstagram.com' in value or '/rsrc.php/' in value:
        return False
    return any(token in value for token in ('cdninstagram.com/', 'instagram.f', 'scontent-')) and any(ext in value for ext in ('.jpg', '.jpeg', '.png', '.webp'))


def normalize_instagram_media_url(url: str | None) -> Optional[str]:
    value = str(url or '').replace('\\/', '/').strip()
    return value or None


def extract_instagram_images(meta: dict) -> tuple[list[str], list[dict], list[dict]]:
    # Support Instagram carousel: multiple entries each with thumbnails
    entries = meta.get('entries')
    if isinstance(entries, list) and entries:
        all_images: list[str] = []
        all_options: list[dict] = []
        media_entries: list[dict] = []
        seen_bases = set()
        for entry_index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            # Collect candidate image URLs from entry thumbnails and global thumbnail
            thumbnails = entry.get('thumbnails') or []
            url_candidates = []
            for item in thumbnails:
                if isinstance(item, dict):
                    url = item.get('url')
                    if url:
                        width = item.get('width')
                        height = item.get('height')
                        url_candidates.append((url, width, height, 'yt-dlp-instagram-entry'))
            # Entry-level thumbnail fallback
            if entry.get('thumbnail'):
                url_candidates.append((entry.get('thumbnail'), None, None, 'yt-dlp-instagram-entry'))
            # Deduplicate and normalize per entry, add to global lists
            for url, width, height, source in url_candidates:
                normalized = normalize_instagram_media_url(url)
                if not is_instagram_image_candidate(normalized):
                    continue
                parsed = urlsplit(normalized)
                base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                if base in seen_bases:
                    continue
                seen_bases.add(base)
                option = build_stream_option(normalized, {'width': width, 'height': height}, source=source)
                all_images.append(normalized)
                all_options.append(option)
                media_entries.append({
                    'media_index': len(media_entries),
                    'entry_index': entry_index,
                    'media_key': entry.get('id') or entry.get('display_id') or entry.get('webpage_url'),
                    'thumbnail': normalized,
                    'media_type': 'image',
                    'streams': [],
                    'stream_options': [],
                    'best_stream_url': None,
                    'best_stream_option': None,
                    'images': [normalized],
                    'image_options': [option],
                })
        if all_images:
            return all_images, all_options, media_entries

    # Fallback: single best image from top-level metadata
    candidates = []
    thumbnails = meta.get('thumbnails') or []
    for item in thumbnails:
        if isinstance(item, dict):
            url = item.get('url')
            if url:
                candidates.append((url, item.get('width'), item.get('height'), 'yt-dlp-instagram-thumbnail'))
    if meta.get('thumbnail'):
        candidates.append((meta.get('thumbnail'), None, None, 'yt-dlp-instagram-thumbnail'))
    if not candidates:
        return [], [], []
    best_url = None
    best_option = None
    best_area = -1
    for url, width, height, source in candidates:
        normalized = normalize_instagram_media_url(url)
        if not is_instagram_image_candidate(normalized):
            continue
        area = (int(width or 0) * int(height or 0))
        if area > best_area:
            best_area = area
            best_url = normalized
            best_option = build_stream_option(normalized, {'width': width, 'height': height}, source=source)
    if not best_url:
        return [], [], []
    media_entry = {
        'media_index': 0,
        'entry_index': 0,
        'media_key': meta.get('id') or meta.get('display_id') or meta.get('webpage_url'),
        'thumbnail': best_url,
        'media_type': 'image',
        'streams': [],
        'stream_options': [],
        'best_stream_url': None,
        'best_stream_option': None,
        'images': [best_url],
        'image_options': [best_option],
    }
    return [best_url], [best_option], [media_entry]


def extract_instagram_images_from_html(html: str) -> dict:
    result = {
        'title': extract_title_from_html(html),
        'thumbnail': None,
        'streams': [],
        'stream_options': [],
        'images': [],
        'image_options': [],
        'media_entries': [],
    }

    seen_bases = set()

    def push(image_url: str | None, source: str = 'instagram-meta-image'):
        normalized = normalize_instagram_media_url(image_url)
        if not is_instagram_image_candidate(normalized):
            return
        # Deduplicate by base URL (without query/fragment) to discard size variants and duplicates
        parsed = urlsplit(normalized)
        base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if base in seen_bases:
            return
        seen_bases.add(base)
        result['images'].append(normalized)
        option = {'url': normalized, 'source': source, 'type': 'image'}
        result['image_options'].append(option)
        result['thumbnail'] = result['thumbnail'] or normalized
        result['media_entries'].append({
            'media_index': len(result['media_entries']),
            'entry_index': len(result['media_entries']),
            'media_key': None,
            'thumbnail': normalized,
            'media_type': 'image',
            'streams': [],
            'stream_options': [],
            'best_stream_url': None,
            'best_stream_option': None,
            'images': [normalized],
            'image_options': [option],
        })

    for tag in re.findall(r'<meta\b[^>]*>', html, re.IGNORECASE):
        attrs = {}
        for key, _, value in re.findall(r"([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(['\"])(.*?)\2", tag, re.IGNORECASE | re.DOTALL):
            attrs[key.lower()] = value
        meta_key = (attrs.get('property') or attrs.get('name') or '').strip().lower()
        if meta_key in {'og:image', 'twitter:image'}:
            push(attrs.get('content'), source='instagram-meta-image')

    if not result['images']:
        for candidate in re.findall(r'https?:\\/\\/[^"\'\s<>]+', html, re.IGNORECASE):
            push(candidate.replace('\\/', '/'), source='instagram-html-raw-image')
        for candidate in re.findall(r'https?://[^"\'\s<>]+', html, re.IGNORECASE):
            push(candidate, source='instagram-html-raw-image')

    result['images'] = dedupe_keep_order(result['images'])
    result['image_options'] = dedupe_stream_options(result['image_options'])
    return result


def extract_x_images(meta: dict) -> tuple[list[str], list[dict]]:
    images = []
    options = []

    for entry in meta.get("thumbnails", []) or []:
        image_url = entry.get("url")
        if not isinstance(image_url, str) or not is_direct_image_url(image_url):
            continue
        image_id = str(entry.get("id") or "").lower()
        preference = float(entry.get("preference") or 0)
        if image_id and not any(token in image_id for token in {"orig", "large", "4096x4096", "2048x2048", "large jpg", "medium"}):
            if preference < 0:
                continue
        images.append(image_url)
        options.append({
            "url": image_url,
            "source": "yt-dlp-x-thumbnail",
            "type": "image",
            "width": entry.get("width"),
            "height": entry.get("height"),
            "preference": preference,
            "id": entry.get("id"),
        })

    return dedupe_keep_order(images), dedupe_stream_options(options)


def extract_x_streams(meta: dict) -> tuple[list[str], list[dict], list[dict]]:
    streams = []
    options = []
    media_entries = []

    entries = meta.get("entries") or []
    if isinstance(entries, list) and entries:
        for media_index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            entry_streams, entry_options, nested_entries = extract_x_streams(entry)
            chosen_streams = entry_streams
            chosen_options = entry_options
            if nested_entries:
                chosen_streams = [item.get("best_stream_url") for item in nested_entries if item.get("best_stream_url")]
                chosen_options = [item.get("best_stream_option") for item in nested_entries if isinstance(item.get("best_stream_option"), dict)]
                for nested in nested_entries:
                    item = dict(nested)
                    item["media_index"] = len(media_entries)
                    media_entries.append(item)
            elif chosen_streams:
                best_url = choose_best_stream_url({"streams": entry_streams, "stream_options": entry_options})
                best_option = next((item for item in entry_options if item.get("url") == best_url), entry_options[0])
                media_entries.append({
                    "media_index": len(media_entries),
                    "tweet_media_index": media_index,
                    "media_key": entry.get("id") or entry.get("display_id") or entry.get("webpage_url"),
                    "thumbnail": entry.get("thumbnail"),
                    "streams": entry_streams,
                    "stream_options": dedupe_stream_options(entry_options),
                    "best_stream_url": best_option.get("url"),
                    "best_stream_option": best_option,
                })
            streams.extend([s for s in chosen_streams if isinstance(s, str)])
            options.extend([opt for opt in chosen_options if isinstance(opt, dict)])
        return dedupe_keep_order(streams), dedupe_stream_options(options), media_entries

    direct = meta.get("url")
    if isinstance(direct, str) and direct and (".mp4" in direct or ".m3u8" in direct):
        if not is_probably_audio_only_format(meta):
            streams.append(direct)
            options.append(build_stream_option(direct, meta, source="yt-dlp-x-direct"))

    for fmt in meta.get("formats", []) or []:
        fmt_url = fmt.get("url")
        if not isinstance(fmt_url, str):
            continue
        if ".mp4" not in fmt_url and ".m3u8" not in fmt_url:
            continue
        if is_probably_audio_only_format(fmt):
            continue

        vcodec = str(fmt.get("vcodec") or "none").lower()
        if vcodec in {"none", "null", "unknown"}:
            continue

        # 过滤 video-only 格式（acodec 为 none/null/unknown），确保下载的视频有音频
        acodec = str(fmt.get("acodec") or "none").lower()
        if acodec in {"none", "null", "unknown"}:
            continue

        width = fmt.get("width")
        height = fmt.get("height")
        if (not width or not height) and isinstance(fmt_url, str):
            size_match = re.search(r"/vid/[^/]+/(\d+)x(\d+)/", fmt_url)
            if size_match:
                width = int(size_match.group(1))
                height = int(size_match.group(2))
                fmt = {**fmt, "width": width, "height": height}

        streams.append(fmt_url)
        options.append(build_stream_option(fmt_url, fmt, source="yt-dlp-x"))

    streams = dedupe_keep_order(streams)
    options = dedupe_stream_options(options)
    if streams:
        best_url = choose_best_stream_url({"streams": streams, "stream_options": options})
        best_option = next((item for item in options if item.get("url") == best_url), options[0])
        media_entries.append({
            "media_index": 0,
            "tweet_media_index": 0,
            "media_key": meta.get("id") or meta.get("display_id") or meta.get("webpage_url"),
            "thumbnail": meta.get("thumbnail"),
            "streams": streams,
            "stream_options": options,
            "best_stream_url": best_option.get("url"),
            "best_stream_option": best_option,
        })
        return [best_option.get("url")], [best_option], media_entries

    return streams, options, media_entries


def extract_platform_streams(platform: str, meta: dict) -> tuple[list[str], list[dict], list[dict]]:
    direct = meta.get("url")
    if platform == "x":
        return extract_x_streams(meta)
    if platform == "youtube":
        streams, options = extract_youtube_streams(meta)
        if isinstance(direct, str) and direct and direct not in streams and ('.googlevideo.com/' in direct or '.m3u8' in direct):
            streams.append(direct)
            options.append(build_stream_option(direct, meta, source="yt-dlp-youtube-direct"))
        return dedupe_keep_order(streams), dedupe_stream_options(options), []
    if platform == "bilibili":
        streams, options = extract_bilibili_streams(meta)
        if isinstance(direct, str) and direct and direct not in streams:
            streams.append(direct)
            options.append(build_stream_option(direct, meta, source="yt-dlp-bilibili-direct"))
        return dedupe_keep_order(streams), dedupe_stream_options(options), []
    if platform == "douyin":
        streams, options = extract_douyin_streams(meta)
        if isinstance(direct, str) and direct and direct not in streams:
            streams.append(direct)
            options.append(build_stream_option(direct, meta, source="yt-dlp-douyin-direct"))
        return dedupe_keep_order(streams), dedupe_stream_options(options), []
    if platform == "instagram":
        _, _, media_entries = extract_instagram_images(meta)
        return [], [], media_entries
    streams, options = extract_generic_ytdlp_streams(meta)
    return streams, options, []


def extract_x_status_id(url: str) -> Optional[str]:
    match = re.search(r'/status/(\d+)', url)
    return match.group(1) if match else None


def apply_stream_results(info: dict, streams: list[str], options: list[dict], selected_url: Optional[str] = None, selected_index: Optional[int] = None, extractor: Optional[str] = None):
    if not streams:
        return info
    info["streams"] = dedupe_keep_order((info.get("streams") or []) + streams)
    info["stream_options"] = dedupe_stream_options((info.get("stream_options") or []) + options)
    info["resolved_url"] = choose_stream_url(info, selected_url, selected_index)
    info["is_m3u8"] = True
    if extractor:
        info["extractor"] = extractor
    elif not info.get("extractor"):
        info["extractor"] = "yt-dlp"
    return info


def try_x_fallback_streams(url: str, info: dict, referer: Optional[str] = None, user_agent: Optional[str] = None, proxy: Optional[str] = None, cookies_path: Optional[str] = None) -> tuple[list[str], list[dict], list[str], list[dict], Optional[str]]:
    extra_streams = []
    extra_options = []
    extra_images = []
    extra_image_options = []
    extractor = None

    try:
        html = fetch_webpage_html(url, referer, user_agent, proxy)
        fallback_streams = [s for s in extract_twitter_fallback_streams(html) if ".m3u8" in s or ".mp4" in s]
        if fallback_streams:
            extra_streams.extend(fallback_streams)
            extra_options.extend([build_stream_option(s, source="twitter-fallback") for s in fallback_streams])
            if not info.get("title"):
                info["title"] = extract_title_from_html(html)
            return extra_streams, extra_options, extra_images, extra_image_options, extractor
    except Exception as html_exc:
        info["errors"].append(f"x-html fallback 失败：{html_exc}")

    rest_id = extract_x_status_id(url)
    if rest_id:
        try:
            payload = fetch_x_graphql_tweet_result(rest_id, cookies_path, user_agent, proxy)
            gql_info = extract_x_streams_from_graphql_payload(payload)
            gql_streams = gql_info.get('streams') or []
            gql_options = gql_info.get('stream_options') or []
            gql_media_entries = gql_info.get('media_entries') or []
            gql_images_info = extract_x_images_from_graphql_payload(payload)
            gql_images = gql_images_info.get('images') or []
            gql_image_options = gql_images_info.get('image_options') or []
            if gql_streams:
                extra_streams.extend(gql_streams)
                extra_options.extend(gql_options)
                if gql_media_entries:
                    info['media_entries'] = gql_media_entries
                info['title'] = info.get('title') or gql_info.get('title')
                info['thumbnail'] = info.get('thumbnail') or gql_info.get('thumbnail')
                info['author'] = info.get('author') or gql_info.get('author')
                extractor = 'x-graphql'
            if gql_images:
                extra_images.extend(gql_images)
                extra_image_options.extend(gql_image_options)
                info['title'] = info.get('title') or gql_images_info.get('title')
                info['thumbnail'] = info.get('thumbnail') or gql_images_info.get('thumbnail')
                info['author'] = info.get('author') or gql_info.get('author')
                extractor = extractor or 'x-graphql'
        except Exception as gql_exc:
            info['errors'].append(f"x-graphql fallback 失败：{gql_exc}")

    return extra_streams, extra_options, extra_images, extra_image_options, extractor


def _build_discover_stream_cache_key(
    url: str,
    referer: Optional[str],
    user_agent: Optional[str],
    proxy: Optional[str],
    selected_url: Optional[str],
    selected_index: Optional[int],
    cookies_path: Optional[str],
) -> tuple:
    cookie_mtime = None
    if cookies_path:
        try:
            cookie_mtime = Path(cookies_path).stat().st_mtime
        except Exception:
            cookie_mtime = None
    return (
        url,
        referer or "",
        user_agent or "",
        proxy or "",
        selected_url or "",
        selected_index,
        cookies_path or "",
        cookie_mtime,
    )


def _discover_stream_uncached(
    url: str,
    referer: Optional[str] = None,
    user_agent: Optional[str] = None,
    proxy: Optional[str] = None,
    selected_url: Optional[str] = None,
    selected_index: Optional[int] = None,
    cookies_path: Optional[str] = None,
) -> dict:
    info = {
        "source_url": url,
        "resolved_url": None,
        "title": None,
        "thumbnail": None,
        "is_m3u8": False,
        "extractor": None,
        "streams": [],
        "stream_options": [],
        "images": [],
        "image_options": [],
        "media_type": "video",
        "errors": [],
        "media_entries": [],
    }
    if is_m3u8_url(url):
        if not _is_clean_stream_url(url):
            # 直链 m3u8 地址含危险字符（<script>、引号等）或非 http 协议，不当作合法流，
            # 继续走探测，避免脏 URL 进入 streams 后被前端未转义渲染成 XSS。
            info["errors"].append("直链 m3u8 地址不合法（含危险字符或非 http 协议）")
        else:
            info.update({
                "resolved_url": url,
                "is_m3u8": True,
                "extractor": "direct",
                "streams": [url],
                "stream_options": [build_stream_option(url, source="direct")],
            })
            return info

    if is_direct_media_url(url):
        if not _is_clean_http_url(url):
            info["errors"].append("直链媒体地址不合法（含危险字符或非 http 协议）")
        else:
            info.update({
                "resolved_url": url,
                "is_m3u8": False,
                "extractor": "direct-media",
                "streams": [url],
                "stream_options": [build_stream_option(url, source="direct-media")],
            })
            return info

    if is_direct_image_url(url):
        info.update({
            "resolved_url": url,
            "is_m3u8": False,
            "extractor": "direct-image",
            "streams": [],
            "stream_options": [],
            "images": [url],
            "image_options": [{"url": url, "source": "direct-image", "type": "image"}],
            "media_type": "image",
        })
        return info

    try:
        page = probe_webpage(url, referer, user_agent, proxy)
        streams = page.get("streams") or []
        if page.get("title"):
            info["title"] = page["title"]
        if page.get("author"):
            info["author"] = page["author"]
        if streams:
            apply_stream_results(
                info,
                streams,
                page.get("stream_options") or [],
                selected_url,
                selected_index,
                extractor="html",
            )
    except Exception as exc:
        info["errors"].append(f"html 探测失败：{exc}")

    platform = detect_platform(url)
    is_youtube = platform == "youtube"
    try:
        meta = extract_info_with_ytdlp_flare(url, referer, user_agent, proxy, cookies_path)
    except Exception as exc:
        if is_youtube and cookies_path and Path(cookies_path).exists() and should_retry_youtube_without_cookies(str(exc)):
            info["errors"].append(f"yt-dlp 探测失败（带 cookies）：{exc}")
            try:
                meta = extract_info_with_ytdlp_flare(url, referer, user_agent, proxy, None)
            except Exception as exc2:
                info["errors"].append(f"yt-dlp 无 cookies 重试失败：{exc2}")
                meta = None
        else:
            info["errors"].append(f"yt-dlp 探测失败：{exc}")
            meta = None

    if meta is not None:
        info["title"] = meta.get("title") or info.get("title")
        info["thumbnail"] = meta.get("thumbnail")
        # 从 yt-dlp 元数据提取作者/上传者
        uploader = meta.get("uploader") or meta.get("channel") or meta.get("creator") or None
        if uploader:
            info["author"] = uploader

        extra_streams, extra_options, media_entries = extract_platform_streams(platform, meta)
        if platform == "x":
            extra_images, extra_image_options = extract_x_images(meta)
        elif platform == "instagram":
            extra_images, extra_image_options, media_entries_from_images = extract_instagram_images(meta)
            if media_entries_from_images:
                media_entries = media_entries_from_images
        else:
            extra_images, extra_image_options = [], []
        if media_entries:
            info["media_entries"] = media_entries
    else:
        extra_streams, extra_options, media_entries = [], [], []
        extra_images, extra_image_options = [], []

    if platform == "x" and not extra_streams:
        fallback_streams, fallback_options, fallback_images, fallback_image_options, fallback_extractor = try_x_fallback_streams(
            url,
            info,
            referer,
            user_agent,
            proxy,
            cookies_path,
        )
        extra_streams.extend(fallback_streams)
        extra_options.extend(fallback_options)
        extra_images.extend(fallback_images)
        extra_image_options.extend(fallback_image_options)
        if fallback_extractor:
            info["extractor"] = fallback_extractor

    if platform == "instagram" and not extra_streams and not extra_images:
        try:
            html = fetch_webpage_html(url, referer, user_agent or INSTAGRAM_FALLBACK_UA, proxy)
            fallback = extract_instagram_images_from_html(html)
            extra_images.extend(fallback.get('images') or [])
            extra_image_options.extend(fallback.get('image_options') or [])
            if fallback.get('media_entries'):
                info['media_entries'] = fallback.get('media_entries') or []
            if fallback.get('title') and not info.get('title'):
                info['title'] = fallback.get('title')
            if fallback.get('thumbnail') and not info.get('thumbnail'):
                info['thumbnail'] = fallback.get('thumbnail')
            if fallback.get('images'):
                info['extractor'] = 'instagram-html'
        except Exception as exc:
            info['errors'].append(f'instagram-html fallback 失败：{exc}')

    if extra_streams:
        apply_stream_results(
            info,
            extra_streams,
            extra_options,
            selected_url,
            selected_index,
            extractor=info.get("extractor") or "yt-dlp",
        )

    if extra_images:
        info["images"] = dedupe_keep_order((info.get("images") or []) + extra_images)
        info["image_options"] = dedupe_stream_options((info.get("image_options") or []) + extra_image_options)
        if info["images"] and not info.get("thumbnail"):
            info["thumbnail"] = info["images"][0]
        if not info.get("extractor"):
            info["extractor"] = "yt-dlp"

    if not info.get("resolved_url") and info.get("streams"):
        info["resolved_url"] = choose_stream_url(info, selected_url, selected_index)
        info["is_m3u8"] = True
        info["extractor"] = info.get("extractor") or "html"

    if not info.get("stream_options") and info.get("streams"):
        info["stream_options"] = [build_stream_option(s, source="fallback") for s in info["streams"]]

    if info.get("images") and not info.get("streams"):
        info["media_type"] = "image"
    else:
        info["media_type"] = "video"

    # 文件名/标题里去掉站点品牌尾巴（「- 小黄书 xChina」等）
    info["title"] = strip_site_name_suffixes(info.get("title"))

    # 页面过盾失败时的确定性兜底：xchina 的详情页现在是硬 CF 墙（403），
    # 但 hls 接口不设墙，直接用 video id 拼 master.m3u8 探一次，避免整条推送 404。
    # 页面被 CF 挡住时抓到的标题就是挑战页标题（"Just a moment..."），一律不能当文件名
    _t = (info.get("title") or "").strip()
    if _t and any(k in _t.lower() for k in ("just a moment", "attention required", "请稍候", "稍候")):
        info["title"] = ""

    if not info.get("streams") and not info.get("images"):
        fallback_hls = _xchina_hls_fallback(url, referer, proxy)
        if fallback_hls:
            if not (info.get("title") or "").strip():
                _m = re.search(r"xchina\.co/video/([A-Za-z0-9]+)", url or "", re.I)
                if _m:
                    info["title"] = f"xchina-{_m.group(1)}"
            info.update({
                "resolved_url": fallback_hls,
                "is_m3u8": True,
                "extractor": "xchina-hls",
                "streams": [fallback_hls],
                "stream_options": [build_stream_option(fallback_hls, source="xchina-hls")],
            })
            info["errors"].append("页面解析失败，已用 video id 直拼 hls")

    return info


def _xchina_hls_fallback(url: str, referer: Optional[str] = None,
                        proxy: Optional[str] = None) -> Optional[str]:
    """xchina 详情页过不了 CF 时的确定性兜底：用 video id 直拼 master.m3u8 并探活。

    实测（2026-12）：`xchina.co/video/<id>` 恒 403，`xchina.co/hls/<id>/master.m3u8` 200，
    且 hls 清单里的分片都带签名、mt 照常能下。探活失败就返回 None，维持原有 404 语义。
    """
    import re as _re
    match = _re.search(r"xchina\.co/video/([A-Za-z0-9]+)", url or "", _re.I)
    if not match:
        return None
    hls = f"https://xchina.co/hls/{match.group(1)}/master.m3u8"
    try:
        resp = requests.get(hls, headers=build_headers(referer or "https://xchina.co/", None),
                            proxies=build_proxies(proxy), timeout=(8, 15))
        if resp.status_code == 200 and (resp.text or "").lstrip().startswith("#EXTM3U"):
            return hls
    except Exception as exc:
        logger.debug("[xchina-hls] 兜底探测失败 %s：%s", hls, exc)
    return None


def discover_stream(
    url: str,
    referer: Optional[str] = None,
    user_agent: Optional[str] = None,
    proxy: Optional[str] = None,
    selected_url: Optional[str] = None,
    selected_index: Optional[int] = None,
    cookies_path: Optional[str] = None,
) -> dict:
    cache_key = _build_discover_stream_cache_key(
        url,
        referer,
        user_agent,
        proxy,
        selected_url,
        selected_index,
        cookies_path,
    )
    now = time.time()
    with _DISCOVER_STREAM_CACHE_LOCK:
        cached = _DISCOVER_STREAM_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return copy.deepcopy(cached[1])
        expired_keys = [key for key, value in _DISCOVER_STREAM_CACHE.items() if value[0] <= now]
        for key in expired_keys:
            _DISCOVER_STREAM_CACHE.pop(key, None)

    info = _discover_stream_uncached(
        url,
        referer,
        user_agent,
        proxy,
        selected_url,
        selected_index,
        cookies_path,
    )
    # 仅缓存成功的解析结果（有 streams 或有 images），失败不缓存以免阻塞重试
    has_result = bool(info.get("streams") or info.get("images"))
    if has_result:
        with _DISCOVER_STREAM_CACHE_LOCK:
            _DISCOVER_STREAM_CACHE[cache_key] = (now + DISCOVER_STREAM_CACHE_TTL, copy.deepcopy(info))
    return info


def ffmpeg_download(
    stream_url: str,
    output_path: Path,
    referer: Optional[str] = None,
    user_agent: Optional[str] = None,
    proxy: Optional[str] = None,
    progress_callback=None,
    should_cancel=None,
):
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # 防御：播放地址必须干净，否则 ffmpeg 只会报 "Invalid data found"
    if not stream_url or not re.match(r"^https?://", stream_url) or _STREAM_BAD_CHARS.search(stream_url):
        raise RuntimeError(f"播放地址非法（疑似把页面 JSON 当成 m3u8）：{str(stream_url)[:80]}")
    effective_referer = referer
    # Auto-set Referer for platforms that require it
    if 'xchina' in (stream_url or '').lower():
        effective_referer = effective_referer or 'https://www.xchina.co/'
    header_lines = []
    if user_agent:
        header_lines.append(f"User-Agent: {_sanitize_header_value(user_agent)}")
    if effective_referer:
        header_lines.append(f"Referer: {_sanitize_header_value(effective_referer)}")

    cmd = ["ffmpeg", "-y", "-loglevel", "warning"]
    if proxy:
        cmd += ["-http_proxy", proxy]
    if header_lines:
        cmd += ["-headers", "\r\n".join(header_lines) + "\r\n"]
    cmd += [
        "-allowed_extensions", "ALL",
        "-allowed_segment_extensions", "ALL",
        "-protocol_whitelist", "file,http,https,tcp,tls,crypto,httpproxy",
        "-http_persistent", "1",
        "-http_multiple", "1",
        "-seg_max_retry", "8",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_on_network_error", "1",
        "-reconnect_delay_max", "5",
        "-progress", "pipe:1",
        "-i", stream_url,
        "-c", "copy",
        "-max_muxing_queue_size", "1024",
        "-bsf:a", "aac_adtstoasc",
        "-movflags", "+faststart",
        str(output_path),
    ]

    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    progress_lines = []
    stats = {
        "out_time_ms": 0,
        "total_size": 0,
        "speed": "",
        "bitrate": "",
    }
    start_time = time.time()
    last_update_time = time.time()
    _SLIDING_TIMEOUT = int(os.getenv("FFMPEG_SLIDING_TIMEOUT", "180"))  # 3 分钟无更新则超时

    def emit_progress():
        if not progress_callback:
            return
        out_time_ms = int(stats.get("out_time_ms") or 0)  # 微秒
        total_size = int(stats.get("total_size") or 0)
        elapsed_s = max(0.1, time.time() - start_time)
        # out_time_ms 是微秒；按每 2s 视频 ≈ 1% 步进（8%-95%），短/长视频都可见
        pseudo_progress = max(8, min(95, 8 + out_time_ms // 2_000_000))
        parts = [f"视频进度 {out_time_ms / 1_000_000:.1f}s"]
        if total_size > 0:
            parts.append(f"已下载 {total_size / 1024 / 1024:.1f}MB")
        if total_size > 0 and elapsed_s > 0:
            speed_mb = total_size / 1024 / 1024 / elapsed_s
            parts.append(f"下载速度 {speed_mb:.2f} MB/s")
        progress_callback(pseudo_progress, "正在下载… " + " · ".join(parts))


    # 读 stdout 必须放在线程里：for line in process.stdout 是阻塞的，
    # 卡在这里时主线程永远走不到下面的超时/取消检查（网络静默卡死就没救了）。
    _line_q: "queue.Queue[Optional[str]]" = queue.Queue()

    def _pump_stdout(pipe) -> None:
        try:
            for raw in pipe:
                _line_q.put(raw)
        except Exception:  # 管道被关掉等，按 EOF 处理
            pass
        finally:
            _line_q.put(None)

    if process.stdout is not None:
        threading.Thread(target=_pump_stdout, args=(process.stdout,), daemon=True,
                         name="ffmpeg-progress").start()

    try:
        if process.stdout is not None:
            while True:
                try:
                    raw = _line_q.get(timeout=5)
                except queue.Empty:
                    # 静默期也要能取消 / 触发滑动超时
                    if should_cancel and should_cancel():
                        raise RuntimeError("下载已取消")
                    if time.time() - last_update_time > _SLIDING_TIMEOUT:
                        raise RuntimeError(
                            f"ffmpeg 下载超时（{max(1, _SLIDING_TIMEOUT // 60)} 分钟无进度更新）")
                    continue
                if raw is None:
                    break
                if should_cancel and should_cancel():
                    raise RuntimeError("下载已取消")
                line = raw.strip()
                if not line:
                    continue
                progress_lines.append(line)
                if "=" in line:
                    key, value = line.split("=", 1)
                    if key in stats:
                        stats[key] = value
                if line.startswith("out_time_ms=") or line.startswith("total_size=") or line.startswith("bitrate=") or line.startswith("speed="):
                    last_update_time = time.time()
                    emit_progress()
                elif line == "progress=end":
                    if progress_callback:
                        progress_callback(99, "正在收尾封装…")
        # stdout 已 EOF：等进程真正退出（同样带滑动超时兜底）
        while True:
            ret = process.poll()
            if ret is not None:
                returncode = ret
                break
            if time.time() - last_update_time > _SLIDING_TIMEOUT:
                raise RuntimeError(
                    f"ffmpeg 下载超时（{max(1, _SLIDING_TIMEOUT // 60)} 分钟无进度更新）")
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                continue
    except KeyboardInterrupt:
        process.terminate()
        process.wait()
        raise
    finally:
        # 确保进程已回收，避免僵尸
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    if returncode != 0:
        detail = "\n".join(progress_lines[-80:]).strip()
        if not detail:
            detail = f"ffmpeg exited with code {returncode}"
        raise RuntimeError(detail[-4000:])

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("ffmpeg 返回成功但输出文件为空")


def _manifest_lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def _pick_variant(manifest_text: str, manifest_url: str) -> Optional[str]:
    """从 master playlist 里挑码率最高的 variant；没有变体就返回 None。"""
    lines = _manifest_lines(manifest_text)
    best = None  # (bandwidth, resolution_pixels, uri)
    pending = None
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF"):
            bw = re.search(r"BANDWIDTH=(\d+)", line)
            res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            bandwidth = int(bw.group(1)) if bw else 0
            pixels = int(res.group(1)) * int(res.group(2)) if res else 0
            pending = (bandwidth, pixels)
            continue
        if line.startswith("#"):
            continue
        if pending is not None:
            uri = urljoin(manifest_url, line)
            score = (pending[0], pending[1])
            if best is None or score > best[0]:
                best = (score, uri)
            pending = None
    return best[1] if best else None


def resolve_media_playlist(text: str, manifest_url: str, fetch=None) -> tuple[str, str]:
    """master playlist → 选最高码率 variant 并取回；普通媒体列表原样返回。

    旧实现不认 master，把 variant 地址当成"非标准分片"直接回退 ffmpeg，
    导致绝大多数 m3u8 站点（xchina 的 master.m3u8 就是这种）实际走的是慢速兼容下载。
    """
    lines = _manifest_lines(text)
    if not any(line.startswith("#EXT-X-STREAM-INF") for line in lines):
        return text, manifest_url
    # 分离音轨的 master（#EXT-X-MEDIA TYPE=AUDIO）合并需要 mux 两路，交给 ffmpeg
    if any(line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line.upper().replace(" ", "") for line in lines):
        raise RuntimeError("master 使用分离音轨，回退 ffmpeg")
    variant_url = _pick_variant(text, manifest_url)
    if not variant_url:
        raise RuntimeError("master playlist 里没有找到 variant")
    if fetch is None:
        raise RuntimeError("缺少 fetch 回调，无法解析 master")
    return fetch(variant_url), variant_url


def parse_simple_hls_manifest(manifest_text: str, manifest_url: str) -> dict:
    lines = _manifest_lines(manifest_text)
    if not lines or lines[0] != "#EXTM3U":
        raise RuntimeError("不是合法的 HLS manifest")

    init_url = None
    key_info = None
    for line in lines:
        if line.startswith("#EXT-X-KEY"):
            method_match = re.search(r"METHOD=([A-Za-z0-9-]+)", line)
            method = (method_match.group(1) if method_match else "").upper()
            if method in ("", "NONE"):
                continue
            if method != "AES-128":
                raise RuntimeError(f"HLS 加密方式 {method} 不支持，回退 ffmpeg")
            uri_match = re.search(r'URI="([^"]+)"', line)
            iv_match = re.search(r"IV=0x([0-9A-Fa-f]+)", line)
            if _AES_CIPHER is None:
                raise RuntimeError("缺少 pycryptodome，AES-128 加密流回退 ffmpeg")
            key_info = {
                "uri": urljoin(manifest_url, uri_match.group(1)) if uri_match else None,
                "iv": bytes.fromhex(iv_match.group(1)) if iv_match else None,
            }
        if line.startswith("#EXT-X-BYTERANGE"):
            raise RuntimeError("BYTERANGE HLS，回退 ffmpeg")
        if line.startswith("#EXT-X-MAP"):
            uri_match = re.search(r'URI="([^"]+)"', line)
            if uri_match:
                # fMP4 的初始化段：#EXT-X-MAP URI="init.mp4"，必须放在 concat 列表最前面
                init_url = urljoin(manifest_url, uri_match.group(1))

    segments = []
    extensions = set()
    expected_duration = 0.0
    pending_extinf = None
    for line in lines:
        if line.startswith("#EXTINF:"):
            try:
                pending_extinf = float(line.split(":", 1)[1].split(",")[0])
            except (IndexError, ValueError):
                pending_extinf = None
            continue
        if line.startswith("#"):
            continue
        segment_url = urljoin(manifest_url, line)
        path = urlparse(segment_url).path.lower()
        ext = os.path.splitext(path)[1]
        if ext not in {".ts", ".m4s", ".m4v", ".mp4", ".aac", ".jpeg", ".jpg"}:
            raise RuntimeError(f"非标准分片格式（{ext or '无扩展名'}），回退 ffmpeg")
        extensions.add(ext)
        segments.append(segment_url)
        if pending_extinf is not None:
            expected_duration += pending_extinf
            pending_extinf = None

    if not segments:
        raise RuntimeError("manifest 中没有可下载分片")

    return {
        "segments": segments,
        "init": init_url,
        "is_fmp4": bool(init_url) or ".m4s" in extensions,
        "ext": sorted(extensions)[0] if extensions else ".ts",
        "extensions": sorted(extensions),
        "key": key_info,
        "duration": expected_duration,
    }


def _escape_concat_path(path: Path) -> str:
    """ffmpeg concat 列表用单引号包裹，路径里的单引号必须转义，否则整条命令失效。"""
    return path.as_posix().replace("'", "'\\''")


# TS 合片用的临时拼接文件名：放在 .parts 目录内，名字避开 {index:06d}{ext} 分片命名，
# 并在续传 existing 扫描里显式排除，避免被当成已下载分片复用。
_MERGED_TS_NAME = "merged_cat.ts"


def _compute_segment_iv(key_info: dict | None, index: int) -> bytes:
    """HLS AES-128 分片 IV：清单声明 IV 时用它，否则按规范用 media sequence number。

    index 与 pending 列表的分片编号一致：首个媒体分片 index=1，规范要求其
    media sequence 为 0，故无 IV 时用 (index - 1)。init 段 index=0 不加密，
    max(0, ...) 兜底保持 0。局限：若清单显式声明非 0 的 MEDIA-SEQUENCE，
    本实现未读取该值修正，会偏离规范。
    """
    if key_info and key_info.get("iv"):
        return key_info["iv"]
    return max(0, index - 1).to_bytes(16, "big")


def _decrypt_aes128(payload: bytes, key: bytes, iv: bytes) -> bytes:
    """HLS AES-128-CBC 分片解密（key 通常 16 字节，IV 缺失时用分片序号）。"""
    if _AES_CIPHER is None:
        raise RuntimeError("缺少 pycryptodome，无法解密 AES-128 分片")
    if not payload:
        return payload
    if len(payload) % 16:
        raise RuntimeError("AES 分片长度不是 16 的整数倍")
    data = _AES_CIPHER.new(key, _AES_CIPHER.MODE_CBC, iv[:16].rjust(16, b"\x00")).decrypt(payload)
    # 去掉 PKCS7 填充（末尾无效的 ts 垃圾会让 ffmpeg 报错）
    pad = data[-1] if data else 0
    if 1 <= pad <= 16 and data.endswith(bytes([pad]) * pad):
        data = data[:-pad]
    return data


def _cleanup_leftover_tmp(tmp_dir: Path) -> int:
    """删除 .parts 目录里上次进程被杀留下的 .tmp 半截文件，返回删除数量。

    仅清理本 job 自己的 .parts 目录（调用时机在 job 启动、无并发写），不影响其它 job。
    """
    removed = 0
    for leftover in tmp_dir.iterdir():
        if leftover.is_file() and leftover.name.endswith(".tmp"):
            try:
                leftover.unlink(missing_ok=True)
                removed += 1
            except OSError:
                logger.warning(f"[aggressive] 清理残留 .tmp 失败：{leftover}")
    return removed


def aggressive_hls_download(
    manifest_url: str,
    output_path: Path,
    referer: Optional[str] = None,
    user_agent: Optional[str] = None,
    proxy: Optional[str] = None,
    progress_callback=None,
    should_cancel=None,
    segment_workers: int | None = None,
):
    effective_referer = referer
    # Auto-set Referer for platforms that require it
    if 'xchina' in (manifest_url or '').lower():
        effective_referer = effective_referer or 'https://www.xchina.co/'

    session = requests.Session()
    session.headers.update(build_headers(effective_referer, user_agent))
    session.proxies.update(build_proxies(proxy) or {})

    def fetch_text(url: str) -> str:
        resp = session.get(url, timeout=(15, 60))
        resp.raise_for_status()
        return resp.text

    manifest_text = fetch_text(manifest_url)
    # master playlist → 选最高码率 variant 再解析。
    # 旧实现不认 master，会把 variant 地址当“非标准分片”直接回退 ffmpeg。
    manifest_text, media_url = resolve_media_playlist(manifest_text, manifest_url, fetch=fetch_text)
    parsed = parse_simple_hls_manifest(manifest_text, media_url)
    segments = parsed["segments"]
    init_url = parsed.get("init")
    is_fmp4 = bool(parsed.get("is_fmp4"))
    segment_exts = set(parsed.get("extensions") or [parsed.get("ext") or ".ts"])
    # 纯 TS 分片走字节拼接；.m4s 走 fMP4 字节拼接；其它（.aac/.mp4 等）走 concat 回退。
    is_ts = (not is_fmp4) and segment_exts == {".ts"}
    key_info = parsed.get("key") or None
    total_segments = len(segments) + (1 if init_url else 0)

    aes_key = None
    if key_info and key_info.get("uri"):
        # AES-128 的 key 就在 manifest 同源上，走同一个 session 取（带 Referer/代理）
        key_resp = session.get(key_info["uri"], timeout=(15, 30))
        key_resp.raise_for_status()
        aes_key = key_resp.content
        if len(aes_key) not in (16, 24, 32):
            raise RuntimeError(f"AES key 长度异常（{len(aes_key)} 字节），回退 ffmpeg")
        logger.info("[aggressive] HLS 使用 AES-128 加密，分片将本地解密")

    if segment_workers is None:
        env_workers = os.getenv("AGGRESSIVE_SEGMENT_WORKERS", "").strip()
        if env_workers.isdigit() and int(env_workers) > 0:
            segment_workers = int(env_workers)
        elif total_segments >= 500:
            segment_workers = 16
        elif total_segments >= 240:
            segment_workers = 12
        elif total_segments >= 120:
            segment_workers = 8
        else:
            segment_workers = 6

    # 并发数常大于 requests 默认连接池（10），不放大就会不断丢弃连接重连，
    # 日志里表现为 "Connection pool is full, discarding connection"。
    adapter = HTTPAdapter(
        pool_connections=max(10, segment_workers),
        pool_maxsize=max(10, segment_workers + 6),
        max_retries=0,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    tmp_dir = output_path.parent / f".{output_path.stem}.parts"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    def part_name(index: int, url: str) -> str:
        ext = os.path.splitext(urlparse(url).path)[1].lower() or (".m4s" if is_fmp4 else ".ts")
        if ext not in {".ts", ".m4s", ".m4v", ".mp4", ".aac", ".jpg", ".jpeg"}:
            ext = ".m4s" if is_fmp4 else ".ts"
        return f"{index:06d}{ext}"

    init_path = tmp_dir / part_name(0, init_url) if init_url else None

    # 清理上次进程被杀留下的 .tmp 半截文件：本 job 启动时无并发写，直接删即可。
    _cleanup_leftover_tmp(tmp_dir)

    # 断点续传：上次失败留下的分片直接复用（写入是原子的，存在即完整）
    existing = {}
    for path in tmp_dir.iterdir():
        if path.is_file() and not path.name.endswith(".tmp") and path.name != "concat.txt" and path.name != _MERGED_TS_NAME and path.stat().st_size > 0:
            existing[path.name] = path.stat().st_size
    resumed_files = len(existing)
    resumed_bytes = sum(existing.values())
    if resumed_files:
        logger.info(f"[aggressive] 复用 {resumed_files} 个已下载分片（{resumed_bytes / 1024 / 1024:.1f}MB）")

    downloaded = resumed_files
    downloaded_bytes = resumed_bytes
    start_time = time.time()
    success = False
    cancelled = False
    merged_path: Optional[Path] = None

    def fetch_one(item):
        index, seg_url = item
        target = tmp_dir / part_name(index, seg_url)
        if target.name in existing:
            return index, target, existing[target.name], 0, True
        if time.time() - start_time > AGGRESSIVE_HLS_TIMEOUT:
            raise RuntimeError(f"激进模式总超时（>{AGGRESSIVE_HLS_TIMEOUT}s），已下载 {downloaded}/{total_segments} 分片")
        last_error = None
        for attempt in range(1, 6):
            try:
                seg_resp = session.get(seg_url, timeout=(15, 60))
                seg_resp.raise_for_status()
                payload = seg_resp.content
                expected = seg_resp.headers.get("content-length")
                if expected and expected.isdigit() and len(payload) != int(expected):
                    raise RuntimeError(f"分片长度不符（{len(payload)}/{expected}）")
                if not payload:
                    raise RuntimeError("分片内容为空")
                if aes_key:
                    # 先按密文校验长度，再解密（解密后因去填充会短一些）
                    iv = _compute_segment_iv(key_info, index)
                    payload = _decrypt_aes128(payload, aes_key, iv)
                # 原子写：先写 .tmp 再改名，进程被杀不会留下半截分片
                tmp_path = target.with_suffix(target.suffix + ".tmp")
                tmp_path.write_bytes(payload)
                os.replace(tmp_path, target)
                return index, target, len(payload), attempt, False
            except Exception as exc:
                last_error = exc
                if time.time() - start_time > AGGRESSIVE_HLS_TIMEOUT:
                    raise RuntimeError(f"激进模式总超时（>{AGGRESSIVE_HLS_TIMEOUT}s），已下载 {downloaded}/{total_segments} 分片")
                time.sleep(min(2 ** (attempt - 1), 8))
        raise RuntimeError(f"分片 {index} 重试 5 次仍失败: {last_error}")

    try:
        pending = [(index + 1, url) for index, url in enumerate(segments)]
        if init_url and init_path is not None and init_path.name not in existing:
            pending.insert(0, (0, init_url))

        with ThreadPoolExecutor(max_workers=segment_workers, thread_name_prefix="mt-seg") as executor:
            futures = [executor.submit(fetch_one, item) for item in pending]
            for future in as_completed(futures):
                if should_cancel and should_cancel():
                    cancelled = True
                    raise RuntimeError("下载已取消")
                _index, _seg_path, size, attempt, skipped = future.result()
                if not skipped:
                    downloaded += 1
                    downloaded_bytes += size
                if progress_callback:
                    elapsed = max(0.1, time.time() - start_time)
                    fresh_bytes = max(0, downloaded_bytes - resumed_bytes)
                    progress = max(8, min(95, int(downloaded / max(1, total_segments) * 95)))
                    notes = []
                    if resumed_files:
                        notes.append(f"续传 {resumed_files}")
                    if attempt > 1:
                        notes.append(f"重试 {attempt - 1} 次成功")
                    note = (" · " + " · ".join(notes)) if notes else ""
                    progress_callback(
                        progress,
                        f"激进模式下载中… 并发 {segment_workers} · 分片 {downloaded}/{total_segments} · "
                        f"已下载 {downloaded_bytes / 1024 / 1024:.1f}MB · 速度 {fresh_bytes / 1024 / 1024 / elapsed:.2f} MB/s{note}",
                    )

        ordered: list[Path] = []
        if init_path is not None:
            if not init_path.exists() or init_path.stat().st_size == 0:
                raise RuntimeError("fMP4 初始化段缺失")
            ordered.append(init_path)
        for index, url in enumerate(segments, start=1):
            path = tmp_dir / part_name(index, url)
            if not path.exists() or path.stat().st_size == 0:
                raise RuntimeError(f"分片 {index} 缺失，无法合并")
            ordered.append(path)

        total_bytes = sum(p.stat().st_size for p in ordered)

        if is_fmp4:
            # fMP4 的 .m4s 分片单独没有 moov/tfhd，ffmpeg concat 解不开（会产出几百字节的空文件）。
            # 正确做法是字节级拼接：init.mp4 + 各分片 = 一个合法的 fragmented MP4。
            with output_path.open("wb") as out_file:
                for part in ordered:
                    with part.open("rb") as fh:
                        shutil.copyfileobj(fh, out_file, 1024 * 1024)
        elif is_ts:
            # 糖心等 CDN 的 TS 分片带全局连续 PTS，但每个分片 audio 比 video 早约 0.2s，
            # 单片的 format duration 因此比 EXTINF 长约 0.2s。concat demuxer 会按每个文件
            # 的 format duration 给下一片加偏移，在每个分片边界留下约 0.2s 的 PTS 空洞，
            # 成片比期望长 ~5%。正确做法：把解密后的分片按字节顺序串联成单一 TS，再 remux，
            # 让 ffmpeg 沿连续 PTS 重写时间戳。
            merged_path = tmp_dir / _MERGED_TS_NAME
            with merged_path.open("wb") as out_file:
                for part in ordered:
                    with part.open("rb") as fh:
                        shutil.copyfileobj(fh, out_file, 1024 * 1024)
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-fflags", "+genpts",
                "-avoid_negative_ts", "make_zero",
                "-i", str(merged_path),
                "-c", "copy",
                "-bsf:a", "aac_adtstoasc",
                "-movflags", "+faststart",
                str(output_path),
            ]
            # remux 是纯拷贝，按吞吐给超时（30MB/s），别让大文件撞死线
            merge_timeout = max(300, int(total_bytes / (30 * 1024 * 1024)) + 120)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=merge_timeout)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or f"ffmpeg remux failed: {result.returncode}").strip()
                raise RuntimeError(detail[-4000:])
        else:
            # 非标准分片（.aac/.mp4/.jpeg 等）：保留 concat demuxer 回退，不破坏兼容。
            concat_file = tmp_dir / "concat.txt"
            concat_file.write_text(
                "".join(f"file '{_escape_concat_path(p)}'\n" for p in ordered), encoding="utf-8"
            )
            cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy"]
            cmd += ["-bsf:a", "aac_adtstoasc"]
            cmd += [
                "-fflags", "+genpts",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                str(output_path),
            ]
            # 合并是纯拷贝，按吞吐给超时（30MB/s），别让大文件撞死线
            concat_timeout = max(300, int(total_bytes / (30 * 1024 * 1024)) + 120)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=concat_timeout)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or f"ffmpeg concat failed: {result.returncode}").strip()
                raise RuntimeError(detail[-4000:])

        if not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError("合并完成但输出文件为空")

        # 产物自检：能解析出时长才算成功（fMP4 concat 出错时 ffmpeg 会返回 0 但只写几百字节）
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(output_path)],
            capture_output=True, text=True, timeout=60,
        )
        try:
            duration = float((probe.stdout or "").strip() or 0)
        except ValueError:
            duration = 0.0
        if duration <= 0:
            raise RuntimeError(f"合并产物无法解析（{output_path.stat().st_size} 字节）：{(probe.stderr or '').strip()[:300]}")

        # 分片完整性核对：manifest 的 EXTINF 合计 vs 合并后实际时长，双边检查。
        # 偏短可能是分片未拼接，偏长通常是分片边界时间戳空洞（如 concat demuxer 按 format
        # duration 加偏移）。留 max(20s, 5%) 容差吸收 TS 拼接的时间戳漂移。
        expected_duration = float(parsed.get("duration") or 0)
        if expected_duration > 0:
            delta = duration - expected_duration
            tolerance = max(20.0, expected_duration * 0.05)
            logger.info(
                "[aggressive] 合并完成：分片 %d（含初始化段时 %d）· 期望 %.1fs · 实际 %.1fs · 差 %+.1fs"
                % (len(segments), total_segments, expected_duration, duration, delta)
            )
            if abs(delta) > tolerance:
                direction = "偏长" if delta > 0 else "偏短"
                logger.warning(
                    "[aggressive] 合并产物%s %.1fs（期望 %.1fs / 实际 %.1fs），可能有分片未拼接或边界时间戳异常：%s"
                    % (direction, abs(delta), expected_duration, duration, output_path.name)
                )

        success = True
        if progress_callback:
            progress_callback(99, "激进模式收尾封装…")
    finally:
        session.close()
        # 临时拼接 .ts 是派生文件，无论成功/失败/取消都清理，避免被下次续传扫描误当分片。
        if merged_path is not None:
            try:
                merged_path.unlink(missing_ok=True)
            except Exception:
                pass
        # 失败时保留分片以便下次续传；成功或取消才清理
        if success or cancelled:
            for part in tmp_dir.glob("*"):
                try:
                    part.unlink()
                except Exception:
                    pass
            try:
                tmp_dir.rmdir()
            except Exception:
                pass
        elif tmp_dir.exists():
            logger.info(f"[aggressive] 下载中断，保留分片目录以便续传：{tmp_dir}")

def normalize_filename(name: str, max_bytes: int = 150) -> str:
    """
    标准化文件名，限制总长度（含扩展名）不超过 max_bytes 字节。
    默认 150 字节，为冲突后缀（如 " (1)"）留出空间。
    """
    raw = str(name or "").strip()
    if not raw:
        return "output.mp4"

    candidate = raw.replace("\u3000", " ")
    candidate = re.sub(r"\s+", " ", candidate).strip()

    suffix_match = re.search(r"(\.[A-Za-z0-9]{1,10})\s*$", candidate)
    suffix = suffix_match.group(1).lower() if suffix_match else ".mp4"
    stem = candidate[:-len(suffix)].strip() if suffix_match else candidate

    suffix = re.sub(r"[^A-Za-z0-9.]", "", suffix or "")
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix or ""):
        suffix = ".mp4"

    stem = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", stem)
    stem = re.sub(r"\s+", " ", stem)
    stem = re.sub(r"_+", "_", stem)
    stem = stem.strip(" ._")
    stem = re.sub(r"\.{2,}", ".", stem)

    # 预留空间给冲突后缀 " (N)"（最多 5 字符，如 " (999)"）
    reserved_for_suffix = 5
    max_stem_bytes = max(1, max_bytes - len(suffix.encode("utf-8")) - reserved_for_suffix)
    while stem and len(stem.encode("utf-8")) > max_stem_bytes:
        stem = stem[:-1].rstrip(" ._")

    if not stem:
        stem = "output"

    return f"{stem}{suffix.lower()}"


def build_media_proxy_url(proxy_prefix: str, target_url: str, referer: str | None = None, user_agent: str | None = None, proxy: str | None = None) -> str:
    parsed_target = urlparse(target_url)
    if parsed_target.netloc == "video.xchina.download" and parsed_target.path.startswith("/ts/"):
        target_url = parsed_target._replace(netloc="cdn.xchina.download").geturl()
        parsed_target = urlparse(target_url)
    # upload.xchina.io 的 CDN 地址原样使用即可，Referer 在下面统一补
    filename = Path(parsed_target.path).name or "segment.bin"
    safe_name = quote(filename, safe='._-')
    params = [f"target={quote(target_url, safe='')}"]
    if referer:
        params.append(f"referer={quote(referer, safe='')}")
    if user_agent:
        params.append(f"user_agent={quote(user_agent, safe='')}")
    if proxy:
        params.append(f"proxy={quote(proxy, safe='')}")
    separator = '&' if '?' in proxy_prefix else '?'
    return f"{proxy_prefix}{safe_name}{separator}{'&'.join(params)}"


def rewrite_m3u8_manifest(manifest_text: str, manifest_url: str, proxy_prefix: str, referer: str | None = None, user_agent: str | None = None, proxy: str | None = None) -> str:
    def _rewrite_uri(match):
        uri = match.group(1)
        if not uri or uri.startswith(("data:", "skd:")):
            return match.group(0)
        proxied = build_media_proxy_url(proxy_prefix, urljoin(manifest_url, uri), referer, user_agent, proxy)
        return f'URI="{proxied}"'

    lines = []
    for line in manifest_text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            # 所有带 URI="..." 的标签都要改写:EXT-X-KEY / EXT-X-SESSION-KEY /
            # EXT-X-MAP(fMP4 初始化段) / EXT-X-MEDIA(音轨、字幕) / EXT-X-PART / EXT-X-PRELOAD-HINT。
            # 只处理 EXT-X-KEY 时,fMP4 流会去请求相对路径 main.mp4,播放器拿不到目标地址直接失败。
            if 'URI="' in raw:
                line = re.sub(r'URI="([^"]*)"', _rewrite_uri, line)
            lines.append(line)
            continue
        abs_url = urljoin(manifest_url, raw)
        lines.append(build_media_proxy_url(proxy_prefix, abs_url, referer, user_agent, proxy))
    return "\n".join(lines)

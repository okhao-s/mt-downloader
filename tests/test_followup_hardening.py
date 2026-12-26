"""全局审查补漏：对外响应白名单、目录分配去 iterdir、直链媒体逗号 URL。"""
import asyncio
from pathlib import Path

import pytest

import app
import core


@pytest.fixture(autouse=True)
def _reset_jobs_state():
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()
    yield
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()


def _raw_job(**extra):
    job = {
        "id": "job-raw", "status": "queued", "progress": 0, "status_text": "排队中",
        "output": "x.jpg", "download_dir": "/tmp/x", "source_url": "https://example.com/p/1",
        "title": "T", "error": "", "retry_count": 0, "created_at": "2021-01-01T00:00:00Z",
        "updated_at": "2021-01-01T00:00:00Z", "started_at": None, "finished_at": None,
        "retry_of": "", "retried_by": "", "deleted": False,
        "callback_token": "secret-token", "callback_url": "http://cb",
        "proxy": "http://127.0.0.1:7890", "request_payload": {"links": [{"url": "u"}]},
        "wecom_to_user": "someone", "stream_url": "https://cdn/secret.m3u8",
        "image_urls": ["https://cdn/1.jpg"], "picture_subdir": "Sub",
    }
    job.update(extra)
    return job


def test_get_job_returns_public_view():
    with app.jobs_lock:
        app.jobs.append(_raw_job(id="j1"))
    result = asyncio.run(app.get_job("j1"))
    assert result["id"] == "j1" and result["status"] == "queued"
    for forbidden in ("callback_token", "callback_url", "proxy", "request_payload",
                      "wecom_to_user", "stream_url", "image_urls"):
        assert forbidden not in result


def test_picture_push_endpoint_sanitizes_job(monkeypatch):
    monkeypatch.setattr(app, "authorize_mt_request", lambda request: None)
    raw = _raw_job(id="pic1", picture_subdir="Sub", image_urls=["https://cdn/1.jpg", "https://cdn/2.jpg"])
    monkeypatch.setattr(app, "create_picture_push_job", lambda payload: raw)
    payload = app.PicturePushPayload(pageUrl="https://example.com/p/1",
                                     links=[{"url": "https://cdn/1.jpg"}])
    result = asyncio.run(app.picture_push(None, payload))
    assert result["accepted"] == 2
    assert result["download_dir"] == "photo/Sub"
    assert result["job"]["id"] == "pic1"
    for forbidden in ("request_payload", "callback_token", "proxy", "wecom_to_user"):
        assert forbidden not in result["job"]


def test_retry_job_return_is_sanitized(monkeypatch):
    source = _raw_job(
        id="old1", status="failed",
        request_payload={"pageUrl": "https://example.com/p/1", "pageTitle": "T",
                         "links": [{"url": "https://cdn/1.jpg"}]},
    )
    raw_new = _raw_job(id="new1", output="x.jpg", retry_of="old1", picture_subdir="Sub")
    with app.jobs_lock:
        app.jobs.append(source)
    monkeypatch.setattr(app, "create_picture_push_job", lambda payload, retry_of=None: raw_new)
    result = app.retry_job("old1")
    assert result["id"] == "new1"
    for forbidden in ("request_payload", "callback_token", "proxy", "wecom_to_user"):
        assert forbidden not in result
    assert source["status"] == "retried" and source["retried_by"] == "new1"


def test_allocate_output_name_avoids_iterdir_without_collision(tmp_path, monkeypatch):
    (tmp_path / "video.mp4").write_text("x", encoding="utf-8")

    def _boom(*args, **kwargs):
        raise AssertionError("allocate_output_name 不应再在锁内 iterdir 全目录")

    monkeypatch.setattr(Path, "iterdir", _boom)
    first = app.allocate_output_name("video.mp4", download_dir=tmp_path, reserve=True)
    second = app.allocate_output_name("video.mp4", download_dir=tmp_path, reserve=True)
    assert first == "video (1).mp4"
    assert second == "video (2).mp4"
    app.release_output_name(first, tmp_path)
    app.release_output_name(second, tmp_path)


def test_direct_media_url_with_comma_is_accepted():
    url = "https://cdn.example.com/a,b.mp4?token=x,y"
    assert core._is_clean_http_url(url) is True
    info = core._discover_stream_uncached(url)
    assert info["streams"] == [url]
    # m3u8 播放地址仍维持原有的逗号拒绝口径
    assert core._is_clean_stream_url("https://cdn.example.com/a,b.m3u8") is False

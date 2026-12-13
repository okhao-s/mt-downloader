"""2026-12-13 全局优化回归：套图文件名序号、重试并发占位。"""
import pytest
from fastapi import HTTPException

import app


def test_image_output_name_keeps_index_when_title_is_long():
    """长标题截断后 " - N" 序号必须还在，否则并发下载撞名互相覆盖。"""
    long_title = "超长标题" * 60
    names = [app.build_image_output_name(long_title, i, 12, f"https://x.com/{i}.jpg") for i in range(12)]
    assert len(set(names)) == len(names)
    assert names[0].endswith(" - 1.jpg")
    assert names[11].endswith(" - 12.jpg")
    assert max(len(n.encode("utf-8")) for n in names) <= 150


def test_retry_job_rejects_second_click_while_scheduled(monkeypatch):
    """重试建单很慢，期间状态还是 failed：必须靠 retry_scheduled 占位挡住连点。"""
    job = {"id": "job-1", "status": "failed", "request_payload": {"url": "https://example.com/a"}}
    monkeypatch.setattr(app, "jobs", [job], raising=False)
    job["retry_scheduled"] = True
    with pytest.raises(HTTPException) as exc:
        app.retry_job("job-1")
    assert exc.value.status_code == 409

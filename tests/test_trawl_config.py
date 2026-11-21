"""trawl 重命名 + FlareSolverr 向后兼容单测。

覆盖：旧键回退、新键优先、环境变量优先级、保存后新旧键并存、
以及 TrawlClient / FlareSolverrClient 别名指向同一个类。
"""
import json

import app
import core


# ── (a) 旧键回退：只有 flaresolverr_* 时也能读到 ─────────────────
def test_resolve_falls_back_to_legacy_keys():
    enabled, url, timeout = core._resolve_trawl_values(
        {
            "flaresolverr_enabled": False,
            "flaresolverr_url": "http://old:8191/",
            "flaresolverr_timeout": 42,
        }
    )
    assert enabled is False
    assert url == "http://old:8191"
    assert timeout == 42


# ── (b) 新键优先：新旧并存时新键生效 ─────────────────────────────
def test_resolve_new_keys_take_precedence():
    enabled, url, timeout = core._resolve_trawl_values(
        {
            "trawl_enabled": False,
            "trawl_url": "http://new:8191",
            "trawl_timeout": 88,
            "flaresolverr_enabled": True,
            "flaresolverr_url": "http://old:8191",
            "flaresolverr_timeout": 33,
        }
    )
    assert (enabled, url, timeout) == (False, "http://new:8191", 88)


# ── (c) 环境变量 TRAWL_URL 优先于 FLARESOLVERR_URL ────────────────
def test_env_trawl_url_precedes_flaresolverr_url(monkeypatch):
    monkeypatch.setenv("TRAWL_URL", "http://trawl-env:8191")
    monkeypatch.setenv("FLARESOLVERR_URL", "http://flare-env:8191")
    _, url, _ = core._resolve_trawl_values({})
    assert url == "http://trawl-env:8191"


def test_env_flaresolverr_url_used_when_trawl_missing(monkeypatch):
    monkeypatch.delenv("TRAWL_URL", raising=False)
    monkeypatch.setenv("FLARESOLVERR_URL", "http://flare-env:8191")
    _, url, _ = core._resolve_trawl_values({})
    assert url == "http://flare-env:8191"


# ── (d) 保存后新旧键并存 ─────────────────────────────────────────
def test_set_config_writes_both_new_and_legacy_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "CONFIG_PATH", tmp_path / "config.json")
    app.set_config(
        app.ConfigPayload(
            trawl_enabled=False,
            trawl_url="http://trawl:8191",
            trawl_timeout=90,
        )
    )
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["trawl_enabled"] is False
    assert saved["trawl_url"] == "http://trawl:8191"
    assert saved["trawl_timeout"] == 90
    # 旧键同步写入，回滚旧镜像后仍能读到
    assert saved["flaresolverr_enabled"] is False
    assert saved["flaresolverr_url"] == "http://trawl:8191"
    assert saved["flaresolverr_timeout"] == 90


def test_set_config_accepts_legacy_payload_only(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "CONFIG_PATH", tmp_path / "config.json")
    app.set_config(
        app.ConfigPayload(
            flaresolverr_enabled=False,
            flaresolverr_url="http://legacy:8191",
            flaresolverr_timeout=120,
        )
    )
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["trawl_url"] == "http://legacy:8191"
    assert saved["trawl_timeout"] == 120
    assert saved["flaresolverr_url"] == "http://legacy:8191"
    assert saved["flaresolverr_timeout"] == 120


# ── (e) TrawlClient 与 FlareSolverrClient 是同一个类 ──────────────
def test_trawl_client_alias_is_same_class():
    assert core.TrawlClient is core.FlareSolverrClient

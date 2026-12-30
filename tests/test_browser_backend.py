"""Browser backend selection: Blood Browser/Bloodwright for fresh sessions, Chromium for persistent sign-ins."""

from eft.resource_access.applications import shared
from eft.utilities import config


def test_auto_uses_blood_for_fresh_sessions_and_chromium_for_persistent_or_visible(monkeypatch):
    monkeypatch.setitem(config.BROWSER, "backend", "auto")
    monkeypatch.setattr(shared, "_blood_configured_url", lambda: "")
    monkeypatch.setattr(shared, "_blood_binary", lambda: "/usr/local/bin/blood-browser")

    assert shared.Session("workable", persistent=False)._backend_name() == "blood"
    assert shared.Session("linkedin", persistent=True)._backend_name() == "chromium"
    assert shared.Session("workable", persistent=False, headless=False)._backend_name() == "chromium"


def test_chromium_backend_is_forced_and_missing_blood_falls_back(monkeypatch):
    monkeypatch.setattr(shared, "_blood_configured_url", lambda: "")
    monkeypatch.setattr(shared, "_blood_binary", lambda: "/usr/local/bin/blood-browser")

    monkeypatch.setitem(config.BROWSER, "backend", "chromium")
    assert shared.Session("workable", persistent=False)._backend_name() == "chromium"

    monkeypatch.setitem(config.BROWSER, "backend", "auto")
    monkeypatch.setattr(shared, "_blood_binary", lambda: None)
    assert shared.Session("workable", persistent=False)._backend_name() == "chromium"


def test_heavy_assets_and_analytics_are_blocked_but_document_assets_are_not():
    assert shared._should_block_asset("image", "https://cdn.example.test/logo.png")
    assert shared._should_block_asset("font", "https://fonts.example.test/a.woff2")
    assert shared._should_block_asset("script", "https://www.google-analytics.com/analytics.js")
    assert not shared._should_block_asset("document", "https://jobs.example.test/apply")
    assert not shared._should_block_asset("stylesheet", "https://jobs.example.test/app.css")
    assert not shared._should_block_asset("script", "https://jobs.example.test/app.js")


def test_configured_cdp_url_preserves_blood_backend(monkeypatch):
    monkeypatch.setitem(config.BROWSER, "backend", "auto")
    monkeypatch.setattr(shared, "_blood_configured_url", lambda: "http://127.0.0.1:9222")
    monkeypatch.setattr(shared, "_blood_binary", lambda: None)

    assert shared.Session("workable", persistent=False)._backend_name() == "blood"
    assert shared.Session("greenhouse", persistent=False)._backend_name() == "chromium"

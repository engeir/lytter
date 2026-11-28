"""The app must start without any Last.fm configuration or dependency."""

import importlib
import sys

import lytter.app as app_module


def test_app_imports_without_pylast(monkeypatch):
    """Importing the app must not need pylast at all."""
    monkeypatch.setitem(sys.modules, "pylast", None)
    importlib.reload(app_module)  # must not raise


def test_app_starts_without_lastfm_env(monkeypatch):
    """The app must import when the four Last.fm env variables are absent."""
    for var in ("API_KEY", "API_SECRET", "USER_NAME", "PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("lytter.app.load_dotenv", lambda *a, **k: None)
    importlib.reload(app_module)  # must not raise

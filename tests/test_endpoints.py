"""Tests for HTMX HTML fragment endpoints."""

import time

import lytter.app as app_module  # noqa: F401  (ensures DB_NAME is patchable)


def test_recent_plays_returns_html(client):
    """Test that /html/recent-plays returns HTML with scrobble data."""
    response = client.get("/html/recent-plays")
    assert response.status_code == 200  # noqa: PLR2004
    assert "Paranoid Android" in response.text
    assert "Radiohead" in response.text
    assert "ago" in response.text


def test_recent_plays_is_ordered_newest_first(client):
    """Test that recent plays are ordered newest first."""
    response = client.get("/html/recent-plays")
    assert response.status_code == 200  # noqa: PLR2004
    # "Paranoid Android" (most recent, now-120s) before "Blood in the Cut" (now-720s)
    idx_paranoid = response.text.index("Paranoid Android")
    idx_blood = response.text.index("Blood in the Cut")
    assert idx_paranoid < idx_blood


def test_timeline_default_returns_json(client):
    """Test that /charts/listening-timeline returns valid Plotly JSON."""
    response = client.get("/charts/listening-timeline")
    assert response.status_code == 200  # noqa: PLR2004
    data = response.json()
    assert "data" in data
    assert "layout" in data


def test_timeline_range_all_returns_json(client):
    """Test that /charts/listening-timeline?range=all returns valid Plotly JSON."""
    response = client.get("/charts/listening-timeline?range=all")
    assert response.status_code == 200  # noqa: PLR2004
    data = response.json()
    assert "data" in data
    assert "layout" in data


class _FakeTrack:
    artist = "Radiohead"
    title = "Paranoid Android"

    def get_album(self):
        """Return no album, like a track scrobbled without one."""
        return None


def test_index_caches_now_playing(client, monkeypatch):
    """A second page load within the cache window does not call ListenBrainz."""
    calls: list[str] = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "payload": {
                    "listens": [
                        {
                            "listened_at": int(time.time()),
                            "track_name": _FakeTrack.title,
                            "artist_name": _FakeTrack.artist,
                            "release_name": None,
                        }
                    ]
                }
            }

    def fake_get(url, *args, **kwargs):
        calls.append(url)
        return FakeResponse()

    monkeypatch.setenv("LISTENBRAINZ_USER_NAME", "testuser")
    monkeypatch.setattr("requests.get", fake_get)
    app_module._now_playing_cache.clear()

    first = client.get("/")
    second = client.get("/")

    assert first.status_code == 200  # noqa: PLR2004
    assert "Paranoid Android" in first.text
    assert "Paranoid Android" in second.text
    assert len(calls) == 1


def test_stale_playing_now_shows_nothing(client, monkeypatch):
    """A latest listen older than the window must not show as now playing."""

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "payload": {
                    "listens": [
                        {
                            "listened_at": int(time.time()) - 3600,
                            "track_name": "Paranoid Android",
                            "artist_name": "Radiohead",
                            "release_name": None,
                        }
                    ]
                }
            }

    monkeypatch.setenv("LISTENBRAINZ_USER_NAME", "testuser")
    monkeypatch.setattr("requests.get", lambda url, *a, **k: FakeResponse())
    app_module._now_playing_cache.clear()

    response = client.get("/")

    assert response.status_code == 200  # noqa: PLR2004
    assert "Paranoid Android" not in response.text


def test_responses_are_gzipped(client):
    """A page above the minimum size returns the gzip content encoding."""
    app_module._now_playing_cache.clear()
    response = client.get("/yearly", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200  # noqa: PLR2004
    assert response.headers.get("content-encoding") == "gzip"

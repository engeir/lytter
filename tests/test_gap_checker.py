"""Tests for the gap checker's ListenBrainz fetch."""

from lytter import gap_checker


def _listen(ts):
    return {
        "listened_at": ts,
        "track_metadata": {
            "artist_name": "Artist",
            "release_name": "Album",
            "track_name": f"Track {ts}",
            "additional_info": {
                "artist_mbids": ["artist-mbid-1"],
                "release_mbid": "release-mbid-1",
                "recording_mbid": "recording-mbid-1",
            },
        },
    }


def test_fetch_spans_pages_and_keeps_boundary(monkeypatch):
    """A range over more than one page must keep the boundary page's listens."""
    RANGE_START = 1500
    RANGE_END = 2000
    EXPECTED_PAGES = 2
    # Page 1 fully inside the range, page 2 straddles the 1500 boundary
    page1 = [_listen(ts) for ts in (2000, 1900)]
    page2 = [_listen(ts) for ts in (1500, 1400)]

    urls: list[str] = []

    class FakeResponse:
        def __init__(self, listens):
            self.listens = listens

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "payload": {
                    "listens": self.listens,
                    "oldest_listen_ts": min(li["listened_at"] for li in self.listens),
                }
            }

    def fake_get(url, *args, **kwargs):
        urls.append(url)
        # First call gets the newest page, later calls walk back
        return FakeResponse(page1 if len(urls) == 1 else page2)

    monkeypatch.setattr(gap_checker, "USER_NAME", "testuser")
    monkeypatch.setattr("requests.get", fake_get)

    result = gap_checker.fetch_scrobbles_in_range(RANGE_START, RANGE_END)

    # Page 1 fully inside, page 2 keeps the in-range listen at 1900
    assert len(urls) == EXPECTED_PAGES
    timestamps = [row["timestamp"] for row in result]
    assert timestamps == [RANGE_END, 1900, RANGE_START]
    # Out-of-range listens never come back
    assert all(RANGE_START <= ts <= RANGE_END for ts in timestamps)
    assert result[0]["artist_mbid"] == "artist-mbid-1"

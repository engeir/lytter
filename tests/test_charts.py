"""Tests for chart math helpers and chart endpoints."""

import sqlite3
import time

from lytter import charts


def test_month_range_spans_years():
    """A range across a year boundary lists every month."""
    assert charts.month_range("2023-11", "2024-02") == [
        "2023-11",
        "2023-12",
        "2024-01",
        "2024-02",
    ]


def test_month_range_single_month():
    """A one-month range returns that month."""
    assert charts.month_range("2024-05", "2024-05") == ["2024-05"]


def test_month_artist_counts_groups_by_key(test_db):
    """The query returns one count per artist key and one display name per key."""
    with sqlite3.connect(test_db) as conn:
        counts, names = charts.month_artist_counts(conn)
    assert sum(sum(m.values()) for m in counts.values()) == 3  # noqa: PLR2004
    assert sorted(names.values()) == ["K.Flay", "Radiohead"]


def test_month_artist_counts_merges_name_variants(test_db):
    """Two name variants with one key merge into one row."""
    with sqlite3.connect(test_db) as conn:
        conn.execute(
            "INSERT INTO musiclibrary (artist, track, timestamp, artist_key) "
            "VALUES (?,?,?,?)",
            ("Radiohead ", "Creep", int(time.time()) - 60, "radiohead"),
        )
        counts, names = charts.month_artist_counts(conn)
    # Sum across months so a run near a month boundary cannot split the count.
    assert sum(m.get("radiohead", 0) for m in counts.values()) == 3  # noqa: PLR2004
    assert "radiohead" in names


def test_discovery_year_matrix_buckets_by_first_year():
    """Each scrobble counts under the year its artist was discovered."""
    counts = {
        "2020-01": {"a": 2},
        "2021-03": {"a": 1, "b": 5},
        "2022-06": {"b": 2},
    }
    years, matrix, new_items = charts.discovery_year_matrix(counts)
    assert years == ["2020", "2021", "2022"]
    assert new_items == [1, 1, 0]
    assert matrix[0] == [2, 1, 0]
    assert matrix[1] == [0, 5, 2]
    assert matrix[2] == [0, 0, 0]


def test_discovery_years_endpoint(client):
    """The discovery-year endpoint returns Plotly JSON."""
    response = client.get("/charts/discovery-years")
    assert response.status_code == 200  # noqa: PLR2004
    data = response.json()
    assert "data" in data
    assert "layout" in data


def test_charts_page(client):
    """The charts page renders."""
    response = client.get("/charts")
    assert response.status_code == 200  # noqa: PLR2004
    assert "Charts" in response.text


def test_diversity_series_empty_month_is_none():
    """A month with no scrobbles gives None, not a crash."""
    months = ["2020-01", "2020-02"]
    counts = {"2020-01": {"a": 10}}
    top5, variety = charts.diversity_series(months, counts)
    assert top5[0] == 100.0  # noqa: PLR2004
    assert variety[0] == 1.0
    assert top5[1] is None
    assert variety[1] is None


def test_diversity_series_fewer_than_five_artists():
    """With two artists the top-5 share is 100 percent."""
    months = ["2020-01"]
    counts = {"2020-01": {"a": 5, "b": 5}}
    top5, variety = charts.diversity_series(months, counts)
    share, score = top5[0], variety[0]
    assert share is not None
    assert score is not None
    assert share == 100.0  # noqa: PLR2004
    assert round(score, 4) == 2.0  # noqa: PLR2004


def test_diversity_series_six_equal_artists():
    """Six equal artists give a variety score of six and a share of 5/6."""
    months = ["2020-01"]
    counts = {"2020-01": {k: 1 for k in "abcdef"}}
    top5, variety = charts.diversity_series(months, counts)
    share, score = top5[0], variety[0]
    assert share is not None
    assert score is not None
    assert round(share, 2) == 83.33  # noqa: PLR2004
    assert round(score, 4) == 6.0  # noqa: PLR2004


def test_diversity_endpoint(client):
    """The diversity endpoint returns Plotly JSON."""
    response = client.get("/charts/diversity")
    assert response.status_code == 200  # noqa: PLR2004
    data = response.json()
    assert "data" in data
    assert "layout" in data


def test_unlikely_points_flags_a_spike():
    """The artist with the highest z-score wins the month."""
    months = ["2020-01", "2020-02", "2020-03", "2020-04"]
    counts = {
        "2020-01": {"a": 2, "b": 1},
        "2020-02": {"a": 2, "b": 1},
        "2020-03": {"a": 20, "b": 1},
        "2020-04": {"a": 2, "b": 1},
    }
    points = charts.unlikely_points(months, counts, {"a": "A", "b": "B"})
    assert len(points) == 1
    assert points[0]["month"] == "2020-03"
    assert points[0]["name"] == "A"
    assert points[0]["plays"] == 20  # noqa: PLR2004


def test_unlikely_points_needs_two_months():
    """An artist with one scrobble has no std, so it never wins."""
    months = ["2020-01", "2020-02"]
    counts = {"2020-01": {"a": 1}, "2020-02": {"b": 1}}
    points = charts.unlikely_points(months, counts, {"a": "A", "b": "B"})
    assert points == []


def test_unlikely_points_respects_min_mean():
    """A low average keeps an artist out of the chart."""
    months = ["2020-01", "2020-02", "2020-03"]
    counts = {"2020-01": {"a": 1}, "2020-02": {"a": 1}, "2020-03": {"a": 2}}
    points = charts.unlikely_points(months, counts, {"a": "A"}, min_mean=2.0)
    assert points == []


def test_unlikely_points_constant_artist_never_wins():
    """An artist with the same count each month has no std, so no z-score."""
    months = ["2020-01", "2020-02", "2020-03"]
    counts = {m: {"a": 2} for m in months}
    assert charts.unlikely_points(months, counts, {"a": "A"}) == []


def test_unlikely_endpoint(client):
    """The unlikely endpoint returns Plotly JSON."""
    response = client.get("/charts/unlikely")
    assert response.status_code == 200  # noqa: PLR2004
    data = response.json()
    assert "data" in data
    assert "layout" in data


def test_race_frames_accumulates():
    """Each frame holds the running total per artist, highest first."""
    months = ["2020-01", "2020-02"]
    counts = {"2020-01": {"a": 5, "b": 1}, "2020-02": {"a": 1, "b": 10}}
    frames = charts.race_frames(months, counts, {"a": "A", "b": "B"})
    assert frames[0] == [("A", 5), ("B", 1)]
    assert frames[1] == [("B", 11), ("A", 6)]


def test_race_frames_takes_the_top_n_each_month():
    """An early leader shows even when later artists overtake it."""
    months = ["2020-01", "2020-02"]
    counts = {"2020-01": {"early": 50}, "2020-02": {}}
    names = {"early": "Early"}
    for i in range(40):
        counts["2020-02"][f"late{i}"] = 100 - i
        names[f"late{i}"] = f"Late {i}"
    frames = charts.race_frames(months, counts, names, top_n=2)
    assert frames[0][0] == ("Early", 50)
    assert frames[1][0] == ("Late 0", 100)


def test_race_frames_top_n():
    """A frame holds no more than top_n artists."""
    months = ["2020-01"]
    counts = {"2020-01": {"a": 5, "b": 1, "c": 3}}
    frames = charts.race_frames(
        months, counts, {"a": "A", "b": "B", "c": "C"}, top_n=2
    )
    assert frames[0] == [("A", 5), ("C", 3)]


def test_race_endpoint(client):
    """The race endpoint returns Plotly JSON."""
    response = client.get("/charts/race")
    assert response.status_code == 200  # noqa: PLR2004
    data = response.json()
    assert "data" in data
    assert "layout" in data

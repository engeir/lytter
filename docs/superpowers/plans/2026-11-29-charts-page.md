# Charts Page Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox
> (`- [ ]`) syntax for tracking.

**Goal:** Add a `/charts` page with four artist charts from lastfmstats.com.

**Architecture:** A new `src/lytter/charts.py` holds pure math helpers and Plotly figure
builders. Five thin routes in `app.py` call them. One new template `charts.html` renders
the figures with `Plotly.newPlot`. The math helpers take plain dicts, so unit tests need
no database.

**Tech Stack:** Python 3.13, FastAPI, Jinja2, Plotly, pytest, SQLite.

**Spec:** `docs/superpowers/specs/2026-11-29-charts-page-design.md`

## Global Constraints

- Add no dependency.
- Artists only. No album or track charts.
- Group by `artist_key`. Show the display name from the `artist` column.
- Do not change the database schema.
- Each endpoint returns `fig.to_dict()`.
- Each chart answers in about one second on the real database.
- Never run `git add` or `git commit`. Give the user the command and the message.
- Run `hk check` before each commit step. Run `hk fix` when it reports an auto-fix.

## Review Focus

- A month with no scrobbles at all: diversity must give `None`, not a crash.
- An artist with one scrobble: the z-score is 0, so the artist never wins a month.
- Two name variants of one artist: they must merge into one row.
- A month with fewer than five artists: the top-5 share is 100, not an error.
- An artist with the same count every month: the std is 0, so the z-score is 0.

---

## Task 1: Chart helpers and the month query

**Files:**

- Create: `src/lytter/charts.py`
- Test: `tests/test_charts.py`

**Interfaces:**

- Produces:
  - `month_range(first: str, last: str) -> list[str]`
  - `month_artist_counts(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, int]], dict[str, str]]`

- [ ] **Step 1: Write the failing tests**

```python
"""Tests for chart math helpers and chart endpoints."""

import sqlite3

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
    assert sum(sum(m.values()) for m in counts.values()) == 3
    assert sorted(names.values()) == ["K.Flay", "Radiohead"]


def test_month_artist_counts_merges_name_variants(test_db):
    """Two name variants with one key merge into one row."""
    import time

    with sqlite3.connect(test_db) as conn:
        conn.execute(
            "INSERT INTO musiclibrary (artist, track, timestamp, artist_key) "
            "VALUES (?,?,?,?)",
            ("Radiohead ", "Creep", int(time.time()) - 60, "radiohead"),
        )
        counts, _ = charts.month_artist_counts(conn)
    month = next(iter(counts))
    assert counts[month]["radiohead"] == 3
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_charts.py -v` Expected: FAIL with
`ModuleNotFoundError: No module named 'lytter.charts'`

- [ ] **Step 3: Write `src/lytter/charts.py`**

Add a module docstring. Use `from __future__ import annotations`.

`month_range(first, last)` returns every `YYYY-MM` from `first` to `last`, inclusive.
Step month by month with `datetime.date`. Raise `ValueError` when `first` is after
`last`.

`month_artist_counts(conn)` runs two queries. The first query:

```sql
SELECT strftime('%Y-%m', timestamp, 'unixepoch') AS month,
       artist_key, COUNT(*) AS plays
FROM musiclibrary
GROUP BY month, artist_key
```

The second query gives the display name for each key:

```sql
SELECT m.artist_key, m.artist
FROM musiclibrary m
JOIN (
  SELECT artist_key, MAX(timestamp) AS ts
  FROM musiclibrary GROUP BY artist_key
) t ON t.artist_key = m.artist_key AND t.ts = m.timestamp
```

Return `(counts_by_month, display_names)`. `counts_by_month` maps `"YYYY-MM"` to
`{artist_key: plays}`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_charts.py -v` Expected: PASS

- [ ] **Step 5: Run `hk check` and hand over the commit**

Run: `hk check`. Then give the user this command and message. The user commits.

```bash
git add src/lytter/charts.py tests/test_charts.py
```

```
feat: add chart math helpers and month query

Co-authored-by: pi (deepseek/deepseek-v4.1-flash)
AI-Agent: pi/1.3.0
AI-Model: deepseek/deepseek-v4.1-flash
AI-Run-ID: 01a22829-2948-737e-8fa8-a890440db14c
```

---

## Task 2: Discovery-year chart and the charts page

This task ships the first working page.

**Files:**

- Change: `src/lytter/charts.py`
- Change: `src/lytter/app.py` (add the page route and the figure route)
- Change: `src/lytter/templates/base.html:36` (add the nav link)
- Create: `src/lytter/templates/charts.html`
- Test: `tests/test_charts.py`

**Interfaces:**

- Consumes: `month_artist_counts(conn)` from Task 1.
- Produces:
  - `discovery_year_matrix(counts_by_month: dict[str, dict[str, int]]) -> tuple[list[str], list[list[int]], list[int]]`
  - `discovery_figure(conn: sqlite3.Connection) -> go.Figure`

- [ ] **Step 1: Write the failing tests**

```python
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
    assert response.status_code == 200
    data = response.json()
    assert "data" in data
    assert "layout" in data


def test_charts_page(client):
    """The charts page renders."""
    response = client.get("/charts")
    assert response.status_code == 200
    assert "Charts" in response.text
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_charts.py -v` Expected: FAIL with
`AttributeError: module 'lytter.charts' has no attribute 'discovery_year_matrix'`

- [ ] **Step 3: Write `discovery_year_matrix` and `discovery_figure`**

`discovery_year_matrix` finds each key's first month from `counts_by_month`. The
discovery year is the first four characters of that month. `years` is the sorted list of
all calendar years in the data. `new_items[i]` counts the keys discovered in `years[i]`.
`matrix[i][j]` sums the scrobbles in `years[j]` by keys discovered in `years[i]`.

`discovery_figure(conn)` calls `month_artist_counts`, builds the matrix, and returns a
figure with:

- One stacked `go.Scatter` area trace per discovery year. `stackgroup="one"`,
  `groupnorm="percent"`.
- One `go.Scatter` line for `new_items` on the second y-axis (`yaxis="y2"`).
- Dark theme: `paper_bgcolor="#161b22"`, `plot_bgcolor="#161b22"`, font `#f0f6fc`, grid
  `#30363d`.
- Left y-axis in percent, right y-axis with no decimals.

- [ ] **Step 4: Add the routes and the page**

In `src/lytter/app.py`, next to the other `/charts/...` routes, add:

```python
@app.get("/charts", response_class=HTMLResponse)
async def charts_page(request: Request):
    """Charts page with the four artist charts."""
    return templates.TemplateResponse(request, "charts.html", {})


@app.get("/charts/discovery-years")
async def charts_discovery_years():
    """Scrobbles grouped by the year each artist was discovered."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.discovery_figure(conn).to_dict()
```

Import `from lytter import charts` at the top of `app.py`.

Add the nav link in `base.html` after the Discovery link:

```html
<a class="nav-link" href="/charts">Charts</a>
```

Create `charts.html`. Extend `base.html`. Add a card with the title "Scrobbles by
discovery year" and an empty `<div id="discovery-years-chart">`. In the `scripts` block,
fetch `/charts/discovery-years` and call
`Plotly.newPlot('discovery-years-chart', data, { responsive: true, displayModeBar: false })`.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_charts.py -v` Expected: PASS

- [ ] **Step 6: Run `hk check` and hand over the commit**

Run: `hk check`. Then give the user:

```bash
git add src/lytter/charts.py src/lytter/app.py src/lytter/templates/base.html src/lytter/templates/charts.html tests/test_charts.py
```

```
feat: add charts page and discovery-year chart

Co-authored-by: pi (deepseek/deepseek-v4.1-flash)
AI-Agent: pi/1.3.0
AI-Model: deepseek/deepseek-v4.1-flash
AI-Run-ID: 01a22829-2948-737e-8fa8-a890440db14c
```

---

## Task 3: Listening diversity chart

**Files:**

- Change: `src/lytter/charts.py`
- Change: `src/lytter/app.py`
- Change: `src/lytter/templates/charts.html`
- Test: `tests/test_charts.py`

**Interfaces:**

- Consumes: `month_range`, `month_artist_counts` from Task 1.
- Produces:
  - `diversity_series(months: list[str], counts_by_month: dict[str, dict[str, int]]) -> tuple[list[float | None], list[float | None]]`
  - `diversity_figure(conn: sqlite3.Connection) -> go.Figure`

- [ ] **Step 1: Write the failing tests**

```python
def test_diversity_series_empty_month_is_none():
    """A month with no scrobbles gives None, not a crash."""
    months = ["2020-01", "2020-02"]
    counts = {"2020-01": {"a": 10}}
    top5, variety = charts.diversity_series(months, counts)
    assert top5[0] == 100.0
    assert variety[0] == 1.0
    assert top5[1] is None
    assert variety[1] is None


def test_diversity_series_fewer_than_five_artists():
    """With two artists the top-5 share is 100 percent."""
    months = ["2020-01"]
    counts = {"2020-01": {"a": 3, "b": 7}}
    top5, variety = charts.diversity_series(months, counts)
    assert top5[0] == 100.0
    assert round(variety[0], 4) == 2.0


def test_diversity_series_six_equal_artists():
    """Six equal artists give a variety score of six and a share of 5/6."""
    months = ["2020-01"]
    counts = {"2020-01": {k: 1 for k in "abcdef"}}
    top5, variety = charts.diversity_series(months, counts)
    assert round(top5[0], 2) == 83.33
    assert round(variety[0], 4) == 6.0


def test_diversity_endpoint(client):
    """The diversity endpoint returns Plotly JSON."""
    response = client.get("/charts/diversity")
    assert response.status_code == 200
    data = response.json()
    assert "data" in data
    assert "layout" in data
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_charts.py -v` Expected: FAIL with
`AttributeError: module 'lytter.charts' has no attribute 'diversity_series'`

- [ ] **Step 3: Write `diversity_series` and `diversity_figure`**

`diversity_series` returns one value per month in `months`.

- `total = sum(counts_by_month.get(month, {}).values())`
- When `total` is 0, append `(None, None)`.
- Top 5 share = the sum of the five largest counts, divided by `total`, times 100.
- Variety score = `math.exp(-sum(p * math.log(p)))`, where `p = count / total`.

`diversity_figure(conn)` calls `month_artist_counts` and `month_range`, then returns a
figure with:

- A line for the top-5 share on the left y-axis, in percent.
- A line for the variety score on the right y-axis (`yaxis="y2"`), with no decimals.
- The same dark theme as Task 2.
- A tooltip with `hovermode="x unified"`.

- [ ] **Step 4: Add the route and the card**

Add the route:

```python
@app.get("/charts/diversity")
async def charts_diversity():
    """Top-5 share and variety score per month."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.diversity_figure(conn).to_dict()
```

Add a card to `charts.html` with the title "Listening diversity" and the div
`diversity-chart`. Add the fetch call in the script.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_charts.py -v` Expected: PASS

- [ ] **Step 6: Run `hk check` and hand over the commit**

Run: `hk check`. Then give the user:

```bash
git add src/lytter/charts.py src/lytter/app.py src/lytter/templates/charts.html tests/test_charts.py
```

```
feat: add listening diversity chart

Co-authored-by: pi (deepseek/deepseek-v4.1-flash)
AI-Agent: pi/1.3.0
AI-Model: deepseek/deepseek-v4.1-flash
AI-Run-ID: 01a22829-2948-737e-8fa8-a890440db14c
```

---

## Task 4: Most statistically unlikely per month

**Files:**

- Change: `src/lytter/charts.py`
- Change: `src/lytter/app.py`
- Change: `src/lytter/templates/charts.html`
- Test: `tests/test_charts.py`

**Interfaces:**

- Consumes: `month_range`, `month_artist_counts` from Task 1.
- Produces:
  - `unlikely_points(months: list[str], counts_by_month: dict[str, dict[str, int]], names: dict[str, str], min_mean: float = 1.0) -> list[dict[str, object]]`
  - `unlikely_figure(conn: sqlite3.Connection) -> go.Figure`

- [ ] **Step 1: Write the failing tests**

```python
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
    assert points[0]["plays"] == 20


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
    assert response.status_code == 200
    data = response.json()
    assert "data" in data
    assert "layout" in data
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_charts.py -v` Expected: FAIL with
`AttributeError: module 'lytter.charts' has no attribute 'unlikely_points'`

- [ ] **Step 3: Write `unlikely_points` and `unlikely_figure`**

`unlikely_points` walks each key from its first month to the last month in `months`. A
month with no scrobble counts as 0. Keep a running mean and a running `M2` (Welford).
For each month:

- `std = math.sqrt(M2 / count)`
- `z = (plays - mean) / std` when `count >= 2` and `std > 0`, else 0.

For each month keep the entry with the highest `z`. Keep the entry only when `z > 0` and
the running `mean >= min_mean`. Return a list of dicts with keys `month`, `name`, `z`,
`plays`, `mean`, `std`.

`unlikely_figure(conn)` returns a `go.Bar` column chart. The x-axis is hidden. The
y-axis is the z-score. Assign one colour per artist from the shared palette. Put
`month`, `plays`, `mean`, and `std` in `customdata` for the tooltip.

- [ ] **Step 4: Add the route and the card**

Add the route:

```python
@app.get("/charts/unlikely")
async def charts_unlikely():
    """The most statistically unlikely artist per month."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.unlikely_figure(conn).to_dict()
```

Add a card to `charts.html` with the title "Most statistically unlikely per month" and
the div `unlikely-chart`. Add the fetch call.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_charts.py -v` Expected: PASS

- [ ] **Step 6: Run `hk check` and hand over the commit**

Run: `hk check`. Then give the user:

```bash
git add src/lytter/charts.py src/lytter/app.py src/lytter/templates/charts.html tests/test_charts.py
```

```
feat: add most-unlikely-per-month chart

Co-authored-by: pi (deepseek/deepseek-v4.1-flash)
AI-Agent: pi/1.3.0
AI-Model: deepseek/deepseek-v4.1-flash
AI-Run-ID: 01a22829-2948-737e-8fa8-a890440db14c
```

---

## Task 5: Race chart

**Files:**

- Change: `src/lytter/charts.py`
- Change: `src/lytter/app.py`
- Change: `src/lytter/templates/charts.html`
- Test: `tests/test_charts.py`

**Interfaces:**

- Consumes: `month_range`, `month_artist_counts` from Task 1.
- Produces:
  - `race_frames(months: list[str], counts_by_month: dict[str, dict[str, int]], names: dict[str, str], top_n: int = 10, pool_size: int = 30) -> list[list[tuple[str, int]]]`
  - `race_figure(conn: sqlite3.Connection) -> go.Figure`

- [ ] **Step 1: Write the failing tests**

```python
def test_race_frames_accumulates():
    """Each frame holds the running total per artist, highest first."""
    months = ["2020-01", "2020-02"]
    counts = {"2020-01": {"a": 5, "b": 1}, "2020-02": {"a": 1, "b": 10}}
    frames = charts.race_frames(months, counts, {"a": "A", "b": "B"})
    assert frames[0] == [("A", 5), ("B", 1)]
    assert frames[1] == [("B", 11), ("A", 6)]


def test_race_frames_pool_size():
    """The pool keeps the artists with the highest final total."""
    months = ["2020-01"]
    counts = {"2020-01": {"a": 5, "b": 1, "c": 3}}
    frames = charts.race_frames(
        months, counts, {"a": "A", "b": "B", "c": "C"}, pool_size=2
    )
    assert frames[0] == [("A", 5), ("C", 3)]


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
    assert response.status_code == 200
    data = response.json()
    assert "data" in data
    assert "layout" in data
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_charts.py -v` Expected: FAIL with
`AttributeError: module 'lytter.charts' has no attribute 'race_frames'`

- [ ] **Step 3: Write `race_frames` and `race_figure`**

`race_frames` builds the running total per key. The pool is the `pool_size` keys with
the highest final total. For each month, take the pool keys in that month, sort by
running total descending, and keep the first `top_n`. Return one list per month, each
holding `(display_name, running_total)`.

`race_figure(conn)` builds a Plotly frame race, like `/charts/genre/ranking`. For each
month:

- One `go.Frame` with a horizontal `go.Bar` of the counts.
- `y` holds the names in ascending count order, so the largest bar sits on top.
- `layout=go.Layout(yaxis=dict(categoryorder="array", categoryarray=names))`.
- A `title_text` with the month.

Add a play button and a slider, with the same options as the genre race chart. Reuse the
shared palette. The first frame is the first month.

- [ ] **Step 4: Add the route and the card**

Add the route:

```python
@app.get("/charts/race")
async def charts_race():
    """Animated race chart of the top artists per month."""
    with sqlite3.connect(DB_NAME) as conn:
        return charts.race_figure(conn).to_dict()
```

Add a card to `charts.html` with the title "Race chart" and the div `race-chart`. Add
the fetch call. Note in the card text that the animation uses the slider or the play
button.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_charts.py -v` Expected: PASS

- [ ] **Step 6: Run `hk check` and hand over the commit**

Run: `hk check`. Then give the user:

```bash
git add src/lytter/charts.py src/lytter/app.py src/lytter/templates/charts.html tests/test_charts.py
```

```
feat: add artist race chart

Co-authored-by: pi (deepseek/deepseek-v4.1-flash)
AI-Agent: pi/1.3.0
AI-Model: deepseek/deepseek-v4.1-flash
AI-Run-ID: 01a22829-2948-737e-8fa8-a890440db14c
```

---

## Task 6: Whole-page verification

**Files:**

- Change: `tests/test_charts.py` (only when a check finds a gap)

**Interfaces:**

- Consumes: every route and helper from Tasks 1 to 5.

- [ ] **Step 1: Run the full test suite**

Run: `uv run pytest -q` Expected: PASS. Fix any failure before you continue.

- [ ] **Step 2: Run `hk check`**

Run: `hk check` Expected: no error. Run `hk fix` when it reports an auto-fix, then run
`hk check` again.

- [ ] **Step 3: Time each chart endpoint**

Run: `uv run lytter` in one terminal. Then run this command for each route:

```bash
curl -s -o /dev/null -w "%{time_total} %{url_effective}\n" \
  http://localhost:8000/charts/race
```

Expected: every route answers in under one second.

- [ ] **Step 4: Smoke test the page**

Open `http://localhost:8000/charts`. Confirm four charts render and no chart is empty.
Confirm the race chart plays.

- [ ] **Step 5: Check each chart against the review focus**

Confirm by hand:

- A month with no scrobbles shows a gap in the diversity line.
- The unlikely chart has no artist with a single scrobble.
- Two name variants of one artist show as one row.
- The race chart's bars reorder across months.

Add a test for any gap you find, then repeat Step 1.

- [ ] **Step 6: Run `hk check` and hand over the final commit**

Run: `hk check`. Then give the user the files to stage and the message. Use the same
commit format as Tasks 1 to 5.

# Move Off Last.fm Implementation Plan

> **For agentic workers:** NEEDED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the Last.fm API as the source of listen history and artist metadata
with ListenBrainz, MusicBrainz, Spotify, and Wikipedia.

**Architecture:** All changes stay inside the existing structure. `GetScrobbles` keeps
its name and interface, but fetches from the ListenBrainz API. The four metadata cache
functions keep their names and table formats, but each gets a new source. Call sites,
templates, the `music.db` schema, and the stats layer stay untouched.

**Tech Stack:** FastAPI, requests, SQLite, pytest. `pylast` leaves the project.

**Spec:** `docs/superpowers/specs/2026-11-28-move-off-lastfm-design.md`

## Global Constraints

- Never run `git add` or `git commit`. At each commit step, stop and give the user the
  suggested command and message. The user commits.
- All edits must pass `hk check` before a commit step. Before I suggest git steps, I run
  `hk check`. If fixes apply automatically, I run `hk fix`. Otherwise I fix what
  `hk check` complains about in the code.
- Keep every existing public name: `GetScrobbles`, `fetch_and_cache_artist_genres`,
  `fetch_and_cache_artist_metadata`, `fetch_and_cache_durations`, and their signatures.
- Keep the stored JSON formats: `artist_genres.tags` is `[{"tag": str, "weight": int}]`,
  `artist_metadata.similar_artists` is `[{"artist": str, "match": float}]`.
- Always write a cache row, even on failure (NULLs or `[]`), so pages stop retrying.
- New env variables: `LISTENBRAINZ_USER_NAME` (needed), `LISTENBRAINZ_TOKEN` (optional,
  raises rate limits).
- Remove env variables: `API_KEY`, `API_SECRET`, `USER_NAME`, `PASSWORD`.

## Review Focus

- A ListenBrainz listen with no `release_name` or no MBIDs must insert with empty
  strings and NULL, not crash. Test: `test_listen_missing_fields` in Task 1.
- An incremental update must stop after `CONSECUTIVE_SCROBBLES_THRESHOLD` (50) existing
  listens. Test: `test_incremental_stops_at_threshold` in Task 1.
- A failing tag, similar-artist, or bio lookup must cache an empty result. Tests in
  Tasks 2, 3, 4.
- The app must start when the old Last.fm env variables are absent. Test:
  `test_app_starts_without_lastfm_env` in Task 6.
- Sleep pacing between API calls must survive the source swaps (MusicBrainz 1 req/s).
  Test: `test_fetch_paces_requests` in Task 2.

---

### Task 1: ListenBrainz listen fetcher

**Files:**

- Change: `src/lytter/app.py` (class `GetScrobbles`, about lines 913-1130)
- Test: `tests/test_listenbrainz_fetch.py`

**Interfaces:**

- Consumes: `DB_NAME`, `MINIMUM_VALID_TIMESTAMP`, `CONSECUTIVE_SCROBBLES_THRESHOLD`,
  `clean_artist_name`, `normalize_name`, `_is_near_duplicate` (all exist in `app.py`).
- Produces: `GetScrobbles.get_scrobbles(limit, extended, page, pages, *, full) -> int`
  and `get_latest_timestamp() -> int`, same signatures as today. Call sites in
  `update_db.py`, `cron_updater.py`, `background_updater.py` need no change.

Notes on the ListenBrainz API:

- `GET https://api.listenbrainz.org/1/user/{user}/listens` returns the most recent
  listens first. Each listen nests names and MBIDs under `track_metadata` and
  `track_metadata.additional_info`. The payload carries no `paging_url`; page back with
  `max_ts = oldest_listen_ts - 1`.
- Incremental: walk newest first, count existing rows, stop at the threshold. Same shape
  as the current loop.
- Full: walk back by `max_ts` until a page returns no listens.
- Send `Authorization: Token {LISTENBRAINZ_TOKEN}` when the variable is set.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_listenbrainz_fetch.py` with a fixture payload of two listens and
tests:

```python
def test_parse_listen_fields():
    listens = parse_lb_listens(SAMPLE_PAYLOAD)
    assert listens[0]["artist"] == "Radiohead"
    assert listens[0]["track"] == "Weird Fishes"
    assert listens[0]["album"] == "In Rainbows"
    assert listens[0]["timestamp"] == 1700000000
    assert listens[0]["artist_mbid"] == "a74b1b7f-71a5-11e3-a1bd-080027017d34"

def test_listen_missing_fields():
    listens = parse_lb_listens(PAYLOAD_MISSING_RELEASE)
    assert listens[0]["album"] == ""
    assert listens[0]["album_mbid"] is None

def test_incremental_stops_at_threshold():
    # mock requests.get to return 51 listens that all exist in the test DB
    count = GetScrobbles().get_scrobbles()
    assert count == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_listenbrainz_fetch.py -v` Expected: FAIL,
`parse_lb_listens` not defined.

- [ ] **Step 3: Implement**

In `app.py`: add `parse_lb_listens(payload: dict) -> list[dict]` with keys
`artist, album, track, timestamp, artist_mbid, album_mbid, track_mbid`. Rewrite
`get_scrobbles` to fetch, parse, and reuse the existing duplicate, threshold,
key-normalization, and insert logic unchanged.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_listenbrainz_fetch.py -v` Expected: PASS.

- [ ] **Step 5: Commit (suggest to user)**

Suggested message: `feat: fetch scrobbles from ListenBrainz API`

---

### Task 2: Artist tags from MusicBrainz

**Files:**

- Change: `src/lytter/app.py` (`fetch_and_cache_artist_genres`, about lines 662-677)
- Test: `tests/test_mb_tags.py`

**Interfaces:**

- Consumes: `MUSICBRAINZ_USER_AGENT` and the requests-based MusicBrainz pattern already
  in `app.py`.
- Produces: `fetch_and_cache_artist_genres(artist: str) -> None`, same name and stored
  format.

Notes:

- Endpoint:
  `GET https://musicbrainz.org/ws/2/artist?query=artist:"{artist}"&fmt=json&limit=1`,
  then `GET https://musicbrainz.org/ws/2/artist/{mbid}?inc=tags&fmt=json`. Tags carry a
  `count`. Store the count as `weight`. Order tags by count, keep at most 10.
- Keep the 1.1 s pacing sleep between the two calls.

- [ ] **Step 1: Write the failing tests**

```python
def test_tags_mapped_with_counts(monkeypatch):
    # mock both MB responses
    fetch_and_cache_artist_genres("Radiohead")
    row = read_artist_genres("Radiohead")
    assert row[0]["tag"] == "rock"
    assert row[0]["weight"] == 123

def test_empty_result_cached():
    # mock an empty search result
    fetch_and_cache_artist_genres("No Such Artist")
    assert read_artist_genres("No Such Artist") == []

def test_fetch_paces_requests(monkeypatch):
    # two MB calls must sit about 1.1 s apart
    fetch_and_cache_artist_genres("Radiohead")
    assert mock_sleep_calls == [1.1]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_mb_tags.py -v` Expected: FAIL.

- [ ] **Step 3: Implement** the two-call fetch inside `fetch_and_cache_artist_genres`.
      Keep the `INSERT OR REPLACE` and the empty-list-on-failure behaviour.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_mb_tags.py -v` Expected: PASS.

- [ ] **Step 5: Commit (suggest to user)**

Suggested message: `feat: fetch artist tags from MusicBrainz`

---

### Task 3: Similar artists from ListenBrainz

**Files:**

- Change: `src/lytter/app.py` (`fetch_and_cache_artist_metadata`, about lines 886-910)
- Test: `tests/test_lb_similar.py`

**Interfaces:**

- Consumes: `fetch_and_cache_artist_genres` unchanged.
- Produces: `fetch_and_cache_artist_metadata(artist: str) -> None`. In this task the bio
  path stays Last.fm. Task 4 replaces it.

Notes:

- Verified against the live API: the endpoint is
  `GET https://labs.api.listenbrainz.org/similar-artists/json?artist_mbids={mbid}&algorithm={session_based name}`,
  no auth, unbounded integer scores. Needs an artist MBID, so reuse the Task 2 lookup
  through the helper `find_artist_mbid(artist: str) -> str | None` in `app.py` that
  Tasks 3 to 5 share.
- Response items hold `artist_mbid`, `name`, and an integer `score`. Store
  `{"artist": name, "match": round(score / top_score, 2)}` over the top 5. Empty on
  failure.

- [ ] **Step 1: Write the failing tests**

```python
def test_similar_mapped(monkeypatch):
    fetch_and_cache_artist_metadata("Radiohead")
    similar = read_similar_artists("Radiohead")
    assert similar[0]["artist"] == "Thom Yorke"
    assert similar[0]["match"] == 0.87

def test_similar_empty_cached():
    # mock a lookup that returns no artist
    fetch_and_cache_artist_metadata("No Such Artist")
    assert read_similar_artists("No Such Artist") == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_lb_similar.py -v` Expected: FAIL.

- [ ] **Step 3: Implement** `find_artist_mbid` and the similar-artists fetch inside
      `fetch_and_cache_artist_metadata`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_lb_similar.py -v` Expected: PASS.

- [ ] **Step 5: Commit (suggest to user)**

Suggested message: `feat: fetch similar artists from ListenBrainz`

---

### Task 4: Bio from Wikipedia

**Files:**

- Change: `src/lytter/app.py` (`fetch_and_cache_artist_metadata`)
- Test: `tests/test_wiki_bio.py`

**Interfaces:**

- Consumes: `find_artist_mbid` from Task 3.
- Produces: `fetch_and_cache_artist_metadata(artist: str) -> None`, now Last.fm-free.

Notes:

- MusicBrainz artist lookup with `inc=url-rels` gives a relation of type `wikipedia`.
  Take the `en.wikipedia.org` link, extract the page title, then
  `GET https://en.wikipedia.org/api/rest_v1/page/summary/{title}` and store `extract` as
  the bio. NULL on any failure.

- [ ] **Step 1: Write the failing tests**

```python
def test_bio_from_wikipedia(monkeypatch):
    fetch_and_cache_artist_metadata("Radiohead")
    assert read_bio("Radiohead").startswith("Radiohead are")

def test_bio_null_on_failure():
    # mock an artist with no wikipedia relation
    fetch_and_cache_artist_metadata("No Such Artist")
    assert read_bio("No Such Artist") is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_wiki_bio.py -v` Expected: FAIL.

- [ ] **Step 3: Implement** the relation lookup and the summary fetch in
      `fetch_and_cache_artist_metadata`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_wiki_bio.py -v` Expected: PASS.

- [ ] **Step 5: Commit (suggest to user)**

Suggested message: `feat: fetch artist bio from Wikipedia`

---

### Task 5: Global stats from ListenBrainz

**Files:**

- Change: `src/lytter/app.py` (the track metadata fetcher, about lines 804-883)
- Test: `tests/test_track_metadata.py`

**Interfaces:**

- Produces: the fetcher fills `global_listeners` and `global_plays` from ListenBrainz
  statistics endpoints instead of Last.fm. The columns stay in the schema.

Notes:

- Verify the endpoints first. ListenBrainz serves sitewide statistics per artist and per
  release, for example `GET https://api.listenbrainz.org/1/stats/artist/{mbid}`. Check
  which entity types carry `total_listen_count` and `listeners` in the ListenBrainz API
  docs. Note the real paths in a code comment.
- The lookup needs an MBID, so use `find_artist_mbid` from Task 3, or an MBID already
  stored on the scrobble row.
- Store the ListenBrainz counts in `global_listeners` and `global_plays`. NULL on
  failure. Templates need no change.

- [ ] **Step 1: Write the failing test**

```python
def test_global_stats_from_listenbrainz():
    # mock Spotify search plus a ListenBrainz stats response
    fetch_and_cache_track_metadata("artist", "track")
    row = read_track_metadata("artist", "track")
    assert row["popularity"] == 70
    assert row["global_listeners"] == 12345
    assert row["global_plays"] == 98765

def test_global_stats_null_on_failure():
    # mock a stats endpoint that returns no data
    fetch_and_cache_track_metadata("artist", "track")
    row = read_track_metadata("artist", "track")
    assert row["global_listeners"] is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_track_metadata.py -v` Expected: FAIL.

- [ ] **Step 3: Implement** by swapping the Last.fm branch for the ListenBrainz stats
      calls. Keep the Spotify and album-art paths.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_track_metadata.py -v` Expected: PASS.

- [ ] **Step 5: Commit (suggest to user)**

Suggested message: `feat: fetch global stats from ListenBrainz`

---

### Task 6: Remove Last.fm from config and dependencies

**Files:**

- Change: `src/lytter/app.py` (module top, `fetch_and_cache_durations` pylast fallback,
  about lines 40-100 and 605-630)
- Change: `pyproject.toml`, `.env.example`, `README.md`, `CLAUDE.md`
- Test: `tests/test_app_startup.py`

**Interfaces:**

- Produces:
  `fetch_and_cache_durations(artist_track_pairs: list[tuple[str, str, str | None]]) -> None`
  keeps its signature, MusicBrainz only.

- [ ] **Step 1: Write the failing test**

```python
def test_app_starts_without_lastfm_env(monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.delenv("API_SECRET", raising=False)
    monkeypatch.delenv("USER_NAME", raising=False)
    monkeypatch.delenv("PASSWORD", raising=False)
    importlib.reload(lytter.app)  # must not raise
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_app_startup.py -v` Expected: FAIL or import error from
`pylast`.

- [ ] **Step 3: Implement**

Delete the `pylast` import, `network`, `PASSWORD_HASH`, and the four env variables.
Remove the pylast fallback in `fetch_and_cache_durations`. Remove `pylast` from
`pyproject.toml`. Update `.env.example`, `README.md`, and `CLAUDE.md` to the new
variables and endpoints. Run `uv sync`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/ -v` and `hk check` Expected: all PASS, no lint errors.

- [ ] **Step 5: Commit (suggest to user)**

Suggested message: `chore: remove Last.fm dependencies and env vars`

---

### Task 7: Backfill and verify

**Files:**

- No code changes.

- [x] **Step 1: Backfill**

Run: `uv run lytter-update --full` Expected: all listens from ListenBrainz land in
`music.db`. Check the count against the ListenBrainz web page for the user.

Done 2026-11-28. The walk covered 946 pages and added 370 raw listens. The local file
turned out corrupt, so the final local state came from a fresh VPS download (quick_check
ok, 156,863 scrobbles). A later incremental run added 3 listens (Vepsestikk, 2026-11-28
16:34), matching the user's live playback: 156,863 to 156,866. The ListenBrainz total
sits higher because the raw copy holds duplicates that the cleaning filters out. Run the
cache cleanup and this update on the VPS after deploy.

- [ ] **Step 2: Run the cleaning scripts**

Run the existing whole-database scripts: `deduplicate_scrobbles` and `fix_artist_names`.
Expected: the dirty listens that came in from the raw ListenBrainz sync collapse or get
fixed, the same way as before.

- [ ] **Step 3: Verify pages**

Run the app and check the artist page (bio, similar artists, tags) and the song page
(art, popularity, global stats).

- [ ] **Step 4: Commit (suggest to user)**

Only if the verification forced a fix. Suggested message:
`fix: adjust ListenBrainz backfill handling`

---

### Task 8: Cache table cleanup

**Files:**

- Create: `src/lytter/cache_cleanup.py`
- Change: `pyproject.toml` (new `lytter-cache-cleanup` entry point)
- Test: `tests/test_cache_cleanup.py`

**Interfaces:**

- Produces:
  `cleanup_stale_cache_entries(db_name: str, *, execute: bool = False, vacuum: bool = False) -> dict[str, int]`
  in `src/lytter/cache_cleanup.py`. Deletes nothing by default. With `execute` it
  removes cache rows whose artist (or artist + track for `track_metadata`) does not
  appear in `musiclibrary`. Runs `VACUUM` only on request. Returns deleted counts per
  table.
- CLI: dry run by default, `--execute` applies, `--vacuum` implies `--execute` and
  reclaims the file space.

Found during Task 7: `artist_genres` and `artist_metadata` hold 1.17 million rows
against 6,775 library artists. Run it on the VPS after deploy.

- [ ] **Step 1: Write the failing test**

```python
def test_removes_orphans_and_keeps_real_rows(tmp_path):
    # seed musiclibrary with one artist and cache rows for two artists
    counts = cleanup_stale_cache_entries(str(db))
    assert counts["artist_genres"] == 1
    assert read_artists("artist_genres") == ["Radiohead"]

def test_dry_run_deletes_nothing(tmp_path):
    cleanup_stale_cache_entries(str(db))
```

- [ ] **Step 2 to 4:** RED, implement, GREEN as usual.
- [ ] **Step 5: Commit (suggest to user)**

Suggested message: `feat: add cache table cleanup script`

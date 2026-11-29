# Lyrics Lookup Implementation Plan

> **For agentic workers:** NEEDED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fetch lyrics without a Genius token and stop permanent loading for empty
results.

**Architecture:** Add an LRCLIB request before the existing Genius request in
`fetch_and_cache_lyrics`. Always schedule that function and keep its existing database
result contract. The template already hides the card when `lyrics_fetched` is true and
`lyrics` is empty.

**Tech Stack:** Python 3.12+, FastAPI, SQLite, requests, pytest

**Spec:** `docs/superpowers/specs/2026-11-29-lyrics-lookup-design.md`

## Global Constraints

- Never run `git add` or `git commit`. At each commit step, stop and give the user the
  suggested command and message. The user commits.
- All edits must pass `hk check` before a commit step. Before I suggest git steps, I run
  `hk check`. If fixes apply automatically, I run `hk fix`. Otherwise I fix what
  `hk check` complains about in the code.
- Add no dependency.
- Keep the 90-day retry period.
- Add no automatic page refresh.

## Review Focus

- An LRCLIB request error must not prevent the Genius fallback or crash the task. Task 2
  tests the fallback after a request error.
- Blank `plainLyrics` values must count as empty. Task 1 tests blank and missing values.
- A failed lookup must leave a cache row, so the next page does not show permanent
  loading. Task 1 tests this case.

---

### Task 1: LRCLIB lookup and empty-result cache

**Files:**

- Change: `src/lytter/app.py:84,636-665`
- Change: `tests/conftest.py`
- Create: `tests/test_lyrics.py`

**Interfaces:**

- Consumes: Existing `fetch_and_cache_lyrics(artist: str, track: str) -> None` and
  `test_db` fixture.
- Produces: `LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"` and LRCLIB results in
  the existing `lyrics` table.

- [ ] **Step 1: Add the schema and failing tests**

Add the existing `lyrics` table schema to `test_db`. Write
`test_lrclib_lyrics_need_no_genius_token`. Remove `GENIUS_TOKEN`, mock `requests.get`,
and return one item with `plainLyrics` equal to `"First line\nSecond line"`. Assert the
exact search parameters and cached text.

Write `test_blank_lrclib_lyrics_cache_an_empty_result`. Return blank and missing
`plainLyrics` values. Assert a cache row exists with `lyrics IS NULL`.

Write `test_failed_lrclib_lookup_caches_an_empty_result`. Make `requests.get` raise
`requests.RequestException`. Remove the Genius token. Assert a cache row exists with
`lyrics IS NULL`.

- [ ] **Step 2: Run the tests and verify failure**

Run: `uv run pytest tests/test_lyrics.py -v` Expected: The success test finds no cache
row. The blank and error tests also find no cache row.

- [ ] **Step 3: Implement the LRCLIB lookup**

Add `LRCLIB_SEARCH_URL`. At the start of `fetch_and_cache_lyrics`, request it with
`artist_name`, `track_name`, the existing user agent, and a 10-second timeout. On status
200, return the first nonblank `plainLyrics` value through the shared `lyrics` variable.
Catch request and payload errors. Remove the early return for a missing Genius token.
Keep the existing cache write.

- [ ] **Step 4: Run the tests and verify success**

Run: `uv run pytest tests/test_lyrics.py -v` Expected: All three tests pass.

- [ ] **Step 5: Run the project checks**

Run: `hk check` Expected: All checks pass.

- [ ] **Step 6: Commit (suggest to user)**

Stop. Give the user the suggested `git add` command and full commit message. Suggested
subject: `feat: add LRCLIB lyrics lookup`. The user commits.

### Task 2: Genius fallback

**Files:**

- Change: `src/lytter/app.py:636-680`
- Test: `tests/test_lyrics.py`

**Interfaces:**

- Consumes: The LRCLIB lookup from Task 1.
- Produces: Genius lyrics only when LRCLIB returns no plain lyrics.

- [ ] **Step 1: Write the failing fallback test**

Write `test_genius_runs_when_lrclib_fails`. Set a fake Genius token. Make the LRCLIB
request raise `requests.RequestException`. Mock Genius to return
`"Genius lyrics\n1 Embed"`. Assert the cached value equals `"Genius lyrics"` and the
LRCLIB request ran.

- [ ] **Step 2: Run the test and verify failure**

Run: `uv run pytest tests/test_lyrics.py::test_genius_runs_when_lrclib_fails -v`
Expected: FAIL because the current code does not call LRCLIB.

- [ ] **Step 3: Keep Genius as the fallback**

Run the existing Genius block only when `lyrics` is empty, a token exists, and
`_lyricsgenius` is available. Keep its cleanup and error handling.

- [ ] **Step 4: Run the lyric tests**

Run: `uv run pytest tests/test_lyrics.py -v` Expected: All tests pass.

- [ ] **Step 5: Run the project checks**

Run: `hk check` Expected: All checks pass.

- [ ] **Step 6: Commit (suggest to user)**

Stop. Give the user the suggested `git add` command and full commit message. Suggested
subject: `fix: retain Genius lyrics fallback`. The user commits.

### Task 3: Schedule every lookup and hide empty results

**Files:**

- Change: `src/lytter/app.py:2596-2625`
- Change: `tests/conftest.py`
- Test: `tests/test_lyrics.py`

**Interfaces:**

- Consumes: `fetch_and_cache_lyrics` from Tasks 1 and 2.
- Produces: A song page without a lyrics card after an empty lookup.

- [ ] **Step 1: Write the failing route test**

Add the existing `track_metadata` table schema to `test_db`. Write
`test_song_hides_lyrics_after_an_empty_lookup`. Insert a fresh empty metadata row for
Paranoid Android.

Remove the Genius token. Return an empty LRCLIB list. Replace `_bg` with immediate
execution. Request the Paranoid Android page twice. Assert the second response has no
lyrics heading and one NULL lyrics row exists.

- [ ] **Step 2: Run the test and verify failure**

Run:
`uv run pytest tests/test_lyrics.py::test_song_hides_lyrics_after_an_empty_lookup -v`
Expected: FAIL because the second response still contains the lyrics heading.

- [ ] **Step 3: Schedule lyrics without a token condition**

Remove both `GENIUS_TOKEN` conditions around the background task calls in `song_stats`.
Keep the initial and stale lookup behavior. Do not change the template.

- [ ] **Step 4: Run the focused tests**

Run: `uv run pytest tests/test_lyrics.py -v` Expected: All lyric tests pass.

- [ ] **Step 5: Run the full test suite**

Run: `uv run pytest` Expected: All tests pass.

- [ ] **Step 6: Run the project checks**

Run: `hk check` Expected: All checks pass.

- [ ] **Step 7: Review the diff**

Confirm that no template change or new dependency exists.

- [ ] **Step 8: Commit (suggest to user)**

Stop. Give the user the suggested `git add` command and full commit message. Suggested
subject: `fix: restore lyrics lookup and empty states`. The user commits.

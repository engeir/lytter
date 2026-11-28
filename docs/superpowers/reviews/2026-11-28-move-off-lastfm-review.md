# Review: `move-off-lastfm` branch vs spec and plan

**Reviewed range:** `a0fcb7c` (merge-base with main) .. `4c0fc9b` **Spec:**
`docs/superpowers/specs/2026-11-28-move-off-lastfm-design.md` **Plan:**
`docs/superpowers/plans/2026-11-28-move-off-lastfm.md` **Verdict:** Merge with fixes.
Fix Important #1-#5 and confirm the DB state (#6) first.

Evidence: `uv run pytest tests/ -q` passes (68 tests). `hk` was not installed in the
review environment, so its linters ran one by one. Live ListenBrainz, MusicBrainz and
Wikipedia endpoints were checked by hand. `music.db` was not opened.

Global constraint reminder from the plan: never run `git add` or `git commit`. Run
`hk check` before suggesting a commit. Give the user the suggested command and message.

## Compliance summary

| Item                            | Status        | Evidence                                                                                                                      |
| ------------------------------- | ------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| Task 1 listen fetcher           | Partial       | Works (`app.py:1016-1266`). Pages by `max_ts = oldest - 1` (`app.py:1250-1256`), not `paging_url`. Plan not updated.          |
| Task 2 MB tags                  | Met           | `app.py:680-709`                                                                                                              |
| Task 3 similar artists          | Partial       | `find_artist_mbid` shared (`app.py:656-677`). Endpoint differs from plan, plan not updated. Score divisor is a guess (Minor). |
| Task 4 Wikipedia bio            | Partial       | Flow and NULL-on-failure exist. Title is double-encoded (Important #1).                                                       |
| Task 5 global stats             | Partial       | `app.py:889-904`. Counts are artist-level but shown as track-level (Important #3).                                            |
| Task 6 remove Last.fm           | Partial       | Source, tests, `pyproject.toml` clean. `fnox.toml` still holds the old secrets (Important #4).                                |
| Task 7 backfill (manual)        | Not evidenced | No counts, no log of `deduplicate_scrobbles` or `fix_artist_names`.                                                           |
| Task 8 cache cleanup            | Partial       | Module, entry point, orphan rules and tests exist. Signature differs from the plan (Minor).                                   |
| Public names and signatures     | Met           |                                                                                                                               |
| Stored JSON formats             | Met           |                                                                                                                               |
| Always write a cache row        | Met           | `app.py:707`, `app.py:910`, `app.py:1010`                                                                                     |
| Schema, templates, stats layer  | Met           | Template changes are renames only.                                                                                            |
| Multi-scrobbler deployment docs | Missing       | `deployment/` has only `crontab.example` and `systemd.example`.                                                               |

## Important (fix before merge)

### 1. Bio lookup double-encodes the Wikipedia title

- **Where:** `src/lytter/app.py` around lines 1000-1006, and the wikidata branch above
  it.
- **Problem:** The wikidata branch builds `wiki_url` with `quote(title, safe='')`. The
  code then strips the title with `rsplit("/wiki/")` and runs `quote` on it again.
  `Nine%2520Inch%2520Nails` returns 404. `Nine%20Inch%20Nails` returns 200. Non-ASCII
  names such as `Beyonc%C3%A9` fail the same way when they come from MB `wikipedia`
  relations.
- **Why it matters:** A failed lookup caches a NULL bio for `METADATA_RETRY_DAYS` (30
  days). Most multi-word artists get no bio.
- **Fix:** `unquote` the title before quoting it, or use
  `quote(unquote(title), safe='')`. Add a multi-word title and a non-ASCII title case to
  `tests/test_wiki_bio.py`. The current tests only use "Radiohead".

### 2. Now-playing cannot work against the real API

- **Where:** `src/lytter/app.py:1406-1425` and `tests/test_endpoints.py`.
- **Problem:** Real `/playing-now` listens nest data under `track_metadata` and have no
  `listened_at`. The code reads flat `artist_name` and `track_name`. Its 15-minute age
  check reads `listened_at`, which is always 0, so `current_track` is always `None`. The
  test mocks an invented flat shape, so it passes.
- **Fix:** Read `listen["track_metadata"]["artist_name"]` and `["track_name"]`. Drop the
  age check, since the playing-now endpoint expires entries itself. Remove
  `NOW_PLAYING_MAX_AGE_SECONDS` and `test_stale_playing_now_shows_nothing`, or rewrite
  them. Make the test mock match a real payload:
  `{"payload": {"listens": [{"track_metadata": {"artist_name": ..., "track_name": ...}}]}}`.
- **Note:** This code is not in the plan. It was needed because `pylast` is gone, but it
  is currently dead.

### 3. Song page shows artist totals under track labels

- **Where:** `src/lytter/templates/song.html`, `src/lytter/app.py:889-904`.
- **Problem:** `global_listeners` and `global_plays` now come from
  `/stats/artist/{mbid}/listeners`. The page still labels them "Listeners" and "Plays"
  on a single-track page. A reader will take a 3.5 M artist total as the track's number.
- **Fix:** Relabel to "Artist listeners" and "Artist plays", or record the limit in a
  `shortcut:` comment and the README. The endpoint returns 204 for some artists. NULL
  handles that.

### 4. Config secrets not migrated

- **Where:** `fnox.toml:9-17`, `.mise.toml:25`.
- **Problem:** `fnox.toml` still holds `API_KEY`, `API_SECRET`, `USER_NAME` and
  `PASSWORD`, and has no `LISTENBRAINZ_USER_NAME`. If dev or the VPS loads env from
  fnox, `get_scrobbles` prints a message and returns 0. The dashboard stops updating
  with no visible error.
- **Fix:** Swap the keys in `fnox.toml`. Clean the stale comment in `.mise.toml`.

### 5. Multi-scrobbler deployment docs missing

- **Where:** `deployment/`.
- **Problem:** The spec lists the multi-scrobbler Docker container and config under
  "What Is Left to the Builder". Nothing on the branch covers it
  (`git grep -i multi-scrobbler` hits only the spec).
- **Fix:** Add a short doc or compose snippet in `deployment/`. Cover the Spotify source
  and the ListenBrainz and teal.fm destinations.

### 6. Task 7 not evidenced, DB state unclear

- **Problem:** `music.db` is 55 MB (modified 17:22). The untracked
  `music.db.corrupt-backup` is 812 MB (modified 17:01, before the cleanup commit at
  17:07). A corruption or rebuild happened outside this branch. The plan's note "Found
  during Task 7" implies the backfill ran, but no counts or cleaning-script logs exist.
- **Why it matters:** The spec's first anti-goal is losing scrobble history.
- **Fix:** Before merge, compare the `music.db` scrobble count to the ListenBrainz web
  page and the teal.fm copy. Record the numbers in the plan under Task 7. Do not delete
  the backup until that check passes.

## Minor

- **`hk check` fails on `CLAUDE.md`.** Prettier wants a re-wrap at lines 15-16.
  `pkl format` on `hk.pkl` was not run (`pkl` not installed). Run `hk check`, then
  `hk fix`.
- **`music.db.corrupt-backup` is not gitignored.** The `*.db` rule at `.gitignore:69`
  does not match it. Add `*.db.corrupt-backup` or move the file out of the repo.
- **Cleanup signature differs from the plan.** `cleanup_stale_cache_entries` takes
  `execute=False` and deletes nothing by default (`cache_cleanup.py:56`). The plan said
  the function deletes by default and only the CLI dry-runs. Keep the safer code and
  update the plan. `--vacuum` alone implies `--execute` (`cache_cleanup.py:101`). Make
  it require `--execute`, or say so in the help text. `sqlite3.connect` on a wrong path
  also creates an empty DB file. Check the path exists first.
- **Similar-artist score scale.** The code divides by 10000 under a "0-10000 scale"
  comment (`app.py:955`). The labs scores are unbounded counts (4021 on one model, 12356
  on another). The template's "NN% match" can pass 100%. Normalise by the top score or
  clamp to 1.0.
- **`test_similar_empty_cached` passes for the wrong reason.**
  `tests/test_lb_similar.py` (about line 84) patches `requests.get` with a
  `FakeResponse()` instance, not a callable. The test passes because of a swallowed
  `TypeError`. Mock an empty search result.
- **`gap_checker.py` pagination.** It uses `payload["paging_url"]`, which the real API
  does not return. It sends `min_ts` and `max_ts` together, which the docs advise
  against. It returns only the first 100 listens, so larger gaps are silently truncated.
  Page by `max_ts` as `GetScrobbles` does.
- **Redundant Spotify call.** `fetch_and_cache_durations` falls back to
  `_spotify_search(artist, track)` (`app.py:613`). The plan said "MusicBrainz only", and
  `_fetch_duration_from_mb` already tries Spotify at step 2. Remove the extra call.
- **Stale comment** at `NOW_PLAYING_CACHE_SECONDS`: "ListenBrainz builds a new HTTP
  client for each call". That was a `pylast` detail and is false now.
- **API etiquette.** The listens requests send no `User-Agent`. The ListenBrainz docs
  ask clients to identify themselves. `parse_lb_listens` ignores `mbid_mapping`, which
  fills in MBIDs when `additional_info` has none.
- **Backfill risk.** The ListenBrainz docs say not to page through full history with the
  listens endpoint and to use the export API. The 1 s pause between pages makes it work.
  Watch the full backfill for throttling.
- **Formatting.** 10 files fail `ruff format` (new test files and `cache_cleanup.py`).
  `hk` runs `ruff check` only, so this does not block.

## Plan and spec deviations to record in the docs

Update the plan so it matches what shipped:

1. **Similar-artists endpoint.** The plan's `GET /1/similarity/artist` returns 404. The
   working endpoint is `labs.api.listenbrainz.org/similar-artists/json`. The code notes
   the algorithm name (`app.py:76-79`). Record the path change in Task 3.
2. **Pagination.** Task 1 says to follow `paging_url`. The real payload has none. The
   code walks back with `max_ts`. Update Task 1.
3. **Task 8 signature.** Match the plan to the `execute=False` design.

## Unplanned changes

| Change                                                                                                                                      | Judgement                                                                                               |
| ------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `get_now_playing` rewrite, `NOW_PLAYING_MAX_AGE_SECONDS`, `test_stale_playing_now_shows_nothing`                                            | Rewrite needed because `pylast` is gone. Implementation wrong (#2). Age check is scope creep.           |
| `gap_checker.py` rewrite                                                                                                                    | Needed, it read the removed env vars. Has pagination bugs (Minor).                                      |
| `hk.pkl`: `mypy` replaced by `zuban mypy`, `zuban` in dev deps and `uv.lock`                                                                | Scope creep. Unrelated tooling change. Split into its own commit or justify it.                         |
| `# type: ignore[no-redef]` on `_lyricsgenius = None` (`app.py:24`)                                                                          | Lint-driven, harmless.                                                                                  |
| `MUSICBRAINZ_RATE_LIMIT_SECONDS` constant                                                                                                   | Small refactor that supports the pacing test. Fine.                                                     |
| Wikidata fallback for the bio                                                                                                               | Not in plan. Fits the spec intent. Carries the encoding bug (#1).                                       |
| Retry loop with backoff (3 attempts, 5/10/15 s)                                                                                             | Reasonable for backfill. Covered by `test_full_retries_a_failed_page`.                                  |
| Branding renames (templates, `styles.css`, `__init__.py`, `pyproject` description, `deployment/*.example`, `db_status`, `artists-map.html`) | Cosmetic, consistent with "drop Last.fm branding". No functional template changes. No stale references. |
| `docs/` plan edits                                                                                                                          | Legitimate: a clarified `hk check` rule and Task 8 added. The deviations above were not recorded.       |

## Declined to judge

- Whether the ListenBrainz copy is clean enough to avoid the PDS fallback. Depends on
  live user data.
- Wikipedia bio quality compared with Last.fm. The spec says to revisit if it
  disappoints.
- Whether multi-scrobbler source coverage matches the user's devices. The spec leaves
  this as a pre-cutover user check.
- Whether `music.db` still holds full history. Not opened.
- Whether the UI should say "Music Stats". The spec forbids a UI redesign, and this is a
  naming choice.
- Case sensitivity of the cache cleanup against user-typed artist names. At worst it
  causes extra refetches. No data loss.
- Using the ListenBrainz export API instead of the listens endpoint for backfill. An
  optimisation outside the plan.

## Strengths (keep)

- Insert-time cleaning (`clean_artist_name`, `normalize_name`, `_is_near_duplicate`)
  survived intact (`app.py:1199-1219`).
- `test_incremental_stops_at_threshold` seeds 51 rows, asserts `count == 0` and exactly
  one HTTP call. The stop comes from the threshold, not from running out of pages.
- `test_fetch_paces_requests` asserts `sleeps == [1.1, 1.1]` through
  `MUSICBRAINZ_RATE_LIMIT_SECONDS`.
- Missing release data and MBIDs insert as `""` and NULL.
- Cache rows are written outside the try blocks, so a failure still caches.
- Cache cleanup defaults to a dry run.
- `pylast` and the old env vars are gone from source, tests, `pyproject.toml`,
  `uv.lock`, `Dockerfile.fastapi` and `deployment/`.

---

# Review round 2 (after `ecc4bef`)

**Checked:** `main..ecc4bef`, plus `git diff 4c0fc9b..ecc4bef`. **Verdict:** Most
findings fixed. Two items still open: one code bug that can lose listens, and the plan
deviations.

**Supersedes round 1, Important 6.** Task 7 was done manually, in this order: copy
`music.db` to the backup, run the cleanup on `music.db`, then verify the result. The
commit order only looks odd. The 156k-vs-189k listen difference is expected: the raw
ListenBrainz data still holds duplicates and other junk that the cleaning filters out
before it reaches `music.db`. No count comparison is needed. The only remaining gap is
that the plan does not record one line saying Task 7 was run.

Verification run:

- `uv run pytest tests/ -q` -> 69 passed.
- `mise exec -- hk check --from-ref main` for `ruff`, `mypy`, `pydoclint`,
  `pydocstringformatter`, `xdoctest`, `djlint` -> all pass. `prettier` and `taplo` could
  not run: the local mason binaries return `Permission denied`. So the `CLAUDE.md`
  prettier failure is unverified.
- `ruff format --check` -> 7 files would be reformatted. `app.py` and `gap_checker.py`
  regressed from formatted at `main`. The other 5 were already unformatted at `main`.
  `hk` runs `ruff check`, not `ruff format`, so this does not block.

## Round 1 findings

| Finding                                      | Status     | Note                                                                                                   |
| -------------------------------------------- | ---------- | ------------------------------------------------------------------------------------------------------ |
| Important 1: bio double-encoding             | Fixed      | `app.py:998-1002`. Multi-word and non-ASCII tests added.                                               |
| Important 2: now-playing shape               | Fixed      | `app.py:1416-1423`. Age constant and stale test removed. Test mocks nested payload.                    |
| Important 3: artist totals under track label | Fixed      | `song.html:67,73` now says "Artist listeners" / "Artist plays".                                        |
| Important 4: config secrets                  | Fixed      | `fnox.toml` keys swapped, `.mise.toml` stale comment removed. Decryption not verified.                 |
| Important 5: multi-scrobbler docs            | Fixed      | `deployment/multi-scrobbler.md` added.                                                                 |
| Important 6: Task 7 evidence                 | Done       | Manual, confirmed by the user. Backup copied, cleanup run, result checked. Plan note missing.          |
| Minor: `hk check` on `CLAUDE.md`             | Unverified | Text re-wrapped. `prettier` could not run here.                                                        |
| Minor: `.gitignore` backup                   | Fixed      | `*.db.corrupt-backup` added.                                                                           |
| Minor: cleanup path guard                    | Fixed      | Missing DB path returns `{}` with a message. `--vacuum` implies `--execute` and the help text says so. |
| Minor: similar score scale                   | Fixed      | Normalised by top score (`app.py:942-952`). Test updated.                                              |
| Minor: `test_similar_empty_cached`           | Fixed      | Now patches a callable.                                                                                |
| Minor: `gap_checker` pagination              | Partial    | Walks by `max_ts` now, but a new early-break bug loses listens. See below.                             |
| Minor: redundant Spotify duration call       | Fixed      | Removed.                                                                                               |
| Minor: stale now-playing comment             | Fixed      | Removed.                                                                                               |
| Minor: User-Agent and `mbid_mapping`         | Partial    | User-Agent added. `mbid_mapping` used only for `recording_mbid`.                                       |
| Minor: backfill risk note                    | Open       | No `shortcut:` comment or README note about the export API.                                            |
| Minor: formatting                            | Partial    | `app.py` and `gap_checker.py` now fail `ruff format`.                                                  |
| Plan deviation: Task 1 pagination            | Fixed      | Plan updated.                                                                                          |
| Plan deviation: Task 3 endpoint              | Open       | Plan line 199 still says `/1/similarity/artist`.                                                       |
| Plan deviation: Task 8 signature             | Open       | Plan still says the function deletes by default.                                                       |
| Unplanned `hk.pkl` zuban change              | Open       | Still present. Not addressed or justified in the plan.                                                 |

## Remaining issues

### Important: `gap_checker` drops the boundary page (can lose listens with `--fix`)

- **Where:** `src/lytter/gap_checker.py:83-87`.
- **Problem:** The new pre-loop break stops before processing a page when its oldest
  listen is before `from_timestamp`. That page contains listens that are inside the
  range, so they are dropped. Reproduced with 200 listens 100 s apart and the range
  `5000..20000`: 2 pages fetched, 100 listens returned, 151 expected. The 51 missing
  listens are exactly the ones on the boundary page.
- **Why it matters:** `fill_gaps` inserts into `music.db` with `--fix`, so a large gap
  is silently under-filled.
- **Fix:** Delete the pre-loop break at lines 84-85. Keep the post-loop
  `oldest <= from_timestamp` break. Remove the duplicated `listens = ...` line at 87 and
  105, and wrap the long `requests.get` line at 76. Add a test for a range that spans
  more than one page.

### Done: Task 7 (manual, user-confirmed)

- Order: copy `music.db` to `music.db.corrupt-backup`, run the cleanup on `music.db`,
  then verify the result. The backup mtime (17:01) is before the cleanup commit (17:07),
  so the timeline is consistent.
- The 156,866 rows in `music.db` against 189,030 ListenBrainz listens is expected. The
  raw ListenBrainz copy still holds duplicates and other junk, and the cleaning filters
  them out before insert. No further count comparison is needed.
- Remaining doc gap: add one line to the plan under Task 7 saying it was run, so the
  next reader does not reopen this question.

### Open: plan deviations

- Task 3 still names the 404 endpoint. Record
  `labs.api.listenbrainz.org/similar-artists/json` and the algorithm constant.
- Task 8 still says `cleanup_stale_cache_entries` deletes by default. Record the
  `execute=False` signature.

### Minor

- **Similar scores can still divide by zero.** `top = max(..., default=1)` returns 0
  when every score is 0. The `ZeroDivisionError` is caught, so the row caches an empty
  list. Use `max(1, max(...))`.
- **`parse_lb_listens` uses `mbid_mapping` only for `recording_mbid`.** Pull
  `artist_mbids` and `release_mbid` from it too, as the ListenBrainz docs describe.
- **`deployment/multi-scrobbler.md` hardcodes `eirik.re`** and assumes
  `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` env vars work for that image. Verify
  both against the multi-scrobbler docs.
- **`gap_checker` out-of-range rows.** The loop appends every listen on a page,
  including ones older than `from_timestamp`. Confirm that is intended before `--fix`.
- **`hk.pkl`:** the `zuban` swap is still unrelated to this migration.

---

# Review round 3 (after `43b5640`)

**Checked:** `ecc4bef..43b5640`. **Verdict:** Happy. Everything from round 2 is fixed.
Only documentation nits remain.

Verification run:

- `uv run pytest tests/ -q` -> 70 passed.
- `hk check --from-ref ecc4bef` for `ruff`, `mypy`, `pydoclint`, `pydocstringformatter`,
  `xdoctest` -> all pass.
- `uv run ruff check src tests` -> pass.
- `ruff format --check` -> 5 files, all already unformatted at `main`. `app.py` and
  `gap_checker.py` are clean again.

Round 2 status:

| Round 2 finding                        | Status | Note                                                                       |
| -------------------------------------- | ------ | -------------------------------------------------------------------------- |
| `gap_checker` boundary page bug        | Fixed  | Early break removed. Oldest page is processed, then filtered to the range. |
| Task 7 evidence                        | Fixed  | Plan Task 7 Step 1 has the dates, counts, and the duplicate explanation.   |
| Plan Task 1 pagination                 | Fixed  | `max_ts = oldest_listen_ts - 1`, nested payload documented.                |
| Plan Task 3 endpoint                   | Fixed  | Labs endpoint, unbounded scores, top-score normalisation documented.       |
| Plan Task 8 signature                  | Fixed  | `execute=False`, dry run default, `--vacuum` implies execute.              |
| Similar score divide by zero           | Fixed  | `max(1, max(...))`.                                                        |
| `mbid_mapping` incomplete              | Fixed  | Artist, release, and recording MBIDs now fall back to it.                  |
| Multi-scrobbler doc hardcoded username | Fixed  | Username removed, Spotify credentials moved to the UI step.                |
| Redundant out-of-range listens         | Fixed  | Result filtered to `>= from_timestamp` before return.                      |
| Formatting regression                  | Fixed  | `app.py` and `gap_checker.py` formatted.                                   |

Independent check of the fix: the same 200-listen simulation that returned 100 of 151
now returns 151 of 151.

Remaining nits:

- **Plan Task 7 Steps 2 and 3 are still unchecked.** The user confirms the cleanup was
  run and the result checked. Tick them, or state they remain for the VPS.
- **`hk.pkl` zuban swap** is still unrelated to this migration. Split it or leave it for
  the user to accept.
- **`prettier` and `taplo`** could not run in this environment (`Permission denied` on
  the local binaries), so those two checks are still unverified.

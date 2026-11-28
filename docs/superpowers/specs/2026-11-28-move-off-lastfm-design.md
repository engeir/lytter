# Move Off Last.fm Design

**Date:** 2026-11-28 **Status:** Approved

## Problem

Last.fm needs a paid plan for API access from 1 December. Lytter depends on the Last.fm
API for two things. One is listen history (`GetScrobbles` in `app.py`). The other is
metadata: tags, bio, similar artists, global listeners and plays, album art, and
popularity. Both must move to new sources.

## Intent and Why

Keep Lytter alive as a personal Last.fm statistics dashboard, with the same stats and
pages, fed by data the user owns or gets for free. The user already migrates full
history to both teal.fm (atproto) and ListenBrainz. Scrobbling from devices happens
through multi-scrobbler, not through Lytter.

## Goals

- Listen history comes from the ListenBrainz API into `music.db` (SQLite).
- Full backfill of old history, then incremental updates with the same
  consecutive-existing-scrobbles stop behaviour.
- Metadata replacements per feature (see table below).
- Stats, charts, templates, and the `music.db` schema stay untouched.
- Multi-scrobbler runs as a Docker container on the VPS, next to Lytter.

## Non-Goals

- Lytter does not scrobble from devices itself. Multi-scrobbler does that.
- No write path to teal.fm from Lytter. teal.fm is a destination of multi-scrobbler and
  a backup copy of the data.
- No UI redesign.

## Data State (November 2026)

- teal.fm holds the `lastfm.csv` this repo generated from the VPS `music.db`. It matches
  the VPS database up to the export date, a few days back. This copy is clean.
- ListenBrainz holds a raw Last.fm sync, not the CSV. It holds more listens than the
  user wants, and the same cleaning must apply to those listens.
- Consequence: the insert-time cleaning in `GetScrobbles` must survive the rewrite, and
  a full backfill needs the whole-database cleaning scripts after it. If the
  ListenBrainz copy proves too dirty, a backfill from the PDS (teal.fm records) is the
  fallback.

## Anti-Goals (Failure Modes)

- Losing scrobble history during the switch. The database and the two external copies
  (ListenBrainz, teal.fm) must hold the full history.
- Silently empty stats pages. Failed metadata fetches must degrade gracefully, as the
  current code already does (NULL caching).

## Constraints

- The VPS runs Lytter in Docker today. New pieces must fit that pattern.
- ListenBrainz, MusicBrainz, Spotify, and Genius APIs are free tier.
- Rate limits: MusicBrainz (1 req/s) and Spotify are already handled in the code. The
  new ListenBrainz fetcher must respect their rate limit too.

## Approaches Considered

### Listen store

- **A: Read from ListenBrainz API (chosen).** Mature, free, stable API. Each listen
  carries MusicBrainz IDs, which feed the existing MusicBrainz metadata path. Cost:
  Lytter depends on their service.
- **B: Read raw scrobble records from the user's atproto PDS (teal.fm lexicons).** Full
  ownership, no middle-man, readable by other atproto music apps (rocksky, tempo). Cost:
  young lexicons, more churn, more code. Kept as a future option. The SQLite layer makes
  a switch cheap later.
- **C: Self-host Maloja as the store.** Python, self-hosted, but one more service to
  maintain and weaker metadata linkage than ListenBrainz.

### Similar artists

- **A: ListenBrainz collaborative-filter models (chosen).** ListenBrainz computes
  similar artists for artist radio and serves them through their API. Covers artists the
  user never plays. Cost: verify the exact endpoint during the build.
- **B: Compute co-listen statistics from the user's own history.** Works offline but
  only covers artists the user already plays. Much more work for worse coverage.

### Bio

- **A: Wikipedia extract via MusicBrainz artist relations (chosen).** Free, cached like
  the old bio. Cost: shorter and drier text than Last.fm bios. This is the piece to
  revisit if quality disappoints.
- **B: Drop the bio feature.** Rejected. The user wants it.

### Metadata feature map

| Feature                | Old source | New source                          |
| ---------------------- | ---------- | ----------------------------------- |
| Artist tags            | Last.fm    | MusicBrainz (already in code)       |
| Album art              | Last.fm    | Spotify (already in code)           |
| Track/album popularity | Last.fm    | Spotify (already in code)           |
| Similar artists        | Last.fm    | ListenBrainz CF endpoint            |
| Artist bio             | Last.fm    | Wikipedia via MusicBrainz relations |
| Global listeners/plays | Last.fm    | ListenBrainz statistics             |

## Decisions Made by the User

1. Listen store: **A** (ListenBrainz API).
2. Metadata: keep tags, bio, art, popularity, similar artists, and global listeners and
   plays. The global counts now come from ListenBrainz.
3. Multi-scrobbler runs on the VPS (Docker).
4. Old history: full re-import from ListenBrainz after migration completes.

## What Is Left to the Builder

- The exact ListenBrainz endpoints and their pagination and rate limits: listens
  endpoint for history, similar-artists endpoint from the CF models.
- How the new fetcher class replaces `GetScrobbles` behind the same call sites
  (`update_db.py`, `cron_updater.py`, `background_updater.py`).
- Config: new env variables (`LISTENBRAINZ_TOKEN` or none if the API is public), removal
  of `API_KEY`, `API_SECRET`, `USER_NAME`, `PASSWORD`, and pyproject dependency changes
  (drop `pylast`).
- Deployment: multi-scrobbler container and config in the VPS setup docs.

## Risks

- The ListenBrainz similar-artists endpoint may not exist in the form remembered.
  Fallback: use their published data dumps or reconsider approach B.
- Multi-scrobbler source coverage must match the user's devices (Spotify via API, TV
  apps through the server they stream from). Confirm before cutting over.

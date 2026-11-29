# Lyrics lookup design

Date: 2026-11-29

## Intent

Restore lyrics for known songs and stop permanent loading. Hide the lyrics card when no
source returns lyrics.

## Findings

The song route starts a fetch only when `GENIUS_TOKEN` exists. A missing cache row
renders as loading. The local `fnox` configuration contains a token, but its age
identity file is absent. The application process receives no token.

## Approved approach

Search LRCLIB with the artist and track names. This source needs no token. Use plain
lyrics from the search results. Try Genius next when no plain lyrics exist and its token
is available.

Schedule the lookup without a token check. Cache lyrics or an empty result after the
lookup. Keep the existing 90-day retry period. Hide the lyrics card for a cached empty
result.

The first request can show loading while the background task runs. A later request shows
lyrics or hides the card. No automatic page refresh is part of this change.

## Alternatives

A Genius-only fix does not work when the token is unavailable. NetEase needs an
unofficial API. Add it only if the two selected sources give poor coverage.

## Scope

Change `src/lytter/app.py`, `src/lytter/templates/song.html`, and tests. Add no
dependency. Test LRCLIB success, Genius fallback, empty results, and the hidden card.

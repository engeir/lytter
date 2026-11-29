# Charts page design

Date: 2026-11-29

## Intent

Add four charts from lastfmstats.com to Lytter. The charts are:

1. Most statistically unlikely per month.
2. Listening diversity.
3. Scrobbles by discovery year.
4. Race chart.

The first release shows artists only. The user wants feature parity with the reference
site. The other item types can come later.

## Findings

I read the reference source at `felhag/lastfm-stats-web`.

- The race chart partly exists. `/charts/genre/ranking` animates Plotly frames with a
  play button and a slider. The new race chart reuses that pattern.
- `/discovery` groups artists by first year. It is a badge list. It is not the stacked
  area chart.
- Lytter has no diversity chart and no z-score chart.
- `musiclibrary` holds a unix `timestamp`, the names, and the normalized keys.
- The key columns (`artist_key`, and so on) merge name variants. The existing dashboard
  code groups by `artist_key`.
- No chart endpoint caches its result. Each one runs a query per request.

## Goals

- A new `/charts` page in the top navigation.
- Four Plotly charts, all artist based.
- Pure helper functions for the math. Unit tests cover the math.
- Endpoint tests cover the JSON shape.

## Non-goals

- No album or track charts in the first release.
- No result cache.
- No change to the existing genre race chart.

## Anti-goals

- A slow page is a failure. Each chart must answer in about one second on the real
  database.
- A chart with wrong grouping is a failure. Two name variants of one artist must count
  as one artist.

## Constraints

- The stack is FastAPI, Jinja2, and Plotly. Use them.
- Add no dependency.
- The database schema stays the same.
- Group by `artist_key`. Show a readable name from the `artist` column.
- Follow the existing endpoint style. Return `fig.to_dict()`.
- Follow the existing page style. Use one card per chart. Load the JSON with `fetch` and
  call `Plotly.newPlot`.

## Approaches

**A. One new `/charts` page with four endpoints. (picked)**

All four charts live on one page. Each chart has its own JSON endpoint. The page copies
the reference site layout. The cost is one more nav item. The benefit is a single place
for these charts.

**B. Spread the charts across existing pages.**

The discovery-year chart goes to `/discovery`. The race chart goes to `/all-time`. The
diversity chart goes to `/yearly`. The cost is four small edits in four templates. The
benefit is no new nav item. The charts become hard to find.

**C. One endpoint that returns all four figures.**

The page makes one request. The cost is a slow first paint. The cost is a hard failure
when one chart fails. The benefit is one request.

The user picked A, and artists only for the first release.

## Design

### Page and routes

- `GET /charts` returns the HTML page.
- `GET /charts/unlikely` returns the z-score figure.
- `GET /charts/diversity` returns the diversity figure.
- `GET /charts/discovery-years` returns the stacked area figure.
- `GET /charts/race` returns the race figure.

Add a "Charts" link to the nav in `base.html`. The `/charts` path has no clash. The
existing routes are `/charts/listening-timeline` and `/charts/genre/ranking`. They keep
their paths.

### Shared helpers

- `_month_artist_counts(conn)` returns a dict of `month -> {artist_key: count}` and a
  dict of `artist_key -> display name`.
- The display name is the artist name of the artist's most recent scrobble. This avoids
  an old name variant.
- `_month_range(first, last)` returns every `YYYY-MM` between two months.

### Chart 1. Scrobbles by discovery year

For each artist, find the discovery year. The discovery year is the year of the artist's
first scrobble.

Build a matrix. Rows are discovery years. Columns are calendar years. A cell holds the
scrobble count for artists discovered in that year. Count only scrobbles at or after the
discovery year.

Draw a stacked area chart. Stack to percent. Add a line for the number of new artists in
each year. The line uses a second y-axis.

### Chart 2. Listening diversity

For each month, count the plays per artist. Then compute two values:

- Top 5 share = the sum of the five largest counts, divided by the month total,
  times 100.
- Variety score = `exp(-sum(p * ln(p)))`, where `p` is one artist's share of the month.

Draw two lines. Top 5 share uses the left y-axis in percent. Variety score uses the
right y-axis. The right axis has no decimals.

### Chart 3. Most statistically unlikely per month

For each artist, walk the months from the artist's first month to the global last month.
A month with no play counts as zero. The global last month is the same for every artist.

Keep a running mean and a running `M2` (Welford). For each month compute:

- `std = sqrt(M2 / count)`
- `z = (plays - mean) / std`, or zero when `std` is zero or `count` is below two.

Keep the artist with the highest `z` for the month. Drop the month when `z` is zero or
below. Keep only entries with a running mean of at least 1.0 play per month.

Draw a column chart. The x-axis is hidden. The y-axis is the z-score. Each artist keeps
one colour. The tooltip shows the month, the plays, the mean, and the std.

### Chart 4. Race chart

Count the plays per artist per month. Then take a running total.

Pick a candidate pool. The pool is the top 30 artists by final total. A smaller pool
keeps the frames small. This matches the genre race chart.

For each month, take the top 10 artists of the pool by running total. Build one Plotly
frame per month. Use `categoryorder="array"` with the frame order. Add a play button and
a slider, as in the genre race chart.

The reference has a cumulative mode and a rolling-window mode. The first release uses
cumulative mode only.

## Tests

- Unit tests for the diversity math and the z-score math, on synthetic month data.
- Endpoint tests. Each route returns 200 and a dict with `data` and `layout`.
- A test that two name variants of one artist merge into one row.

## Performance

I measured the real database (`music.db`):

- 156 866 rows.
- 6 825 artists.
- 180 months.
- The month-and-artist query takes about 0.09 s.
- The z-score walk is 6 825 artists times 180 months, about 1.2 million steps.

Each endpoint stays below the one-second goal.

## Calls made in the builder check

- The race chart candidate pool is the top 30 artists by final total. Each frame shows
  the top 10 of the pool. This matches the genre race chart.
- The race chart uses monthly frames. This matches the reference. The animation is long.
- The palette is the genre palette.
- The race frame duration is 900 ms.

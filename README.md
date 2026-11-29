# lytter

Music statistics dashboard built with FastAPI. Tracks scrobbles, displays listening
history, and generates music stats with Plotly visualizations.

## Configuration

Create `.env` with:

```bash
LISTENBRAINZ_USER_NAME=your_listenbrainz_username
LISTENBRAINZ_TOKEN=your_listenbrainz_token   # optional, raises rate limits
GENIUS_TOKEN=your_genius_api_token           # optional, for lyrics
SPOTIFY_CLIENT_ID=your_spotify_client_id     # optional, improves duration accuracy
SPOTIFY_CLIENT_SECRET=your_spotify_client_secret
```

## Install

### Run with Docker

**First time setup:**

```bash
# Create database file with correct permissions (important!)
touch music.db
sudo chown 1000:1000 music.db
```

Then run the container:

```bash
# Pull and run latest
docker pull ghcr.io/engeir/lytter:latest
docker run -d \
  --name lytter \
  --restart unless-stopped \
  -p 8000:8000 \
  -v ./music.db:/app/music.db \
  --env-file .env \
  ghcr.io/engeir/lytter:latest

# Or specific version
docker pull ghcr.io/engeir/lytter:2026.11.6
```

Or use docker compose:

```bash
mise run du   # or: docker compose up -d
```

### Database Updates

Set up a cron job to update scrobbles automatically:

```bash
# Add to crontab (every 15 minutes)
*/15 * * * * docker exec lytter uv run lytter-cron >> ~/lytter-cron.log 2>&1
```

Manual update:

```bash
docker exec lytter uv run lytter-update
```

## Local Development

### Quick Start

```bash
# Install dependencies
mise run i  # or: uv sync
# Set up environment variables
fnox export -f env -o .env
# Run dev server
mise run r  # or: uv run lytter
# Access at http://localhost:8000

# Code quality
hk fix
```

### Build & Push to Registry

Deploying new versions with

```bash
# Build, tag, and push (all-in-one)
mise run dbp

# Or step by step:
mise run db   # Build: docker compose build
mise run dt   # Tag for registry
mise run dp   # Push to registry
```

> To push to the GitHub container registry, create a PAT with read, write, delete
> package rights, then export the token and login, as described
> [here](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#authenticating-with-a-personal-access-token-classic).

### Database Updates

The app fetches scrobbles incrementally (only new ones since last update).

```bash
# Manual update
uv run lytter-update
# Background updater (runs continuously)
uv run lytter-background
# Cron updater
uv run lytter-cron
# Check status
uv run lytter-status
# Check for gaps
uv run lytter-gaps
# Fetch durations for all tracks missing them
uv run lytter-duration
# Also retry previously failed lookups
uv run lytter-duration --retry-failed
# Re-fetch durations for the entire library (e.g. after adding a new source)
uv run lytter-duration --force
# Remove likely duplicate song scrobbles
uv run lytter-deduplicate
# Rename artists that carry a scrobbler unit suffix, e.g. "(on Bad)"
uv run lytter-fix-artists
```

**Or as modules:**

```bash
uv run python -m lytter.update_db
uv run python -m lytter.cron_updater
```

## Architecture

- **Framework**: FastAPI with Jinja2 templates + HTMX
- **Database**: SQLite (music.db)
- **APIs**: ListenBrainz API (listens, now playing, stats), MusicBrainz (tags, bio,
  MBIDs), Spotify (art, popularity), Genius API (lyrics)
- **Visualizations**: Plotly charts
- **Styling**: Centralized CSS with variables (GitHub Dark theme)
- **Deployment**: Single Docker container
- **Structure**: Modern src/ layout with reusable macros

### Features

- **Dashboard**: Now playing, listening timeline, recent favorites, top artists
- **Artist Pages**: Listening history charts, top songs/albums
- **Album/Song Pages**: Detailed stats with breadcrumb navigation
- **Yearly Stats**: Time patterns (24h/weekly), top 20 lists, monthly ranking evolution
- **Search**: Fuzzy artist search with Unicode normalization
- **HTMX**: Server-side rendering for dynamic content (minimal JavaScript)

## References

- [ListenBrainz API docs](https://listenbrainz.readthedocs.io/en/latest/users/api/)
- [Icons: Lucide](https://lucide.dev/)
- [Mise task runner](https://mise.jdx.dev/)

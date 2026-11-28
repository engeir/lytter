# multi-scrobbler deployment

multi-scrobbler listens to your playback sources and forwards every listen to
ListenBrainz and teal.fm. Lytter then reads from ListenBrainz.

## Docker Compose

```yaml
services:
  multi-scrobbler:
    image: foxxmd/multi-scrobbler:latest
    container_name: multi-scrobbler
    # user: "1000:1000"  # UID:GID from `id -u` and `id -g`; the image default is root
    restart: unless-stopped
    ports:
      - "9078:9078" # web UI for configuration and logs
    environment:
      - TZ=Europe/Oslo
      - MB_PRESETS=default,sensible,native
      - BASE_URL=https://scrobble.eirik.re:9078 # set this when you open the UI from another machine
      - SPOTIFY_TRANSFORMS=musicbrainz
    volumes:
      - ./config:/config
```

On a Linux host, run `id -u` and `id -g`, then set `user: "UID:GID"` so the container
owns its config files. If you open the dashboard from another machine, set `BASE_URL` to
the address you use in the browser.

## Sources

Configure in the web UI at port 9078, or in `config/config.json`:

- **Spotify**: enter your client ID and secret in the Spotify source settings, then
  grant the callback URL access. multi-scrobbler polls your listening history.
- **Subsonic/Jellyfin/Plex**: point the source at your media server. TV apps and other
  clients that stream from your server get covered through it.

## MusicBrainz matching

multi-scrobbler matches sources against MusicBrainz before it scrobbles. It then fills
in missing data and normalises names. Lytter relies on MBIDs, so this improves the data
quality. `MB_PRESETS=default,sensible,native` is already in the compose file above. Add
the transform for each source you use:

- `SPOTIFY_TRANSFORMS=musicbrainz`
- `JELLYFIN_TRANSFORMS=musicbrainz`
- `PLEX_TRANSFORMS=musicbrainz`

## Destinations

- **ListenBrainz**: token from https://listenbrainz.org/settings/ and your ListenBrainz
  username.
- **teal.fm**: log in through the atproto flow in the web UI.

## Checks before cut-over

1. Play one track on each device you use and confirm the listen lands in both
   destinations.
2. Confirm the ListenBrainz listens feed shows the track with the right artist and
   album, because Lytter copies exactly what ListenBrainz holds.

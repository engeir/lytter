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
      # - ADMIN_SETUP_PW=choose-a-password  # set once before first start, see below
      - BASE_URL=https://scrobble.eirik.re:9078 # set this when you open the UI from another machine
      - SPOTIFY_TRANSFORMS=musicbrainz
    volumes:
      - ./config:/config
```

On a Linux host, run `id -u` and `id -g`, then set `user: "UID:GID"` so the container
owns its config files. If you open the dashboard from another machine, set `BASE_URL` to
the address you use in the browser, with the right protocol (`https://scrobble.eirik.re`
through a reverse proxy, no port) and no port when the proxy serves the normal ports.

The image runs as a non-root user (UID 65532), even when Docker itself runs as root. The
error message names the user. If you get `EACCES: permission denied, access '/config'`,
the host directory is owned by root. Fix it, then start the container again:

```bash
chown -R 65532:65532 ./config
docker compose up -d
```

Alternative: set `user: "UID:GID"` in the compose file to the owner of the host
directory instead.

## Sources

Configure in the web UI at port 9078, or in `config/config.json`:

- **Spotify**: create an app at https://developer.spotify.com (needs a Premium account)
  and enter the client ID and secret in the Spotify source settings in the web UI.
  Spotify rejects plain-HTTP redirect URIs, so set the app's Redirect URI and the
  source's `redirectUri` to `https://scrobble.eirik.re/callback`. Note: ENV
  configuration for a Spotify source also needs `SPOTIFY_ID` and `SPOTIFY_NAME`; the web
  UI asks for no such extra fields, so the web UI is the easier path.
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

## Set an admin password

If you open the dashboard from the internet (a public domain like `scrobble.eirik.re`),
the dashboard shows a warning until you set a password. Two ways, from the upstream docs
at /security/authentication/:

1. **ENV (recommended for a public domain):** set `ADMIN_SETUP_PW` in the compose
   environment before the first start. It is only used while the admin has no password,
   and the instance ignores it afterwards. Then restart the container.
2. **Dashboard:** open `/setup` and enter the setup token printed in the container logs.
   A token is required when you connect from the internet.

Change the username and password later in Settings -> Account. If you forget the
password, set `ADMIN_RESET_PW` and restart, then remove it again.

## Checks before cut-over

1. Play one track on each device you use and confirm the listen lands in both
   destinations.
2. Confirm the ListenBrainz listens feed shows the track with the right artist and
   album, because Lytter copies exactly what ListenBrainz holds.

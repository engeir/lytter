# multi-scrobbler deployment

multi-scrobbler listens to your playback sources and forwards every listen to
ListenBrainz and teal.fm. Lytter then reads from ListenBrainz.

## Docker Compose

```yaml
services:
  multi-scrobbler:
    image: foxxmd/multi-scrobbler:latest
    container_name: multi-scrobbler
    restart: unless-stopped
    ports:
      - "8078:8078" # web UI for configuration and logs
    environment:
      - TZ=Europe/Oslo
      - SPOTIFY_CLIENT_ID=your_spotify_client_id
      - SPOTIFY_CLIENT_SECRET=your_spotify_client_secret
    volumes:
      - ./config:/config
```

## Sources

Configure in the web UI at port 8078, or in `config/config.json`:

- **Spotify**: give the Spotify source your client ID and secret, then grant the
  callback URL access. multi-scrobbler polls your listening history.
- **Subsonic/Jellyfin/Plex**: point the source at your media server. TV apps and other
  clients that stream from your server get covered through it.

## Destinations

- **ListenBrainz**: token from https://listenbrainz.org/settings/, username `eirik.re`.
- **teal.fm**: log in through the atproto flow in the web UI.

## Checks before cut-over

1. Play one track on each device you use and confirm the listen lands in both
   destinations.
2. Confirm the ListenBrainz listens feed shows the track with the right artist and
   album, because Lytter copies exactly what ListenBrainz holds.

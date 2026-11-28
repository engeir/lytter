#!/usr/bin/env python3
"""Export scrobbles from the database to Last.fm CSV format for malachite."""

import csv
import datetime
import sqlite3
import sys

from lytter.app import DB_NAME


def main():
    """Export scrobbles to stdout as Last.fm CSV."""
    outfile = sys.stdout
    if len(sys.argv) > 1:
        outfile = open(sys.argv[1], "w", newline="", encoding="utf-8")  # noqa: SIM115

    try:
        with sqlite3.connect(DB_NAME) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT timestamp, artist, artist_mbid, album, album_mbid,
                       track, track_mbid
                FROM musiclibrary
                ORDER BY timestamp
                """
            )
            rows = cursor.fetchall()

        writer = csv.writer(outfile)
        writer.writerow(
            ["uts", "utc_time", "artist", "artist_mbid", "album", "album_mbid", "track", "track_mbid"]
        )
        for row in rows:
            ts, artist, artist_mbid, album, album_mbid, track, track_mbid = row
            utc_time = datetime.datetime.fromtimestamp(int(ts), tz=datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow([ts, utc_time, artist or "", artist_mbid or "", album or "", album_mbid or "", track or "", track_mbid or ""])

        if outfile is not sys.stdout:
            print(f"Exported {len(rows)} scrobbles to {sys.argv[1]}")
            outfile.close()
        else:
            # Send count to stderr so stdout stays clean CSV
            print(f"Exported {len(rows)} scrobbles", file=sys.stderr)

    except sqlite3.OperationalError:
        print("Database not found. Run 'uv run lytter-update' to initialize.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

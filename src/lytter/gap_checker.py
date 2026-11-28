#!/usr/bin/env python3
"""Check for gaps in the scrobbles database and fill them."""

import argparse
import os
import sqlite3
import time
from datetime import datetime, timedelta

import requests
from dotenv import load_dotenv

from lytter.app import DB_NAME, clean_artist_name, normalize_name

load_dotenv()

USER_NAME = os.environ.get("LISTENBRAINZ_USER_NAME")


def find_timestamp_gaps(hours_back=24, gap_threshold=3600):
    """Find suspicious gaps in timestamps.

    Args:
        hours_back: How many hours back to check
        gap_threshold: Gap in seconds that's considered suspicious (default 1 hour)
    """
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()

        # Get timestamps from last N hours
        cutoff_time = int((datetime.now() - timedelta(hours=hours_back)).timestamp())

        cursor.execute(
            """
            SELECT timestamp FROM musiclibrary
            WHERE timestamp > ?
            ORDER BY timestamp DESC
        """,
            (cutoff_time,),
        )

        timestamps = [row[0] for row in cursor.fetchall()]

    gaps = []
    for i in range(len(timestamps) - 1):
        gap = int(timestamps[i]) - int(timestamps[i + 1])
        if gap > gap_threshold:
            gaps.append(
                {
                    "newer_ts": timestamps[i],
                    "older_ts": timestamps[i + 1],
                    "gap_seconds": gap,
                    "newer_time": datetime.fromtimestamp(int(timestamps[i])),
                    "older_time": datetime.fromtimestamp(int(timestamps[i + 1])),
                }
            )

    return gaps


def fetch_scrobbles_in_range(from_timestamp, to_timestamp):
    """Fetch listens from the ListenBrainz API in a specific time range."""
    all_scrobbles = []

    if not USER_NAME:
        print("LISTENBRAINZ_USER_NAME is not set, cannot fetch listens")
        return all_scrobbles

    url = (
        f"https://api.listenbrainz.org/1/user/{USER_NAME}/listens"
        f"?max_ts={to_timestamp}&count=100"
    )

    while url:
        try:
            response = requests.get(
                url,
                headers={"User-Agent": "lytter/1.0 (https://github.com/engeir/lytter)"},
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as e:
            print(f"Error fetching listens: {e}")
            break

        listens = payload.get("payload", {}).get("listens") or []
        for listen in listens:
            meta = listen.get("track_metadata") or {}
            info = meta.get("additional_info") or {}
            mapping = info.get("mbid_mapping") or {}
            artist_mbids = info.get("artist_mbids") or mapping.get("artist_mbids") or []
            all_scrobbles.append(
                {
                    "artist": meta.get("artist_name") or "",
                    "artist_mbid": artist_mbids[0] if artist_mbids else None,
                    "album": meta.get("release_name") or "",
                    "album_mbid": info.get("release_mbid")
                    or mapping.get("release_mbid"),
                    "track": meta.get("track_name") or "",
                    "track_mbid": info.get("recording_mbid")
                    or mapping.get("recording_mbid"),
                    "timestamp": int(listen.get("listened_at") or 0),
                }
            )

        # Keep only listens inside the requested range
        all_scrobbles = [
            row for row in all_scrobbles if row["timestamp"] >= from_timestamp
        ]

        # ListenBrainz serves pages newest first; walk back by the oldest listen
        if not listens:
            break
        oldest = min(int(li.get("listened_at") or 0) for li in listens)
        if oldest <= from_timestamp:
            break
        url = (
            f"https://api.listenbrainz.org/1/user/{USER_NAME}/listens"
            f"?max_ts={oldest - 1}&count=100"
        )
        time.sleep(1)

    return all_scrobbles


def fill_gaps(gaps, dry_run=True):
    """Fill identified gaps by fetching missing scrobbles."""
    if not gaps:
        print("No gaps found!")
        return 0

    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.cursor()
        total_added = 0

        for gap in gaps:
            print(
                f"\n🔍 Checking gap: {gap['gap_seconds']}s between {gap['newer_time']} and {gap['older_time']}"
            )

            # Fetch scrobbles in this time range
            scrobbles = fetch_scrobbles_in_range(gap["older_ts"], gap["newer_ts"])
            print(f"Found {len(scrobbles)} scrobbles from API in this range")

            added_count = 0
            for scrobble in scrobbles:
                # Check if this scrobble already exists
                cursor.execute(
                    "SELECT 1 FROM musiclibrary WHERE timestamp = ?",
                    (scrobble["timestamp"],),
                )
                if not cursor.fetchone():
                    if not dry_run:
                        artist = clean_artist_name(scrobble["artist"])
                        try:
                            cursor.execute(
                                """
                                INSERT INTO musiclibrary
                                (artist, artist_mbid, album, album_mbid, track, track_mbid, timestamp,
                                 artist_key, album_key, track_key)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                                (
                                    artist,
                                    scrobble["artist_mbid"],
                                    scrobble["album"],
                                    scrobble["album_mbid"],
                                    scrobble["track"],
                                    scrobble["track_mbid"],
                                    scrobble["timestamp"],
                                    normalize_name(artist, "artist"),
                                    normalize_name(scrobble["album"] or "", "album"),
                                    normalize_name(scrobble["track"], "track"),
                                ),
                            )
                            conn.commit()
                            added_count += 1
                        except sqlite3.IntegrityError:
                            pass  # Already exists
                    else:
                        added_count += 1

            if dry_run:
                print(f"Would add {added_count} missing scrobbles")
            else:
                print(f"Added {added_count} missing scrobbles")
            total_added += added_count
    return total_added


def main():
    """Check for and optionally fill gaps in scrobbles database."""
    parser = argparse.ArgumentParser(
        description="Check for and fill gaps in scrobbles database"
    )
    parser.add_argument(
        "--hours", type=int, default=24, help="Hours back to check for gaps"
    )
    parser.add_argument(
        "--gap-threshold", type=int, default=3600, help="Gap threshold in seconds"
    )
    parser.add_argument(
        "--fix", action="store_true", help="Actually fix gaps (default is dry run)"
    )

    args = parser.parse_args()

    print(
        f"🔍 Checking for gaps in last {args.hours} hours (threshold: {args.gap_threshold}s)"
    )

    gaps = find_timestamp_gaps(args.hours, args.gap_threshold)

    if not gaps:
        print("✅ No suspicious gaps found!")
        return

    print(f"\n⚠️  Found {len(gaps)} suspicious gaps:")
    for i, gap in enumerate(gaps, 1):
        print(
            f"{i}. {gap['gap_seconds']}s gap between {gap['newer_time']} and {gap['older_time']}"
        )

    if args.fix:
        print("\n🔧 Filling gaps...")
        total_added = fill_gaps(gaps, dry_run=False)
        print(f"\n✅ Added {total_added} missing scrobbles")
    else:
        print("\n📋 Dry run - to actually fix gaps, use --fix")
        total_would_add = fill_gaps(gaps, dry_run=True)
        print(f"\n📊 Would add {total_would_add} missing scrobbles")


if __name__ == "__main__":
    main()

"""Read ReccoBeats metadata by exact Spotify track ID."""

import json
import os
import re
import shutil
import subprocess

import spotify_mix as sm


BATCH_SIZE = 40


def spotify_id(track):
    match = re.fullmatch(r"spotify:track:([A-Za-z0-9]{22})", track.get("uri") or "")
    return match[1] if match else None


def lookup_batch(ids):
    curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
    if not curl:
        raise RuntimeError("ReccoBeats needs curl for catalogue lookups.")
    url = "https://api.reccobeats.com/v1/audio-features?ids=" + ",".join(ids)
    try:
        result = subprocess.run(
            [curl, "--disable", "--fail", "--silent", "--show-error", "--max-time", "10",
             "-H", "Accept: application/json", "--", url],
            capture_output=True, check=True, timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        payload = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RuntimeError("ReccoBeats catalogue lookup was unavailable.") from None
    rows = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("ReccoBeats returned an unexpected response.")

    requested = set(ids)
    matches = {}
    ambiguous = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("href"), str):
            continue
        track_id = row["href"].removeprefix("https://open.spotify.com/track/")
        if track_id not in requested or row["href"] == track_id:
            continue
        try:
            bpm = sm.parse_positive_bpm(row.get("tempo"))
        except (ValueError, TypeError, OverflowError):
            bpm = None
        key, mode = row.get("key"), row.get("mode")
        features = (bpm, sm.normalize_camelot(key, mode) if type(key) is int and type(mode) is int else None)
        if track_id in matches and features != matches[track_id]:
            ambiguous.add(track_id)
        matches[track_id] = features
    return {track_id: candidate for track_id, candidate in matches.items() if track_id not in ambiguous}

"""Optional GetSongBPM metadata lookup for the local bridge."""

import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import spotify_mix as sm


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value or "")).casefold() if c.isalnum())


def match_recording(results, track):
    artists = track.get("artists") or []
    if len(artists) != 1:
        return None
    title = _normalized(track.get("name"))
    artist = _normalized(artists[0])
    album = _normalized(track.get("album"))
    matches = set()
    for row in results:
        if not isinstance(row, dict):
            continue
        listed_artist = row.get("artist")
        listed_album = row.get("album")
        if (not isinstance(listed_artist, dict) or _normalized(listed_artist.get("name")) != artist
                or _normalized(row.get("title")) != title):
            continue
        if not album or not isinstance(listed_album, dict) or _normalized(listed_album.get("title")) != album:
            continue
        try:
            bpm = sm.parse_positive_bpm(row.get("tempo"))
        except (TypeError, ValueError, OverflowError):
            bpm = None
        open_key = re.fullmatch(r"(1[0-2]|[1-9])([md])", str(row.get("open_key") or ""))
        if open_key:
            number, mode = open_key.groups()
            key = str((int(number) + 6) % 12 + 1) + ("A" if mode == "m" else "B")
        else:
            try:
                key = sm.normalize_camelot(row.get("key_of"))
            except ValueError:
                key = None
        matches.add((bpm, key))
    return next(iter(matches)) if len(matches) == 1 else None


def lookup(track, api_key):
    artists = track.get("artists") or []
    if len(artists) != 1 or not track.get("album") or not track.get("name"):
        return None
    query = urllib.parse.urlencode({
        "type": "both", "lookup": f"song:{track['name']} artist:{artists[0]}", "limit": 20,
    })
    request = urllib.request.Request(
        "https://api.getsong.co/search/?" + query,
        headers={"X-API-KEY": api_key, "Accept": "application/json"},
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=8) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError(f"GetSongBPM returned HTTP {exc.code}.") from None
    except (OSError, ValueError) as exc:
        raise RuntimeError("GetSongBPM could not complete the lookup.") from None
    results = payload.get("search") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise RuntimeError("GetSongBPM returned an unexpected response.")
    return match_recording(results, track)


def agrees(track, candidate):
    if not candidate or not track.get("bpm") or not track.get("camelot"):
        return False
    bpm, key = candidate
    return bool(bpm and key == track["camelot"] and
                min(abs(track["bpm"] - bpm * scale) for scale in (0.5, 1, 2)) <= 2)

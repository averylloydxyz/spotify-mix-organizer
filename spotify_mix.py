"""Spotify Mix playlist organizer: BPM-primary, Camelot-key-secondary ordering.

Zero external dependencies (Python 3.12+ stdlib).
Uses the official Spotify Web API with Authorization Code + PKCE and the
current /v1/playlists/{id}/items endpoints (preserving added_at timestamps via
in-place reorder moves). Ordering is heuristic (multi-start nearest-neighbor +
2-opt + Or-opt).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import html
import http.server
import json
import math
import os
import pathlib
import re
import secrets
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any

API_BASE = "https://api.spotify.com/v1"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = (
    "playlist-read-private "
    "playlist-read-collaborative "
    "playlist-modify-public "
    "playlist-modify-private"
)

BASE_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / ".spotify_config.json"
TOKEN_PATH = BASE_DIR / ".spotify_token.json"
CACHE_PATH = BASE_DIR / "bpm_cache.json"
BACKUPS_DIR = BASE_DIR / "backups"

VALID_CONFIDENCE = {"high", "medium", "low"}

# Pitch class (0=C .. 11=B) -> Camelot number for major (B) and minor (A).
MAJOR_CAMELOT = {0: 8, 7: 9, 2: 10, 9: 11, 4: 12, 11: 1, 6: 2, 1: 3, 8: 4, 3: 5, 10: 6, 5: 7}
MINOR_CAMELOT = {9: 8, 4: 9, 11: 10, 6: 11, 1: 12, 8: 1, 3: 2, 10: 3, 5: 4, 0: 5, 7: 6, 2: 7}
CAMELOT_TO_NAME = {
    "1A": "G#m", "2A": "Ebm", "3A": "Bbm", "4A": "Fm", "5A": "Cm", "6A": "Gm",
    "7A": "Dm", "8A": "Am", "9A": "Em", "10A": "Bm", "11A": "F#m", "12A": "C#m",
    "1B": "B", "2B": "F#", "3B": "Db", "4B": "Ab", "5B": "Eb", "6B": "Bb",
    "7B": "F", "8B": "C", "9B": "G", "10B": "D", "11B": "A", "12B": "E",
}
NOTE_TO_PC = {
    "C": 0, "B#": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3,
    "E": 4, "FB": 4, "F": 5, "E#": 5, "F#": 6, "GB": 6, "G": 7,
    "G#": 8, "AB": 8, "A": 9, "A#": 10, "BB": 10, "B": 11, "CB": 11,
}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def load_json(path: pathlib.Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def parse_positive_bpm(val: Any) -> float:
    if isinstance(val, bool):
        raise ValueError(f"Invalid BPM: {val!r}")
    bpm = float(val)
    if not math.isfinite(bpm) or bpm <= 0:
        raise ValueError(f"BPM must be a finite positive number, got {val!r}")
    return bpm


def extract_playlist_id(value: str) -> str:
    value = value.strip()
    m = re.fullmatch(r"https?://open\.spotify\.com/(?:intl-[\w-]+/)?playlist/([A-Za-z0-9]+)/?(?:[?#].*)?", value)
    if m:
        return m.group(1)
    m = re.fullmatch(r"spotify:playlist:([A-Za-z0-9]+)", value)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]+", value):
        return value
    raise ValueError(f"Invalid playlist ID or URL: {value}")


def track_cache_key(track: dict[str, Any]) -> str:
    uri = (track.get("uri") or "").strip()
    if uri and not uri.startswith("spotify:local:"):
        return uri
    title = re.sub(r"\s+", " ", str(track.get("name") or "").strip().lower())
    if not title or title == "<unavailable>":
        return ""
    raw_artists = track.get("artists") or []
    artists = ", ".join(str(a).strip() for a in raw_artists if str(a).strip()) if isinstance(raw_artists, list) else str(raw_artists).strip()
    artists = re.sub(r"\s+", " ", artists.lower())
    return f"name::{artists} - {title}" if artists else f"name::{title}"


def normalize_camelot(key_val: Any, mode: Any = None) -> str | None:
    """Convert Camelot ('8A'), standard key ('Am', 'CM', 'F# minor', 'Db'), or Spotify (pitch_class, mode)."""
    if key_val is None or key_val == "":
        return None
    if isinstance(key_val, int) and not isinstance(key_val, bool):
        if key_val < 0 or key_val > 11 or mode not in (0, 1):
            return None
        return f"{MAJOR_CAMELOT[key_val]}B" if mode == 1 else f"{MINOR_CAMELOT[key_val]}A"

    s = str(key_val).strip()
    if not s:
        return None
    m = re.fullmatch(r"(1[0-2]|[1-9])\s*([AaBb])", s)
    if m:
        return f"{int(m.group(1))}{m.group(2).upper()}"

    # Keep case sensitivity for quality so 'CM' = C major and 'Cm' = C minor.
    m = re.fullmatch(r"([A-Ga-g])([#b♯♭]?)\s*(maj(?:or)?|MAJ(?:OR)?|min(?:or)?|MIN(?:OR)?|m|M)?", s)
    if not m:
        raise ValueError(f"Unrecognized musical key: {key_val!r} (use e.g. '8A', 'Am', 'F#m', 'C', 'Eb major')")
    note = m.group(1).upper() + m.group(2).replace("♯", "#").replace("♭", "B").upper()
    pc = NOTE_TO_PC.get(note)
    if pc is None:
        raise ValueError(f"Unrecognized note in key: {key_val!r}")
    qual = m.group(3) or ""
    is_minor = qual == "m" or qual.lower() in ("min", "minor")
    return f"{MINOR_CAMELOT[pc]}A" if is_minor else f"{MAJOR_CAMELOT[pc]}B"


def metadata_agrees(track, candidate):
    if not candidate or not track.get("bpm") or not track.get("camelot"):
        return False
    bpm, key = candidate
    return bool(bpm and key == track["camelot"] and
                min(abs(track["bpm"] - bpm * scale) for scale in (0.5, 1, 2)) <= 2)


def parse_camelot(camelot: str) -> tuple[int, str]:
    m = re.fullmatch(r"(1[0-2]|[1-9])([AB])", camelot)
    if not m:
        raise ValueError(f"Invalid Camelot code: {camelot!r}")
    return int(m.group(1)), m.group(2)


def camelot_relation(key_a: str | None, key_b: str | None) -> tuple[float, str]:
    """Return (penalty, label) for transitioning from key_a to key_b on the Camelot wheel."""
    if not key_a or not key_b:
        return 5.5, "unknown key"
    na, ma = parse_camelot(key_a)
    nb, mb = parse_camelot(key_b)
    diff = abs(na - nb)
    dist = min(diff, 12 - diff)
    same_mode = ma == mb

    if dist == 0 and same_mode:
        return 0.0, "same key"
    if dist == 0 and not same_mode:
        return 1.5, "relative major/minor"
    if dist == 1 and same_mode:
        return 1.5, "harmonic step (±1)"
    if dist == 1 and not same_mode:
        return 5.0, "diagonal (±1, mode flip)"
    if dist == 2 and same_mode:
        return 4.5, "energy boost (±2)"
    if dist == 2 and not same_mode:
        return 7.5, "mood shift (±2, mode flip)"
    if dist == 3 and same_mode:
        return 8.5, "key shift (±3)"
    if dist <= 5:
        return 10.5, f"weak match (dist {dist})"
    return 12.0, "strong key clash (dist 6)"


def bpm_relation(bpm_a: float, bpm_b: float) -> tuple[float, str, float]:
    """Return (penalty, label, effective_bpm_b) comparing direct, half-time, and double-time matches."""
    bpm_a = parse_positive_bpm(bpm_a)
    bpm_b = parse_positive_bpm(bpm_b)
    candidates = [
        (bpm_b, "direct", 0.0),
        (bpm_b * 2.0, "x2", 6.0),
        (bpm_b / 2.0, "÷2", 6.0),
    ]
    best: tuple[float, str, float] | None = None
    for eff_b, mode, extra in candidates:
        pct = abs(eff_b - bpm_a) / max(bpm_a, eff_b) * 100.0
        cost = pct * 1.8 + (pct ** 1.6) * 0.5 + extra
        if mode == "direct":
            label = f"{bpm_b - bpm_a:+.1f} BPM ({pct:.1f}%)"
        else:
            label = f"incoming {mode} → eff {eff_b:.1f} ({pct:.1f}%)"
        if best is None or cost < best[0]:
            best = (cost, label, eff_b)
    assert best is not None
    return best


def transition_cost(
    a: dict[str, Any],
    b: dict[str, Any],
    key_weight: float = 1.0,
    direction: str = "free",
) -> tuple[float, dict[str, Any]]:
    bpm_a = parse_positive_bpm(a["bpm"])
    bpm_b = parse_positive_bpm(b["bpm"])
    b_cost, b_label, eff_b = bpm_relation(bpm_a, bpm_b)
    k_cost_raw, k_label = camelot_relation(a.get("camelot"), b.get("camelot"))
    k_cost = k_cost_raw * key_weight

    dir_cost = 0.0
    if direction == "asc" and eff_b < bpm_a:
        dir_cost = (bpm_a - eff_b) / bpm_a * 100.0 * 1.5
    elif direction == "desc" and eff_b > bpm_a:
        dir_cost = (eff_b - bpm_a) / eff_b * 100.0 * 1.5

    total = round(b_cost + k_cost + dir_cost, 3)
    return total, {
        "cost": total,
        "bpm_cost": round(b_cost, 2),
        "key_cost": round(k_cost, 2),
        "direction_cost": round(dir_cost, 2),
        "bpm_note": b_label,
        "key_note": k_label,
        "effective_bpm_to": round(eff_b, 2),
    }


def _path_cost(order: list[int], matrix: list[list[float]]) -> float:
    return sum(matrix[order[i]][order[i + 1]] for i in range(len(order) - 1))


def _two_opt(order: list[int], matrix: list[list[float]], lock_first: bool) -> list[int]:
    """Local 2-opt segment-reversal pass using O(1) prefix-sum cost deltas."""
    n = len(order)
    if n < 4:
        return order
    start_lo = 1 if lock_first else 0
    best = list(order)
    improved = True
    while improved:
        improved = False
        fwd = [0.0] * n
        rev = [0.0] * n
        for k in range(n - 1):
            fwd[k + 1] = fwd[k] + matrix[best[k]][best[k + 1]]
            rev[k + 1] = rev[k] + matrix[best[k + 1]][best[k]]
        for i in range(start_lo, n - 1):
            for j in range(i + 1, n):
                old_c = fwd[j] - fwd[i]
                new_c = rev[j] - rev[i]
                if i > 0:
                    old_c += matrix[best[i - 1]][best[i]]
                    new_c += matrix[best[i - 1]][best[j]]
                if j + 1 < n:
                    old_c += matrix[best[j]][best[j + 1]]
                    new_c += matrix[best[i]][best[j + 1]]
                if new_c + 1e-9 < old_c:
                    best[i : j + 1] = best[i : j + 1][::-1]
                    improved = True
                    break
            if improved:
                break
    return best


def _or_opt(order: list[int], matrix: list[list[float]], lock_first: bool) -> list[int]:
    """Single-node relocate pass using O(1) cost deltas."""
    n = len(order)
    if n < 3:
        return order
    start_lo = 1 if lock_first else 0
    best = list(order)
    improved = True
    while improved:
        improved = False
        for i in range(start_lo, n):
            node = best[i]
            prev_i = best[i - 1] if i > 0 else None
            next_i = best[i + 1] if i + 1 < n else None
            remove_delta = 0.0
            if prev_i is not None:
                remove_delta -= matrix[prev_i][node]
            if next_i is not None:
                remove_delta -= matrix[node][next_i]
            if prev_i is not None and next_i is not None:
                remove_delta += matrix[prev_i][next_i]

            rem_len = n - 1
            for j in range(start_lo, rem_len + 1):
                if j == i:
                    continue
                # Map insertion slot j in `rem` back to neighbors in `best`.
                def rem_at(pos: int) -> int:
                    return best[pos] if pos < i else best[pos + 1]

                insert_delta = 0.0
                left = rem_at(j - 1) if j > 0 else None
                right = rem_at(j) if j < rem_len else None
                if left is not None and right is not None:
                    insert_delta -= matrix[left][right]
                if left is not None:
                    insert_delta += matrix[left][node]
                if right is not None:
                    insert_delta += matrix[node][right]

                if remove_delta + insert_delta + 1e-9 < 0.0:
                    best.pop(i)
                    best.insert(j, node)
                    improved = True
                    break
            if improved:
                break
    return best


def optimize_order(
    tracks: list[dict[str, Any]],
    key_weight: float = 1.0,
    direction: str = "free",
    anchor_index: int | None = None,
) -> tuple[list[int], list[dict[str, Any]], float]:
    """Heuristic open-path optimizer (multi-start NN + 2-opt + Or-opt) over positive-BPM tracks."""
    if not math.isfinite(key_weight) or key_weight < 0:
        raise ValueError(f"key_weight must be finite and >= 0, got {key_weight!r}")
    n = len(tracks)
    if n == 0:
        return [], [], 0.0
    if n == 1:
        parse_positive_bpm(tracks[0]["bpm"])
        return [0], [], 0.0

    matrix: list[list[float]] = [[0.0] * n for _ in range(n)]
    for i in range(n):
        parse_positive_bpm(tracks[i]["bpm"])
        for j in range(n):
            if i == j:
                continue
            cost, _ = transition_cost(tracks[i], tracks[j], key_weight=key_weight, direction=direction)
            matrix[i][j] = cost

    if anchor_index is not None:
        starts = [anchor_index]
    else:
        by_bpm = sorted(range(n), key=lambda idx: float(tracks[idx]["bpm"]))
        if n <= 30:
            starts = by_bpm
        else:
            step = (n - 1) / 29
            starts = sorted({by_bpm[round(k * step)] for k in range(30)})

    lock_first = anchor_index is not None
    best_order: list[int] | None = None
    best_cost = math.inf

    for s in starts:
        visited = {s}
        order = [s]
        while len(order) < n:
            cur = order[-1]
            nxt = min((j for j in range(n) if j not in visited), key=lambda j: matrix[cur][j])
            visited.add(nxt)
            order.append(nxt)
        c = _path_cost(order, matrix)
        if c < best_cost:
            best_cost = c
            best_order = order

    assert best_order is not None
    best_order = _two_opt(best_order, matrix, lock_first=lock_first)
    best_order = _or_opt(best_order, matrix, lock_first=lock_first)
    best_cost = round(_path_cost(best_order, matrix), 3)

    transitions = []
    for i in range(n - 1):
        a, b = best_order[i], best_order[i + 1]
        _, info = transition_cost(tracks[a], tracks[b], key_weight=key_weight, direction=direction)
        info["from_index"] = a
        info["to_index"] = b
        transitions.append(info)
    return best_order, transitions, best_cost


def compute_reorder_moves(current_ids: list[int], target_ids: list[int]) -> list[dict[str, int]]:
    """Compute contiguous PUT reorder moves turning current_ids into target_ids.

    Uses unique slot IDs (original indices) so duplicate tracks in a playlist never collide.
    """
    if len(current_ids) != len(target_ids) or sorted(current_ids) != sorted(target_ids):
        raise ValueError("current_ids and target_ids must be permutations of the same elements")
    cur = list(current_ids)
    n = len(cur)
    moves: list[dict[str, int]] = []
    for dst in range(n):
        if cur[dst] == target_ids[dst]:
            continue
        src = cur.index(target_ids[dst], dst)
        length = 1
        while src + length < n and dst + length < n and cur[src + length] == target_ids[dst + length]:
            length += 1
        moves.append({"range_start": src, "range_length": length, "insert_before": dst})
        block = cur[src : src + length]
        del cur[src : src + length]
        cur[dst:dst] = block
    assert cur == target_ids
    return moves


# --- Spotify Web API (PKCE OAuth2) ---

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    retries: int = 3,
) -> dict[str, Any]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    # Only retry explicit HTTP 429 rate-limit rejections; never retry timed-out mutating requests.
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, method=method)
        for name, value in req_headers.items():
            if name.lower() == "authorization":
                req.add_unredirected_header(name, value)
            else:
                req.add_header(name, value)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            with e:
                body = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and "QUOTA_EXCEEDED" not in body.upper() and attempt < retries:
                ra = e.headers.get("Retry-After")
                try:
                    wait = max(1, math.ceil(float(ra))) if ra else 2
                except (ValueError, OverflowError):
                    wait = 2
                time.sleep(wait)
                continue
            raise RuntimeError(f"Spotify API {method} {url} failed ({e.code}): {body}") from e


def get_client_config() -> dict[str, str]:
    cfg = load_json(CONFIG_PATH, {}) or {}
    client_id = os.environ.get("SPOTIFY_CLIENT_ID") or cfg.get("client_id") or ""
    redirect_uri = os.environ.get("SPOTIFY_REDIRECT_URI") or cfg.get("redirect_uri") or DEFAULT_REDIRECT_URI
    return {"client_id": client_id.strip(), "redirect_uri": redirect_uri.strip()}


def _exchange_token(payload: dict[str, str]) -> dict[str, Any]:
    body = urllib.parse.urlencode(payload).encode("utf-8")
    tok = _http_json(
        "POST",
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    return tok


class _LoopbackHTTPServer(http.server.HTTPServer):
    def __init__(self, server_address: tuple[str, int], handler_cls: type[http.server.BaseHTTPRequestHandler], ipv6: bool = False):
        if ipv6:
            self.address_family = socket.AF_INET6
        super().__init__(server_address, handler_cls)


def cmd_auth(args: argparse.Namespace) -> None:
    cfg = get_client_config()
    client_id = (args.client_id or cfg["client_id"]).strip()
    redirect_uri = (args.redirect_uri or cfg["redirect_uri"]).strip()
    if not client_id:
        sys.exit(
            "Missing Spotify Client ID. Create a free app at https://developer.spotify.com/dashboard\n"
            f"Add redirect URI: {redirect_uri}\n"
            "Then run: py spotify_mix.py auth --client-id YOUR_CLIENT_ID"
        )
    parsed = urllib.parse.urlparse(redirect_uri)
    if parsed.hostname == "localhost":
        sys.exit("Spotify banned 'localhost' redirect URIs. Use http://127.0.0.1:8888/callback instead.")
    if parsed.hostname not in ("127.0.0.1", "::1") or not parsed.port:
        sys.exit(f"Redirect URI must be a loopback address with explicit port (e.g. {DEFAULT_REDIRECT_URI}).")

    save_json(CONFIG_PATH, {"client_id": client_id, "redirect_uri": redirect_uri})

    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    state = _b64url(secrets.token_bytes(16))

    params = urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
    })
    auth_url = f"{AUTH_URL}?{params}"
    result: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            p = urllib.parse.urlparse(self.path)
            if p.path != (parsed.path or "/"):
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(p.query)
            if qs.get("state", [""])[0] != state:
                result["error"] = "state_mismatch"
            elif "error" in qs:
                result["error"] = qs["error"][0]
            elif "code" in qs:
                result["code"] = qs["code"][0]
            else:
                result["error"] = "missing_code"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Authenticated! You can close this tab." if "code" in result else f"Auth error: {result.get('error')}"
            self.wfile.write(f"<html><body><h2>{html.escape(msg)}</h2></body></html>".encode("utf-8"))

        def log_message(self, fmt: str, *a: Any) -> None:
            return

    server = _LoopbackHTTPServer((parsed.hostname, parsed.port), Handler, ipv6=(parsed.hostname == "::1"))
    server.timeout = 180
    try:
        print(f"Opening browser for Spotify authorization...\nIf it doesn't open, visit:\n{auth_url}", flush=True)
        if not args.no_browser:
            try:
                webbrowser.open(auth_url)
            except Exception as e:
                print(f"Could not open browser automatically ({e}); open the URL above manually.", flush=True)

        deadline = time.time() + 180
        while "code" not in result and "error" not in result and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if "error" in result or "code" not in result:
        sys.exit(f"Authorization failed: {result.get('error', 'timed out')}")

    tok = _exchange_token({
        "client_id": client_id,
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    })
    tok["client_id"] = client_id
    save_json(TOKEN_PATH, tok)
    print(f"Saved token to {TOKEN_PATH}")


def get_access_token() -> str:
    tok = load_json(TOKEN_PATH)
    if not tok:
        sys.exit("Not authenticated. Run: py spotify_mix.py auth --client-id YOUR_CLIENT_ID")
    if time.time() < float(tok.get("expires_at", 0)) - 60:
        return tok["access_token"]
    refresh = tok.get("refresh_token")
    client_id = tok.get("client_id") or get_client_config()["client_id"]
    if not refresh or not client_id:
        sys.exit("Token expired and cannot refresh. Re-run: py spotify_mix.py auth")
    try:
        new_tok = _exchange_token({
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        })
    except RuntimeError as e:
        raise RuntimeError(f"Token refresh failed (re-run `py spotify_mix.py auth`): {e}") from e
    new_tok["client_id"] = client_id
    if "refresh_token" not in new_tok:
        new_tok["refresh_token"] = refresh
    save_json(TOKEN_PATH, new_tok)
    return new_tok["access_token"]


def spotify_request(method: str, path_or_url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    url = path_or_url if path_or_url.startswith("http") else f"{API_BASE}{path_or_url}"
    if not url.startswith(API_BASE + "/"):
        raise ValueError("Refusing a pagination URL outside the Spotify API.")
    headers = {"Authorization": f"Bearer {get_access_token()}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    return _http_json(method, url, headers=headers, data=data)


def _item_identity(item: dict[str, Any]) -> str:
    """Identity token used to verify live playlist contents match plan/backup."""
    if item.get("uri"):
        return str(item["uri"])
    return f"<unavailable:{item.get('name') or ''}>"


def fetch_playlist_snapshot(playlist_id: str) -> dict[str, Any]:
    meta = spotify_request("GET", f"/playlists/{playlist_id}?fields=id,name,snapshot_id,owner(display_name,id)")
    items: list[dict[str, Any]] = []
    url = f"/playlists/{playlist_id}/items?limit=50&additional_types=track,episode"
    used_legacy = False
    reported_total: int | None = None
    while url:
        try:
            page = spotify_request("GET", url)
        except RuntimeError as e:
            # Restrict legacy /tracks fallback strictly to the very first page.
            if not used_legacy and not items and "(404)" in str(e) and "/items" in url:
                used_legacy = True
                url = f"/playlists/{playlist_id}/tracks?limit=50&additional_types=track,episode"
                continue
            raise
        if reported_total is None and page.get("total") is not None:
            reported_total = int(page["total"])
        for entry in page.get("items") or []:
            idx = len(items)
            # Feb 2026 Spotify API uses "item"; older responses used "track".
            obj = entry.get("item") if "item" in entry else entry.get("track")
            if not obj:
                items.append({
                    "orig_index": idx,
                    "uri": None,
                    "name": "<unavailable>",
                    "artists": [],
                    "type": "unavailable",
                    "is_local": False,
                    "movable": False,
                })
                continue
            uri = obj.get("uri")
            is_local = bool(entry.get("is_local") or obj.get("is_local") or (uri and uri.startswith("spotify:local:")))
            obj_type = obj.get("type") or ("episode" if uri and uri.startswith("spotify:episode:") else "track")
            movable = bool(uri) and not is_local
            artists = [a.get("name", "") for a in (obj.get("artists") or [])] if isinstance(obj.get("artists"), list) else []
            if not artists and isinstance(obj.get("show"), dict) and obj["show"].get("name"):
                artists = [obj["show"]["name"]]
            items.append({
                "orig_index": idx,
                "id": obj.get("id"),
                "uri": uri,
                "name": obj.get("name") or "",
                "artists": artists,
                "album": (obj.get("album") or {}).get("name") if isinstance(obj.get("album"), dict) else None,
                "duration_ms": obj.get("duration_ms"),
                "added_at": entry.get("added_at"),
                "is_local": is_local,
                "type": obj_type,
                "movable": movable,
            })
        url = page.get("next") or ""

    if reported_total is not None and len(items) != reported_total:
        raise RuntimeError(
            f"Playlist pagination inconsistent: expected {reported_total} items, received {len(items)}. Retry export."
        )
    after_meta = spotify_request("GET", f"/playlists/{playlist_id}?fields=snapshot_id")
    if meta.get("snapshot_id") and after_meta.get("snapshot_id") and after_meta["snapshot_id"] != meta["snapshot_id"]:
        raise RuntimeError("Playlist changed while fetching snapshot. Retry export.")
    return {
        "playlist_id": meta.get("id", playlist_id),
        "name": meta.get("name", ""),
        "snapshot_id": meta.get("snapshot_id", ""),
        "owner": (meta.get("owner") or {}).get("display_name") or (meta.get("owner") or {}).get("id"),
        "endpoint_mode": "tracks" if used_legacy else "items",
        "exported_at": now_iso(),
        "items": items,
    }


def validate_order(target: Any, items: list[dict[str, Any]], *, check_pinned: bool = True) -> None:
    if (not isinstance(target, list) or any(type(i) is not int for i in target)
            or sorted(target) != list(range(len(items)))):
        raise ValueError("Target indices must be an exact permutation of the playlist slots.")
    if check_pinned and any(not item.get("movable", True) and target[i] != i for i, item in enumerate(items)):
        raise ValueError("Plan changes the position of a pinned item.")


def apply_order_to_spotify(
    playlist_id: str,
    target_orig_indices: list[int],
    expected_snapshot_id: str | None,
    expected_identities: list[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
    rollback: bool = False,
) -> dict[str, Any]:
    live = fetch_playlist_snapshot(playlist_id)
    if live["playlist_id"] != playlist_id or not live.get("snapshot_id"):
        sys.exit("Cannot verify live playlist ID and snapshot.")
    if expected_snapshot_id and live["snapshot_id"] != expected_snapshot_id and not force:
        sys.exit(
            f"Playlist changed since plan was built (expected snapshot {expected_snapshot_id}, "
            f"got {live['snapshot_id']}). Re-export/re-plan, or pass --force."
        )
    live_identities = [_item_identity(i) for i in live["items"]]
    if expected_identities is not None and live_identities != expected_identities:
        sys.exit(
            "Live playlist track sequence does not match the plan/backup. "
            "Refusing to mutate the wrong playlist or stale order; re-export and re-plan."
        )
    n = len(live["items"])
    try:
        validate_order(target_orig_indices, live["items"], check_pinned=not rollback)
    except ValueError as exc:
        sys.exit(str(exc))
    moves = compute_reorder_moves(list(range(n)), target_orig_indices)
    endpoint = f"/playlists/{playlist_id}/{live['endpoint_mode']}"
    if dry_run:
        return {"dry_run": True, "moves": moves, "move_count": len(moves), "endpoint": endpoint}

    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = BACKUPS_DIR / f"{playlist_id}-{ts}-{secrets.token_hex(2)}.json"
    save_json(backup_path, live)
    print(f"Backup saved to {backup_path} (before {len(moves)} move(s)).", file=sys.stderr, flush=True)

    snap = live["snapshot_id"]
    completed: list[dict[str, Any]] = []
    try:
        for move in moves:
            res = spotify_request("PUT", endpoint, {**move, "snapshot_id": snap})
            if not res.get("snapshot_id"):
                raise RuntimeError("Missing updated snapshot. The last move may have succeeded.")
            snap = res["snapshot_id"]
            completed.append({"move": move, "snapshot_id": snap})

        after = fetch_playlist_snapshot(playlist_id)
        expected_after_ids = [live_identities[i] for i in target_orig_indices]
        verified = [_item_identity(i) for i in after["items"]] == expected_after_ids
        if not verified:
            raise RuntimeError("Final playlist order did not match the approved plan.")
    except (Exception, SystemExit, KeyboardInterrupt) as exc:
        idx = len(completed)
        recovery_path = backup_path.with_suffix(".recovery.json")
        save_json(recovery_path, {
            "playlist_id": playlist_id,
            "backup_path": str(backup_path),
            "completed_move_count": idx,
            "total_move_count": len(moves),
            "completed_moves": completed,
            "failed_move_index": idx if idx < len(moves) else None,
            "failed_move": moves[idx] if idx < len(moves) else None,
            "last_snapshot_id": snap,
            "error": str(exc),
            "recorded_at": now_iso(),
        })
        raise RuntimeError(
            f"Apply or verification failed ({exc}). {idx} move(s) already applied. "
            f"Recovery log: {recovery_path}. Inspect the live order before restoring with "
            f'py spotify_mix.py rollback "{backup_path}"'
        ) from exc
    return {
        "applied": True,
        "verified": verified,
        "backup_path": str(backup_path),
        "move_count": len(moves),
        "new_snapshot_id": after["snapshot_id"] or snap,
        "endpoint": endpoint,
    }


def merge_cache(
    items: list[dict[str, Any]],
    cache: dict[str, dict[str, Any]],
    use_spotify_hints: bool = False,
) -> list[dict[str, Any]]:
    """Merge bpm_cache.json into items; verified cache entries override stale embedded metadata."""
    merged = []
    for raw in items:
        item = dict(raw)
        key = track_cache_key(item)
        item["cache_key"] = key
        c = cache.get(key) or {} if key else {}

        bpm = c.get("bpm") if c.get("bpm") is not None else item.get("bpm")
        camelot = normalize_camelot(c.get("camelot") or c.get("key"), c.get("mode"))
        if not camelot:
            camelot = normalize_camelot(item.get("camelot") or item.get("key"), item.get("mode"))
        if use_spotify_hints:
            if bpm is None and item.get("spotify_bpm") is not None:
                try:
                    bpm = parse_positive_bpm(item["spotify_bpm"])
                    item.setdefault("source", "spotify_mix")
                except (ValueError, TypeError, OverflowError):
                    pass
            if not camelot and item.get("spotify_camelot"):
                try:
                    camelot = normalize_camelot(item["spotify_camelot"])
                except ValueError:
                    pass
        if bpm is not None:
            item["bpm"] = parse_positive_bpm(bpm)
        if camelot:
            item["camelot"] = camelot
            item["key_name"] = CAMELOT_TO_NAME.get(camelot)
        for field in ("source", "note", "confidence"):
            if c.get(field):
                item[field] = c[field]
        merged.append(item)
    return merged


# --- CLI Commands ---

def cmd_playlists(args: argparse.Namespace) -> None:
    playlists = []
    url = "/me/playlists?limit=50"
    while url:
        page = spotify_request("GET", url)
        for p in page.get("items") or []:
            count = (p.get("items") or {}).get("total")
            if count is None:
                count = (p.get("tracks") or {}).get("total")
            playlists.append({
                "id": p.get("id"),
                "name": p.get("name"),
                "count": count,
                "owner": (p.get("owner") or {}).get("display_name") or (p.get("owner") or {}).get("id"),
                "public": p.get("public"),
                "snapshot_id": p.get("snapshot_id"),
            })
        url = page.get("next") or ""
    print(json.dumps(playlists, indent=2, ensure_ascii=False))


def cmd_export(args: argparse.Namespace) -> None:
    pid = extract_playlist_id(args.playlist)
    snap = fetch_playlist_snapshot(pid)
    cache = load_json(CACHE_PATH, {}) or {}
    snap["items"] = merge_cache(snap["items"], cache)
    missing = [i for i in snap["items"] if i.get("movable", True) and (i.get("bpm") is None or not i.get("camelot"))]
    snap["missing_metadata_count"] = len(missing)
    if args.out:
        out_path = pathlib.Path(args.out)
        save_json(out_path, snap)
        print(json.dumps({
            "saved": str(out_path),
            "playlist_id": snap["playlist_id"],
            "name": snap["name"],
            "total_items": len(snap["items"]),
            "missing_metadata_count": len(missing),
        }, indent=2))
    else:
        print(json.dumps(snap, indent=2, ensure_ascii=False))


def cmd_set_meta(args: argparse.Namespace) -> None:
    cache = load_json(CACHE_PATH, {}) or {}
    entries: list[dict[str, Any]] = []
    if args.batch:
        raw = load_json(pathlib.Path(args.batch))
        if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
            entries = raw["entries"]
        elif isinstance(raw, list):
            entries = raw
        elif isinstance(raw, dict):
            entries = []
            for k, v in raw.items():
                if not isinstance(v, dict):
                    sys.exit(f"Invalid batch entry for {k!r}: expected JSON object.")
                entries.append({"cache_key": k, **v})
        else:
            sys.exit("--batch JSON must be a list of entries, {entries: [...]}, or a map of key -> object.")
    else:
        if args.bpm is None:
            sys.exit("Provide --bpm (or use --batch file.json).")
        entries = [{
            "uri": args.uri,
            "name": args.name,
            "artists": [a.strip() for a in args.artists.split(",") if a.strip()] if args.artists else [],
            "bpm": args.bpm,
            "key": args.key,
            "source": args.source,
            "note": args.note,
            "confidence": args.confidence,
        }]

    updated = 0
    for e in entries:
        if not isinstance(e, dict):
            sys.exit(f"Invalid metadata entry (expected object): {e!r}")
        cache_key = str(e.get("cache_key") or e.get("key_id") or track_cache_key(e) or "").strip()
        if not cache_key or cache_key in ("name::", "name::-"):
            sys.exit(f"Entry missing valid uri/cache_key or track name: {e}")
        if "bpm" not in e or e["bpm"] is None:
            sys.exit(f"Entry missing bpm for {cache_key}")
        bpm = parse_positive_bpm(e["bpm"])
        camelot = normalize_camelot(e.get("camelot") or e.get("key"), e.get("mode"))
        conf = e.get("confidence")
        if conf is not None and str(conf) not in VALID_CONFIDENCE:
            sys.exit(f"Invalid confidence {conf!r} for {cache_key} (use high, medium, or low).")
        rec = dict(cache.get(cache_key) or {})
        rec["bpm"] = bpm
        if camelot:
            rec["camelot"] = camelot
            rec["key_name"] = CAMELOT_TO_NAME.get(camelot)
        if e.get("key") is not None:
            rec["key_raw"] = str(e["key"])
        for field in ("source", "note", "confidence"):
            if e.get(field):
                rec[field] = str(e[field])
        rec["updated_at"] = now_iso()
        cache[cache_key] = rec
        updated += 1
    save_json(CACHE_PATH, cache)
    print(json.dumps({"updated": updated, "cache_path": str(CACHE_PATH), "total_cached": len(cache)}, indent=2))


def _load_plan_source(source: str) -> dict[str, Any]:
    p = pathlib.Path(source)
    if p.exists():
        data = load_json(p)
        if isinstance(data, list):
            return {"playlist_id": None, "name": p.stem, "snapshot_id": None, "items": data}
        if isinstance(data, dict) and "items" in data:
            return data
        sys.exit(f"Unrecognized JSON format in {p}")
    pid = extract_playlist_id(source)
    return fetch_playlist_snapshot(pid)


def cmd_plan(args: argparse.Namespace) -> None:
    if not math.isfinite(args.key_weight) or args.key_weight < 0:
        sys.exit(f"--key-weight must be finite and >= 0, got {args.key_weight!r}")
    data = _load_plan_source(args.source)
    cache = load_json(CACHE_PATH, {}) or {}
    plan = build_plan(data, cache, use_spotify_hints=args.use_spotify_hints,
                      key_weight=args.key_weight, direction=args.direction, anchor=args.anchor)
    if args.out:
        save_json(pathlib.Path(args.out), plan)

    if args.json:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return

    _print_plan(plan)
    if args.out:
        print(f"\nSaved plan to {args.out}")


def build_plan(
    data: dict[str, Any],
    cache: dict[str, dict[str, Any]],
    *,
    use_spotify_hints: bool = False,
    key_weight: float = 1.0,
    direction: str = "free",
    anchor: str | None = None,
) -> dict[str, Any]:
    items = merge_cache(data["items"], cache, use_spotify_hints=use_spotify_hints)

    for idx, item in enumerate(items):
        if type(item.setdefault("orig_index", idx)) is not int or item["orig_index"] != idx:
            sys.exit("Export orig_index values must match the original zero-based playlist order.")
        item.setdefault("movable", True)

    movable_slots = [idx for idx, item in enumerate(items) if item.get("movable", True)]
    sortable = [item for item in items if item.get("movable", True) and item.get("bpm") is not None]
    unsorted_movable = [item for item in items if item.get("movable", True) and item.get("bpm") is None]
    anchor_pos: int | None = None
    if anchor:
        needle = anchor.lower()
        for pos, t in enumerate(sortable):
            hay = f"{t.get('uri', '')} {t.get('name', '')} {' '.join(t.get('artists') or [])}".lower()
            if needle in hay:
                anchor_pos = pos
                break
        if anchor_pos is None:
            sys.exit(f"--anchor {anchor!r} did not match any movable track with BPM.")

    order, _, _ = optimize_order(
        sortable,
        key_weight=key_weight,
        direction=direction,
        anchor_index=anchor_pos,
    )
    ordered_movable = [sortable[i] for i in order] + unsorted_movable

    # Reinsert movable items into movable slot positions so pinned (local/unavailable) items never move.
    final_items: list[dict[str, Any]] = list(items)
    for slot_pos, item in zip(movable_slots, ordered_movable):
        final_items[slot_pos] = item

    # Score actual neighbours only, including any pinned slots with known BPM.
    tr_by_orig = {}
    for prev, item in zip(final_items, final_items[1:]):
        if prev.get("bpm") is not None and item.get("bpm") is not None:
            _, info = transition_cost(prev, item, key_weight, direction)
            info.update(from_index=prev["orig_index"], to_index=item["orig_index"])
            tr_by_orig[item["orig_index"]] = info
    transitions = list(tr_by_orig.values())
    total_cost = round(sum(t["cost"] for t in transitions), 3)
    target_orig_indices = [int(i["orig_index"]) for i in final_items]
    orig_identities = [_item_identity(i) for i in items]
    low_conf_count = sum(1 for i in final_items if i.get("confidence") == "low")

    return {
        "playlist_id": data.get("playlist_id"),
        "name": data.get("name", ""),
        "snapshot_id": data.get("snapshot_id"),
        "original_identities": orig_identities,
        "original_uids": [i.get("uid") for i in items] if data.get("source_type") == "spicetify" else None,
        "created_at": now_iso(),
        "direction": direction,
        "key_weight": key_weight,
        "total_cost": total_cost,
        "avg_cost": round(total_cost / max(len(transitions), 1), 2) if transitions else 0.0,
        "sortable_count": len(sortable),
        "missing_bpm_count": len(unsorted_movable),
        "pinned_count": len(items) - len(movable_slots),
        "low_confidence_count": low_conf_count,
        "target_orig_indices": target_orig_indices,
        "ordered": [
            {
                "pos": pos + 1,
                "orig_index": int(item["orig_index"]),
                "uri": item.get("uri"),
                "name": item.get("name"),
                "artists": item.get("artists") or [],
                "bpm": item.get("bpm"),
                "camelot": item.get("camelot"),
                "key_name": item.get("key_name"),
                "source": item.get("source"),
                "confidence": item.get("confidence"),
                "note": item.get("note"),
                "movable": bool(item.get("movable", True)),
                "transition_from_prev": tr_by_orig.get(item["orig_index"]),
            }
            for pos, item in enumerate(final_items)
        ],
    }


def _print_plan(plan: dict[str, Any]) -> None:
    low_conf_count = plan["low_confidence_count"]
    extra = f", {plan['pinned_count']} pinned" if plan["pinned_count"] else ""
    lc = f", {low_conf_count} low-confidence" if low_conf_count else ""
    print(f"Playlist: {plan['name'] or plan['playlist_id'] or 'local'}  "
          f"({plan['sortable_count']} ordered, {plan['missing_bpm_count']} missing BPM{extra}{lc})")
    print(f"Mode: {plan['direction']} | key_weight={plan['key_weight']} | "
          f"total_cost={plan['total_cost']} | avg={plan['avg_cost']}/transition")
    print()
    for row in plan["ordered"]:
        artists = ", ".join(row["artists"]) if row["artists"] else ""
        title = f"{artists} - {row['name']}" if artists else str(row["name"])
        bpm_str = f"{row['bpm']:6.1f}" if row["bpm"] is not None else "   ???"
        key_str = f"{row['camelot'] or '??':>3}"
        flags = []
        if not row["movable"]:
            flags.append("PINNED")
        if row.get("confidence") == "low":
            flags.append("LOW CONF")
        flag_str = f" [{' | '.join(flags)}]" if flags else ""
        tr = row["transition_from_prev"]
        tr_str = f"  <- [{tr['cost']:4.1f}] {tr['bpm_note']} | {tr['key_note']}" if tr else ""
        print(f"{row['pos']:3d}. {bpm_str} BPM | {key_str} | {title}{flag_str}{tr_str}")


def cmd_apply(args: argparse.Namespace) -> None:
    plan = load_json(pathlib.Path(args.plan))
    plan_pid = plan.get("playlist_id")
    override_pid = extract_playlist_id(args.playlist) if args.playlist else None
    if plan_pid and override_pid and override_pid != plan_pid:
        sys.exit(f"Plan belongs to playlist {plan_pid}, not {override_pid}. Refusing to apply to a different playlist.")
    pid = override_pid or (extract_playlist_id(plan_pid) if plan_pid else "")
    if not pid:
        sys.exit("Offline plan has no playlist_id. Export directly from Spotify before applying.")
    if not plan.get("snapshot_id") and not args.force:
        sys.exit("Plan has no snapshot_id (offline/screenshot source). Re-export from Spotify, or pass --force after verifying order.")
    target = plan.get("target_orig_indices")
    if not target:
        sys.exit("Plan file missing target_orig_indices.")
    expected_ids = plan.get("original_identities")
    if expected_ids is None:
        sys.exit("Plan is missing original_identities. Re-run `plan` to generate a verified plan.")
    if not args.dry_run and not args.yes:
        if not sys.stdin.isatty():
            sys.exit("Non-interactive apply requires --yes after reviewing the plan.")
        answer = input(f"Apply reorder plan to Spotify playlist {pid} ({len(target)} items)? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted.")
            return
    res = apply_order_to_spotify(
        playlist_id=pid,
        target_orig_indices=target,
        expected_snapshot_id=plan.get("snapshot_id"),
        expected_identities=expected_ids,
        force=args.force,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2))


def cmd_rollback(args: argparse.Namespace) -> None:
    backup = load_json(pathlib.Path(args.backup))
    backup_pid = backup.get("playlist_id")
    override_pid = extract_playlist_id(args.playlist) if args.playlist else None
    if backup_pid and override_pid and override_pid != backup_pid:
        sys.exit(f"Backup belongs to playlist {backup_pid}, not {override_pid}.")
    pid = override_pid or (extract_playlist_id(backup_pid) if backup_pid else "")
    if not pid:
        sys.exit("Backup file missing playlist_id.")
    live = fetch_playlist_snapshot(pid)

    # Match duplicate URIs by (uri, added_at) first, then fall back to URI FIFO queues.
    exact_queues: dict[tuple[str, str | None], list[int]] = {}
    uri_queues: dict[str, list[int]] = {}
    for item in live["items"]:
        u = _item_identity(item)
        exact_queues.setdefault((u, item.get("added_at")), []).append(item["orig_index"])
        uri_queues.setdefault(u, []).append(item["orig_index"])

    used: set[int] = set()
    target: list[int] = []
    for item in backup["items"]:
        u = _item_identity(item)
        picked: int | None = None
        eq = exact_queues.get((u, item.get("added_at"))) or []
        while eq and picked is None:
            cand = eq.pop(0)
            if cand not in used:
                picked = cand
        if picked is None:
            uq = uri_queues.get(u) or []
            while uq and picked is None:
                cand = uq.pop(0)
                if cand not in used:
                    picked = cand
        if picked is None:
            sys.exit(f"Cannot rollback cleanly: backup item {u} is no longer present in live playlist.")
        used.add(picked)
        target.append(picked)

    res = apply_order_to_spotify(
        playlist_id=pid,
        target_orig_indices=target,
        expected_snapshot_id=live["snapshot_id"],
        expected_identities=[_item_identity(i) for i in live["items"]],
        force=False,
        rollback=True,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Organize a Spotify playlist for Spotify Mix (BPM + Camelot key).")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("auth", help="Authenticate with Spotify Web API via PKCE.")
    pa.add_argument("--client-id", help="Spotify Developer App Client ID")
    pa.add_argument("--redirect-uri", help=f"Loopback URI (default {DEFAULT_REDIRECT_URI})")
    pa.add_argument("--no-browser", action="store_true", help="Print URL instead of opening browser")
    pa.set_defaults(func=cmd_auth)

    pp = sub.add_parser("playlists", help="List your Spotify playlists.")
    pp.set_defaults(func=cmd_playlists)

    pe = sub.add_parser("export", help="Export a playlist with cached BPM/key merged.")
    pe.add_argument("playlist", help="Playlist ID, URI, or URL")
    pe.add_argument("--out", help="Write JSON to file instead of stdout")
    pe.set_defaults(func=cmd_export)

    pm = sub.add_parser("set-meta", help="Save verified BPM/key entries into bpm_cache.json.")
    pm.add_argument("--batch", help="JSON file with list of track metadata entries")
    pm.add_argument("--uri", help="Spotify track URI")
    pm.add_argument("--name", help="Track name (fallback if no URI)")
    pm.add_argument("--artists", help="Comma-separated artists (fallback if no URI)")
    pm.add_argument("--bpm", type=float, help="Verified true BPM")
    pm.add_argument("--key", help="Key in Camelot (8A) or standard (Am, CM, F#m) notation")
    pm.add_argument("--source", help="Where BPM/key came from (e.g. tunebat, beatport)")
    pm.add_argument("--note", help="Optional note (e.g. half-time feel)")
    pm.add_argument("--confidence", choices=["high", "medium", "low"], help="Confidence level")
    pm.set_defaults(func=cmd_set_meta)

    pl = sub.add_parser("plan", help="Compute heuristic BPM+key mix order from a playlist or JSON export.")
    pl.add_argument("source", help="Playlist ID/URL or JSON export path")
    pl.add_argument("--key-weight", type=float, default=1.0, help="Relative weight for key penalty (default 1.0)")
    pl.add_argument("--direction", choices=["free", "asc", "desc"], default="free", help="Energy/BPM arc")
    pl.add_argument("--anchor", help="Substring matching track to start the mix with")
    pl.add_argument("--out", help="Save plan JSON to file")
    pl.add_argument("--json", action="store_true", help="Print plan as JSON instead of table")
    pl.add_argument("--use-spotify-hints", action="store_true", help="Fall back to spotify_bpm/spotify_camelot from Mix export when uncached")
    pl.set_defaults(func=cmd_plan)

    pap = sub.add_parser("apply", help="Apply a saved plan to Spotify via in-place reorder moves.")
    pap.add_argument("plan", help="Plan JSON path produced by `plan --out`")
    pap.add_argument("--playlist", help="Override playlist ID/URL (must match plan playlist_id)")
    pap.add_argument("--dry-run", action="store_true", help="Preview PUT moves without modifying Spotify")
    pap.add_argument("--force", action="store_true", help="Allow snapshot_id drift when track sequence still matches")
    pap.add_argument("--yes", "-y", action="store_true", help="Skip interactive confirmation prompt")
    pap.set_defaults(func=cmd_apply)

    pr = sub.add_parser("rollback", help="Restore a playlist order from an automatic backup JSON.")
    pr.add_argument("backup", help="Backup JSON path inside backups/")
    pr.add_argument("--playlist", help="Override playlist ID/URL (must match backup playlist_id)")
    pr.add_argument("--dry-run", action="store_true", help="Preview rollback moves")
    pr.set_defaults(func=cmd_rollback)
    return p


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()

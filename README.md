# Spotify Mix Organizer

Zero-dependency **Python 3.12+** CLI that reorders a single Spotify playlist for **Spotify Mix** using **BPM-primary, Camelot-key-secondary** transitions (heuristic multi-start nearest-neighbor + 2-opt + Or-opt), with a persistent local BPM/key cache so tracks where Spotify's analyzer confuses half-time/double-time get fixed once and reused.

Uses either:
1. **Spicetify extension + localhost bridge** (`spicetify/mix-organizer.js` + `bridge.py`) — **Auto Organise Mix** reads Spotify Mix's BPM and Camelot key, shows progress and an order preview in Spotify Desktop, and applies approved moves through `PlaylistAPI.move`. No Spotify Developer App needed.
2. **Official Spotify Web API** (`spotify_mix.py`) — PKCE OAuth2 + `PUT /v1/playlists/{id}/items` fallback if a Spotify desktop update breaks Spicetify.

## Spicetify Workflow (recommended)

The in-app workflow uses Windows, Python 3.12 or newer, Spotify Desktop with Mix, and Spicetify. Clone this repository or download it from GitHub, then open PowerShell in the project folder.

```powershell
py bridge.py install --apply   # installs mix-organizer.js with a shared local token
py bridge.py serve             # starts http://127.0.0.1:8765 (keep running while using the button)
```
Restart any older bridge after updating. Open a playlist you own and click **Auto Organise Mix** beside **Mix** in the playlist toolbar. If Mix is unavailable, look in the playlist action row. You can leave Mix off.

Agent modes check the local cache, then look up uncached tracks with [ReccoBeats](https://reccobeats.com/) by Spotify track ID. ReccoBeats uses curl, which ships with current Windows installations, and requires no API key. When BPM and key agree, the organiser keeps Spotify's tempo grid. Missing data and disagreements go to the chosen agent. If you set `GETSONGBPM_API_KEY`, the bridge also tries an album-matched GetSongBPM lookup when ReccoBeats is missing metadata. [GetSongBPM API registration](https://getsongbpm.com/api)

Tempo and musical key lookups use [GetSongBPM](https://getsongbpm.com/).

Choose **Codex**, **Claude**, **Gemini**, or **Quick local plan** in Spotify. Agent modes look up missing or low-confidence metadata and check unusually slow or fast Spotify tempos for half-time or double-time errors. The bridge sends only the titles, artists, and tempo/key hints needed for each lookup. The AI CLI runs in the background. Gemini uses `gemini` when installed and `agy` otherwise. Sign in to your chosen CLI once before using it. **Quick local plan** uses Mix hints and the local cache.

Review the order before confirming. The extension checks the exported row IDs before moving anything. On failure, it attempts to restore the original order only if the live order matches an expected intermediate state. Check `backups/` for the original export and any recovery record. Keep the installed extension private because it contains the bridge pairing. To update an already paired installation without reopening the credential file, use `py bridge.py install --apply --keep-installed-token`.

## Web API Setup (optional fallback)
1. Create a free app at https://developer.spotify.com/dashboard (requires Spotify Premium under Spotify's Personal tier / Dev Mode).
2. Under **Redirect URIs**, add exactly:
   `http://127.0.0.1:8888/callback` (Spotify no longer allows `localhost`; `::1` is also supported).
3. Authenticate:
   ```powershell
   py spotify_mix.py auth --client-id YOUR_CLIENT_ID
   ```

## Usage
```powershell
py spotify_mix.py playlists
py spotify_mix.py export <playlist-url-or-id> --out exports/playlist.json
py spotify_mix.py set-meta --uri spotify:track:... --bpm 174 --key 8A --source tunebat --confidence high --note "true DnB tempo"
py spotify_mix.py set-meta --batch researched.json
py spotify_mix.py plan exports/playlist.json --out plans/mix_plan.json
py spotify_mix.py apply plans/mix_plan.json --dry-run
py spotify_mix.py apply plans/mix_plan.json
py spotify_mix.py rollback backups/<file>.json
```

`researched.json` batch example:
```json
[
  {"uri": "spotify:track:...", "bpm": 174, "key": "8A", "source": "tunebat", "confidence": "high", "note": "DnB; half-time often misreported as 87"},
  {"name": "Song Title", "artists": ["Artist"], "bpm": 126, "key": "CM", "source": "beatport", "confidence": "medium"}
]
```

## Notes & Recovery
- `plan` accepts `--direction asc|desc|free`, `--key-weight 1.0`, `--anchor "<song>"`, and `--json`, and works offline with a plain JSON track list (`items: [{name, artists, bpm, key}]`).
- Local/unavailable items are **pinned** in place so Spotify's slot indices stay valid.
- Verified `bpm_cache.json` entries always override stale BPM/key values inside old exports.
- Before modifying Spotify, `apply` verifies `playlist_id`, `snapshot_id`, and exact live track order, prints the backup path, verifies the final order after applying, and writes a `*.recovery.json` log if a PUT fails mid-way. To recover, run `py spotify_mix.py rollback backups/<file>.json`.
- **Spotify Developer Terms:** Spotify's terms restrict sending Spotify-API-fetched content into AI tools. Keep Spotify-API data local, or feed independently sourced track lists when using an AI agent to research BPM/key metadata.

## Tests
```powershell
py -m unittest -v test_spotify_mix.py
```

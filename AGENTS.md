# Spotify Mix Organizer — Agent Instructions

You are operating [spotify_mix.py](spotify_mix.py) to reorder a user's Spotify playlist for **Spotify Mix** (smooth DJ-style BPM + Camelot key transitions).

## Workflow
1. **Export**: run `py spotify_mix.py playlists` (if playlist ID unknown), then `py spotify_mix.py export <playlist> --out exports/playlist.json`.
   - If Spotify auth is missing, guide the user to run `py spotify_mix.py auth --client-id <CLIENT_ID>` (redirect URI `http://127.0.0.1:8888/callback` — never `localhost`).
   - If the user provides screenshots or a track list instead of API access, build `exports/playlist.json` directly with `{"name": "...", "items": [{"orig_index": 0, "name": "...", "artists": ["..."]}]}`.
2. **Research real BPM & key** for tracks missing metadata (or flagged as suspect):
   - Spotify's BPM analyzer frequently gets **half-time / double-time** wrong (e.g. DnB 174 reported as 87, dubstep 140 as 70, phonk/trap 130–150 halved, breakcore/jungle miscounted).
   - Use musical knowledge **plus web search** (Tunebat, Beatport, SongBPM, Musicstax, Discogs, etc.) to verify the *true perceived/DJ BPM* and musical key.
   - Save verified entries into `bpm_cache.json` via `py spotify_mix.py set-meta --batch <file.json>` (include `source`, `confidence`, and `note`). Cache entries always override stale values in old exports.
3. **Plan**: run `py spotify_mix.py plan exports/playlist.json --out plans/mix_plan.json` (optional: `--direction asc|desc|free`, `--key-weight 1.0`, `--anchor "<track>"`).
   - Review every transition cost > 10 and every `[LOW CONF]` track. Explain awkward jumps, half/double-time bridges, or key clashes to the user.
   - BPM is primary; key is secondary but still important. Tune `--key-weight` only if the user asks.
4. **Confirm & Apply**: show the ordered list and transition summary to the user. Only after they confirm, run:
   - `py spotify_mix.py apply plans/mix_plan.json --dry-run`
   - `py spotify_mix.py apply plans/mix_plan.json --yes`
   - Never wipe/replace the playlist; `apply` uses in-place `PUT /v1/playlists/{id}/items` moves, saves a backup in `backups/`, verifies the final order, and writes a `*.recovery.json` log on partial failure.
5. **Rollback** (if asked or on partial failure): `py spotify_mix.py rollback backups/<file>.json`.

## Rules
- Never log, commit, or print `.spotify_token.json` or `.spotify_config.json`.
- If unsure of a track's BPM (e.g. obscure remix, tempo change mid-song), mark `confidence: "low"` and flag it explicitly in the summary.
- **Spotify Developer Terms:** be aware that Spotify's Developer Terms restrict sending Spotify Content (including API-fetched playlist metadata) into AI tools. Keep API-derived data local whenever possible and prefer independently sourced track inputs for web research.

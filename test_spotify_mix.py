"""Unit and mocked workflow tests for spotify_mix.py (zero external deps)."""

from __future__ import annotations

import http.client
import io
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bridge
import getsongbpm
import reccobeats
import spotify_mix as sm


class TestSpotifyMixMath(unittest.TestCase):
    def test_normalize_camelot(self) -> None:
        self.assertEqual(sm.normalize_camelot("8a"), "8A")
        self.assertEqual(sm.normalize_camelot("12B"), "12B")
        self.assertEqual(sm.normalize_camelot("Am"), "8A")
        self.assertEqual(sm.normalize_camelot("A minor"), "8A")
        self.assertEqual(sm.normalize_camelot("C"), "8B")
        self.assertEqual(sm.normalize_camelot("CM"), "8B")  # uppercase M = major
        self.assertEqual(sm.normalize_camelot("Cm"), "5A")  # lowercase m = minor
        self.assertEqual(sm.normalize_camelot("C major"), "8B")
        self.assertEqual(sm.normalize_camelot("F#m"), "11A")
        self.assertEqual(sm.normalize_camelot("Gbm"), "11A")
        self.assertEqual(sm.normalize_camelot("Db"), "3B")
        self.assertEqual(sm.normalize_camelot("Ebm"), "2A")
        self.assertEqual(sm.normalize_camelot("D# minor"), "2A")
        self.assertEqual(sm.normalize_camelot(0, 1), "8B")
        self.assertEqual(sm.normalize_camelot(9, 0), "8A")
        with self.assertRaises(ValueError):
            sm.normalize_camelot("13A")
        with self.assertRaises(ValueError):
            sm.normalize_camelot("H minor")

    def test_camelot_relation(self) -> None:
        self.assertEqual(sm.camelot_relation("8A", "8A")[0], 0.0)
        self.assertEqual(sm.camelot_relation("8A", "9A")[0], 1.5)
        self.assertEqual(sm.camelot_relation("12A", "1A")[0], 1.5)
        self.assertEqual(sm.camelot_relation("8A", "8B")[0], 1.5)
        self.assertEqual(sm.camelot_relation("8A", "10A")[0], 4.5)
        self.assertEqual(sm.camelot_relation("8A", "2A")[0], 12.0)
        self.assertEqual(sm.camelot_relation("8A", "2B")[1], "strong key clash (dist 6)")

    def test_bpm_half_double(self) -> None:
        cost_direct, _, eff = sm.bpm_relation(124, 126)
        self.assertEqual(eff, 126)
        self.assertLess(cost_direct, 5.0)

        cost_hd, label, eff_hd = sm.bpm_relation(87, 174)
        self.assertEqual(eff_hd, 174 / 2)
        self.assertIn("÷2", label)
        self.assertAlmostEqual(cost_hd, 6.0, places=3)

        cost_jump, _, _ = sm.bpm_relation(87, 115)
        self.assertGreater(cost_jump, cost_hd * 5)

        for bad in (0, -100, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                sm.parse_positive_bpm(bad)

    def test_optimize_order_bpm_primary_and_delta_match(self) -> None:
        tracks = [
            {"name": "T1", "bpm": 124, "camelot": "8A"},
            {"name": "T2", "bpm": 124, "camelot": "2A"},
            {"name": "T3", "bpm": 124, "camelot": "9A"},
            {"name": "T4", "bpm": 128, "camelot": "2A"},
            {"name": "T5", "bpm": 140, "camelot": "5A"},
            {"name": "T6", "bpm": 126, "camelot": "8A"},
        ]
        order, transitions, total = sm.optimize_order(tracks, key_weight=1.0, direction="asc", anchor_index=0)
        self.assertEqual(order[0], 0)
        self.assertEqual(order[-1], 4)
        self.assertEqual(len(transitions), 5)
        self.assertAlmostEqual(total, sum(t["cost"] for t in transitions), places=3)
        with self.assertRaises(ValueError):
            sm.optimize_order(tracks, key_weight=-1.0)
        with self.assertRaises(ValueError):
            sm.optimize_order(tracks, key_weight=float("nan"))

    def test_reorder_moves_with_duplicates(self) -> None:
        cases = [
            ([0, 1, 2, 3], [0, 1, 2, 3]),
            ([0, 1, 2, 3], [3, 2, 1, 0]),
            ([0, 1, 2, 3, 4, 5], [2, 3, 4, 0, 1, 5]),
            ([0, 1, 2, 3, 4], [4, 0, 1, 2, 3]),
        ]
        for cur, target in cases:
            moves = sm.compute_reorder_moves(cur, target)
            sim = list(cur)
            for m in moves:
                s, l, i = m["range_start"], m["range_length"], m["insert_before"]
                block = sim[s : s + l]
                del sim[s : s + l]
                adj = i - l if s < i else i
                sim[adj:adj] = block
            self.assertEqual(sim, target)

    def test_extract_playlist_id(self) -> None:
        self.assertEqual(sm.extract_playlist_id("37i9dQZF1DXcBWIGoYBM5M"), "37i9dQZF1DXcBWIGoYBM5M")
        self.assertEqual(
            sm.extract_playlist_id("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc"),
            "37i9dQZF1DXcBWIGoYBM5M",
        )
        self.assertEqual(
            sm.extract_playlist_id("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"),
            "37i9dQZF1DXcBWIGoYBM5M",
        )

    def test_track_cache_key_rejects_empty_title(self) -> None:
        self.assertEqual(sm.track_cache_key({"name": "", "artists": ["A"]}), "")
        self.assertEqual(sm.track_cache_key({"name": "<unavailable>", "artists": []}), "")
        self.assertEqual(sm.track_cache_key({"uri": "spotify:track:abc"}), "spotify:track:abc")
        self.assertTrue(sm.track_cache_key({"name": "Song", "artists": ["Artist"]}).startswith("name::"))


class TestSpotifyMixWorkflows(unittest.TestCase):
    def test_cache_overrides_stale_export_bpm(self) -> None:
        items = [{"orig_index": 0, "uri": "spotify:track:dnb", "name": "DnB Track", "artists": ["DJ"], "bpm": 87, "camelot": "8A"}]
        cache = {"spotify:track:dnb": {"bpm": 174, "camelot": "8A", "confidence": "high", "note": "fixed half-time"}}
        merged = sm.merge_cache(items, cache)
        self.assertEqual(merged[0]["bpm"], 174.0)
        self.assertEqual(merged[0]["note"], "fixed half-time")

    def test_pagination_120_items_and_mixed_types(self) -> None:
        def make_entry(i: int) -> dict:
            if i == 2:
                return {"item": None}
            if i == 5:
                return {"item": {"uri": "spotify:local:a:b:c:10", "name": "Local", "artists": [], "is_local": True}}
            if i == 7:
                return {"item": {"uri": f"spotify:episode:ep{i}", "name": f"Ep {i}", "type": "episode", "show": {"name": "Pod"}}}
            return {"item": {"uri": f"spotify:track:t{i}", "name": f"Track {i}", "artists": [{"name": "Art"}]}}

        p1 = {"items": [make_entry(i) for i in range(50)], "total": 120, "next": "https://api.spotify.com/v1/playlists/pl1/items?offset=50"}
        p2 = {"items": [make_entry(i) for i in range(50, 100)], "total": 120, "next": "https://api.spotify.com/v1/playlists/pl1/items?offset=100"}
        p3 = {"items": [make_entry(i) for i in range(100, 120)], "total": 120, "next": None}

        responses = [
            {"id": "pl1", "name": "Big", "snapshot_id": "s1", "owner": {"display_name": "Me"}},
            p1, p2, p3,
            {"snapshot_id": "s1"},
        ]
        with mock.patch.object(sm, "spotify_request", side_effect=responses):
            snap = sm.fetch_playlist_snapshot("pl1")
        self.assertEqual(len(snap["items"]), 120)
        self.assertFalse(snap["items"][2]["movable"])
        self.assertEqual(snap["items"][2]["type"], "unavailable")
        self.assertFalse(snap["items"][5]["movable"])
        self.assertTrue(snap["items"][7]["movable"])
        self.assertEqual(snap["items"][7]["type"], "episode")

    def test_late_page_404_does_not_restart_and_duplicate(self) -> None:
        responses = [
            {"id": "pl1", "name": "Dup", "snapshot_id": "s1", "owner": {}},
            {"items": [{"item": {"uri": "spotify:track:1", "name": "A"}}], "total": 2, "next": "https://api.spotify.com/v1/playlists/pl1/items?offset=1"},
            RuntimeError("Spotify API GET ... failed (404): not found"),
        ]
        with mock.patch.object(sm, "spotify_request", side_effect=responses):
            with self.assertRaises(RuntimeError):
                sm.fetch_playlist_snapshot("pl1")

    def test_pinned_items_stay_in_place_during_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = pathlib.Path(tmp) / "p.json"
            out = pathlib.Path(tmp) / "plan.json"
            src.write_text(json.dumps({
                "playlist_id": "pl1",
                "snapshot_id": "s1",
                "name": "Pinned Test",
                "items": [
                    {"orig_index": 0, "uri": "spotify:track:a", "name": "Fast", "artists": ["X"], "bpm": 140, "camelot": "8A", "movable": True},
                    {"orig_index": 1, "uri": None, "name": "<unavailable>", "artists": [], "movable": False},
                    {"orig_index": 2, "uri": "spotify:track:b", "name": "Slow", "artists": ["Y"], "bpm": 120, "camelot": "8A", "movable": True},
                    {"orig_index": 3, "uri": "spotify:track:c", "name": "Mid", "artists": ["Z"], "bpm": 122, "camelot": "9A", "movable": True},
                ],
            }), encoding="utf-8")
            with mock.patch.object(sm, "CACHE_PATH", pathlib.Path(tmp) / "cache.json"):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    sm.main(["plan", str(src), "--direction", "asc", "--out", str(out), "--json"])
            plan = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(plan["target_orig_indices"][1], 1)  # unavailable slot stays at index 1
            self.assertEqual(plan["pinned_count"], 1)
            self.assertIsNone(plan["ordered"][2]["transition_from_prev"])

    def test_hints_opt_in_and_verified_cache_priority(self) -> None:
        items = [{"uri": "spotify:track:t", "spotify_bpm": 87, "spotify_camelot": "8a"}]
        self.assertNotIn("bpm", sm.merge_cache(items, {})[0])
        hints = sm.merge_cache(items, {}, True)[0]
        self.assertEqual((hints["bpm"], hints["camelot"]), (87, "8A"))
        items[0]["spotify_camelot"] = "bad hint"
        cache = {"spotify:track:t": {"bpm": 174, "camelot": "9A"}}
        merged = sm.merge_cache(items, cache, True)[0]
        self.assertEqual((merged["bpm"], merged["camelot"]), (174, "9A"))
        items[0]["spotify_bpm"] = -1
        self.assertNotIn("bpm", sm.merge_cache(items, {}, True)[0])

    def test_no_cross_host_token_and_no_implicit_apply(self) -> None:
        with mock.patch.object(sm, "get_access_token") as token, self.assertRaises(ValueError):
            sm.spotify_request("GET", "https://example.invalid/v1/items")
        token.assert_not_called()
        plan = {"playlist_id": "abc", "snapshot_id": "1", "target_orig_indices": [0], "original_identities": ["a"]}
        with mock.patch.object(sm, "load_json", return_value=plan), mock.patch("sys.stdin.isatty", return_value=False), \
             mock.patch.object(sm, "apply_order_to_spotify") as apply, self.assertRaises(SystemExit):
            sm.main(["apply", "plan.json"])
        apply.assert_not_called()

    def test_failed_final_verification_records_recovery(self) -> None:
        live = {"playlist_id": "p", "items": [{"uri": "a"}, {"uri": "b"}],
                "snapshot_id": "s", "endpoint_mode": "items"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sm, "BACKUPS_DIR", pathlib.Path(tmp)), \
             mock.patch.object(sm, "spotify_request", return_value={"snapshot_id": "s2"}), \
             mock.patch.object(sm, "fetch_playlist_snapshot", return_value=live):
            with self.assertRaises(RuntimeError):
                sm.apply_order_to_spotify("p", [1, 0], "s")
            recovery = sm.load_json(next(pathlib.Path(tmp).glob("*.recovery.json")))
            self.assertEqual(recovery["completed_move_count"], 1)
            self.assertIsNone(recovery["failed_move_index"])

    def test_apply_rejects_wrong_playlist_and_logs_partial_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backups = pathlib.Path(tmp) / "backups"
            live_before = {
                "playlist_id": "pl1", "name": "Test", "snapshot_id": "s1", "endpoint_mode": "items",
                "items": [
                    {"orig_index": 0, "uri": "spotify:track:a", "name": "A"},
                    {"orig_index": 1, "uri": "spotify:track:b", "name": "B"},
                    {"orig_index": 2, "uri": "spotify:track:c", "name": "C"},
                ],
            }
            with mock.patch.object(sm, "BACKUPS_DIR", backups):
                # Wrong track sequence refused even with force=True.
                with mock.patch.object(sm, "fetch_playlist_snapshot", return_value=live_before):
                    with self.assertRaises(SystemExit):
                        sm.apply_order_to_spotify(
                            "pl1", [2, 1, 0], expected_snapshot_id="s1",
                            expected_identities=["spotify:track:x", "spotify:track:y", "spotify:track:z"],
                            force=True,
                        )
                # Partial PUT failure writes recovery file.
                with mock.patch.object(sm, "fetch_playlist_snapshot", return_value=live_before):
                    with mock.patch.object(sm, "spotify_request", side_effect=[{"snapshot_id": "s2"}, RuntimeError("boom")]):
                        with self.assertRaises(RuntimeError) as ctx:
                            sm.apply_order_to_spotify(
                                "pl1", [2, 1, 0], expected_snapshot_id="s1",
                                expected_identities=["spotify:track:a", "spotify:track:b", "spotify:track:c"],
                            )
                self.assertIn("1 move(s) already applied", str(ctx.exception))
                recovery_files = list(backups.glob("*.recovery.json"))
                self.assertEqual(len(recovery_files), 1)
                rec = json.loads(recovery_files[0].read_text(encoding="utf-8"))
                self.assertEqual(rec["completed_move_count"], 1)

    def test_rollback_matches_duplicates_by_added_at_and_no_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_path = pathlib.Path(tmp) / "backup.json"
            backup_path.write_text(json.dumps({
                "playlist_id": "pl1",
                "items": [
                    {"orig_index": 0, "uri": "spotify:track:dup", "added_at": "2026-01-01T00:00:00Z"},
                    {"orig_index": 1, "uri": "spotify:track:mid", "added_at": "2026-01-02T00:00:00Z"},
                    {"orig_index": 2, "uri": "spotify:track:dup", "added_at": "2026-01-03T00:00:00Z"},
                ],
            }), encoding="utf-8")
            live = {
                "playlist_id": "pl1", "snapshot_id": "s5", "endpoint_mode": "items",
                "items": [
                    {"orig_index": 0, "uri": "spotify:track:dup", "added_at": "2026-01-03T00:00:00Z"},
                    {"orig_index": 1, "uri": "spotify:track:mid", "added_at": "2026-01-02T00:00:00Z"},
                    {"orig_index": 2, "uri": "spotify:track:dup", "added_at": "2026-01-01T00:00:00Z"},
                ],
            }
            captured = {}

            def fake_apply(**kwargs):
                captured.update(kwargs)
                return {"dry_run": True}

            with mock.patch.object(sm, "fetch_playlist_snapshot", return_value=live), \
                 mock.patch.object(sm, "apply_order_to_spotify", side_effect=fake_apply):
                with redirect_stdout(io.StringIO()):
                    sm.main(["rollback", str(backup_path), "--dry-run"])
            self.assertEqual(captured["target_orig_indices"], [2, 1, 0])
            self.assertFalse(captured["force"])
            self.assertEqual(captured["expected_snapshot_id"], "s5")

    def test_set_meta_rejects_bad_batch_and_nan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = pathlib.Path(tmp) / "cache.json"
            bad = pathlib.Path(tmp) / "bad.json"
            bad.write_text('[{"uri": "spotify:track:1", "bpm": "NaN"}]', encoding="utf-8")
            with mock.patch.object(sm, "CACHE_PATH", cache_path):
                with self.assertRaises(ValueError):
                    sm.main(["set-meta", "--batch", str(bad)])
            bad.write_text('{"entries": "not-a-list"}', encoding="utf-8")
            with mock.patch.object(sm, "CACHE_PATH", cache_path):
                with self.assertRaises(SystemExit):
                    sm.main(["set-meta", "--batch", str(bad)])

    def test_retry_after_full_delay_and_quota_exceeded(self) -> None:
        import urllib.error

        def make_429(ra: str, body: str) -> urllib.error.HTTPError:
            return urllib.error.HTTPError(
                url="https://api.spotify.com/v1/me/playlists",
                code=429,
                msg="Too Many Requests",
                hdrs={"Retry-After": ra},
                fp=io.BytesIO(body.encode("utf-8")),
            )

        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value.read.return_value = b'{"ok": true}'
        with mock.patch("urllib.request.urlopen", side_effect=[make_429("120", "rate limited"), ok_resp]), \
             mock.patch("time.sleep") as sleeper:
            res = sm._http_json("GET", "https://api.spotify.com/v1/me/playlists")
        self.assertEqual(res, {"ok": True})
        sleeper.assert_called_once_with(120)

        err = make_429("10", '{"error":"QUOTA_EXCEEDED"}')
        with mock.patch("urllib.request.urlopen", side_effect=[err]), \
             mock.patch("time.sleep") as sleeper:
            with self.assertRaises(RuntimeError):
                sm._http_json("GET", "https://api.spotify.com/v1/me/playlists")
        err.close()
        sleeper.assert_not_called()

    def test_token_refresh_rotation_and_revoked_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_path = pathlib.Path(tmp) / "tok.json"
            tok_path.write_text(json.dumps({
                "access_token": "old", "refresh_token": "r1", "client_id": "cid", "expires_at": 0,
            }), encoding="utf-8")
            with mock.patch.object(sm, "TOKEN_PATH", tok_path), \
                 mock.patch.object(sm, "_exchange_token", return_value={"access_token": "new", "expires_at": 9999999999}):
                self.assertEqual(sm.get_access_token(), "new")
            saved = json.loads(tok_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["refresh_token"], "r1")

            tok_path.write_text(json.dumps({
                "access_token": "old", "refresh_token": "r1", "client_id": "cid", "expires_at": 0,
            }), encoding="utf-8")
            with mock.patch.object(sm, "TOKEN_PATH", tok_path), \
                 mock.patch.object(sm, "_exchange_token", side_effect=RuntimeError("invalid_grant")):
                with self.assertRaises(RuntimeError) as ctx:
                    sm.get_access_token()
            self.assertIn("re-run", str(ctx.exception))


class TestBridge(unittest.TestCase):
    def test_reccobeats_only_disagreements_reach_the_agent(self):
        agreed_id, disputed_id = "a" * 22, "b" * 22
        items = [
            {"orig_index": index, "uid": str(index), "uri": "spotify:track:" + track_id,
             "name": track_id, "artists": ["Fixture"], "spotify_bpm": 73, "spotify_camelot": "5B"}
            for index, track_id in enumerate((agreed_id, disputed_id))
        ]
        source = {"playlist_id": "fixture", "source_type": "spicetify", "items": items}
        job = {"job_id": "abc123def456", "status": "working"}
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            with mock.patch.object(bridge, "JOBS_DIR", root / "jobs"), \
                 mock.patch.object(sm, "CACHE_PATH", root / "cache.json"), \
                 mock.patch.object(reccobeats, "lookup_batch", return_value={
                     agreed_id: (146, "5B"), disputed_id: (120, "6A"),
                 }) as catalogue, mock.patch.object(bridge.research, "lookup_batch", return_value={}) as agent:
                bridge._save_job(job)
                bridge.prepare_preview(job, source, "codex", "free")
                state = bridge._load_job(job["job_id"])
                self.assertEqual(state["status"], "preview")
                self.assertEqual(state["catalogue"], {"requested": 2, "matched": 2, "agreed": 1})
                catalogue.assert_called_once_with([agreed_id, disputed_id])
                self.assertEqual([item["name"] for item in agent.call_args.args[1]], [disputed_id])
                self.assertEqual(agent.call_args.args[1][0]["reccobeats_bpm"], 120)
                plan = sm.load_json(pathlib.Path(state["plan_path"]))
                self.assertEqual(plan["low_confidence_count"], 1)
                self.assertEqual(next(row for row in plan["ordered"] if row["name"] == agreed_id)["bpm"], 73)

    def test_getsongbpm_filters_editions_and_compares_tempo_grid(self):
        track = {"name": "Example", "artists": ["Artist"], "album": "Original", "bpm": 73, "camelot": "5B"}
        correct = {"title": "Example", "artist": {"name": "Artist"}, "album": {"title": "Original"},
                   "tempo": 146, "open_key": "10d"}
        other = {**correct, "album": {"title": "Anniversary"}, "tempo": 120}
        self.assertEqual(getsongbpm.match_recording([other, correct], track), (146, "5B"))
        self.assertIsNone(getsongbpm.match_recording([other], track))
        self.assertIsNone(getsongbpm.match_recording([correct, {**correct, "tempo": 130}], track))
        self.assertTrue(sm.metadata_agrees(track, (146, "5B")))
        self.assertFalse(sm.metadata_agrees(track, (146, "5A")))

    @unittest.skipUnless(os.name == "nt", "Windows console launch")
    def test_session_opens_console_without_inherited_dumb_term(self):
        with mock.patch.dict(os.environ, {"TERM": "dumb"}), \
             mock.patch.object(bridge.subprocess, "Popen") as popen:
            bridge._spawn_session_terminal("123456789abc")

            self.assertEqual(popen.call_args.kwargs["creationflags"], bridge.subprocess.CREATE_NEW_CONSOLE)
            self.assertIsNone(popen.call_args.kwargs.get("env", os.environ).get("TERM"))
            self.assertEqual(os.environ["TERM"], "dumb")

    def test_install_apply_with_temporary_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ext = root / "spicetify" / "Extensions"
            ext.mkdir(parents=True)
            exe = ext.parent / "spicetify.exe"
            exe.touch()
            with mock.patch.dict("os.environ", APPDATA=tmp, LOCALAPPDATA=tmp), \
                 mock.patch.object(bridge, "TOKEN_FILE", root / "dummy"), \
                 mock.patch.object(bridge.subprocess, "run") as run, redirect_stdout(io.StringIO()):
                bridge.main(["install", "--apply"])
                self.assertEqual(run.call_args_list, [
                    mock.call([str(exe), "config", "extensions", bridge.EXT_NAME], check=True),
                    mock.call([str(exe), "apply"], check=True),
                ])
                dst = ext / bridge.EXT_NAME
                original = dst.read_bytes()
                self.assertNotIn(b"__MIX_BRIDGE_TOKEN__", original)
                with mock.patch.object(bridge, "get_or_create_token", side_effect=AssertionError):
                    bridge.main(["install", "--apply", "--keep-installed-token"])
                self.assertEqual(dst.read_bytes(), original)

    def test_agent_commands(self) -> None:
        prompt = "single line with spaces"
        for choice, name in (("1", "codex"), ("2", "claude"), ("3", "gemini")):
            with mock.patch("shutil.which", side_effect=lambda cmd: cmd + ".exe"):
                expected = [name + ".exe", *(["--prompt-interactive"] if choice == "3" else []), prompt]
                self.assertEqual(bridge._agent_command(choice, prompt), expected)
        with mock.patch("shutil.which", side_effect=[None, "agy.exe"]):
            self.assertEqual(bridge._agent_command("3", prompt), ["agy.exe", "--prompt-interactive", prompt])
        with mock.patch("shutil.which", return_value=None), mock.patch("pathlib.Path.is_file", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "gemini or agy"):
                bridge._agent_command("3", prompt)

    def test_local_bridge_approval_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            with mock.patch.multiple(bridge, JOBS_DIR=root/"jobs", EXPORTS_DIR=root/"exports", BACKUPS_DIR=root/"backups"), \
                 mock.patch.object(sm, "CACHE_PATH", root/"cache.json"), redirect_stdout(io.StringIO()), \
                 bridge.http.server.ThreadingHTTPServer(("127.0.0.1", 0), bridge.make_handler("test", False)) as server:
                thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                try:
                    self.exercise_bridge(server, root)
                finally:
                    server.shutdown()
                    thread.join()

    def exercise_bridge(self, server, root):
        origin = "https://xpui.app.spotify.com"

        def request(method, path, status, body=None, site=origin, token="test"):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                conn.request(method, path, json.dumps(body) if body is not None else None,
                             {"Origin": site, "X-Mix-Token": token, "Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, status)
                self.assertEqual(response.getheader("Access-Control-Allow-Origin"), origin if site == origin else None)
                return json.loads(response.read() or b"{}")
            finally:
                conn.close()

        request("OPTIONS", "/export", 204, token="")
        request("OPTIONS", "/export", 403, site="null")
        request("POST", "/export", 403, {}, site="https://example.invalid")
        request("GET", "/status", 401, token="wrong")
        request("GET", "/job/../x", 400)
        request("POST", "/export", 400, [])
        items = [{"orig_index": i, "uid": uid, "uri": "spotify:track:" + uid, "spotify_bpm": bpm}
                 for i, (uid, bpm) in enumerate([("a", 132), ("b", 130)])]
        payload = {"playlist_id": "pid", "items": items, "debug_shape": "discard"}
        response = request("POST", "/export", 200, payload)
        job_id = response["job_id"]
        path = "/job/" + job_id
        job = bridge._load_job(job_id)
        self.assertNotIn("debug_shape", sm.load_json(pathlib.Path(job["export_path"])))
        request("POST", path + "/done", 409, {"verified": True})
        out = root/"plan.json"
        sm.main(["plan", job["export_path"], "--use-spotify-hints", "--direction", "asc", "--out", str(out)])
        plan = sm.load_json(out)
        self.assertEqual(plan["sortable_count"], 2)
        for bad in ({"playlist_id": "wrong"}, {"original_uids": ["b", "a"]}, {"target_orig_indices": [0, 0]}):
            sm.save_json(out, {**plan, **bad})
            with self.assertRaises((RuntimeError, ValueError)):
                bridge.queue_plan_for_job(job_id, out)
        sm.save_json(out, plan)
        bridge.queue_plan_for_job(job_id, out)
        self.assertEqual(request("GET", path, 200)["target_uids"], ["b", "a"])
        request("POST", path + "/done", 200, {"verified": False, "move_count": 1, "rollback": "restored"})
        self.assertTrue(pathlib.Path(job["backup_path"]).with_suffix(".recovery.json").exists())
        self.assertEqual(request("GET", path, 200)["status"], "failed")

        for action in ("cancel", "approve"):
            export = request("POST", "/export", 200, {**payload, "organiser": "local", "direction": "asc"})
            preview_path = "/job/" + export["job_id"]
            deadline = time.monotonic() + 3
            while True:
                state = request("GET", preview_path, 200)
                if state["status"] != "working" or time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            self.assertEqual(state["status"], "preview")
            self.assertIsNone(state["target_uids"])
            self.assertEqual([row["uri"] for row in state["preview"]["ordered"]], ["spotify:track:b", "spotify:track:a"])
            request("POST", preview_path + "/done", 409, {"verified": True})
            updated = request("POST", preview_path + "/" + action, 200, {})
            if action == "cancel":
                self.assertEqual(updated["status"], "cancelled")
                request("POST", preview_path + "/approve", 409, {})
            else:
                self.assertEqual(updated["target_uids"], ["b", "a"])
                request("POST", preview_path + "/done", 200, {"verified": True, "move_count": 1})
                self.assertEqual(request("GET", preview_path, 200)["status"], "done")

        with mock.patch.object(bridge.research, "lookup_batch", side_effect=RuntimeError("Provider timed out.")):
            export = request("POST", "/export", 200, {**payload, "organiser": "codex"})
            preview_path = "/job/" + export["job_id"]
            deadline = time.monotonic() + 3
            while True:
                state = request("GET", preview_path, 200)
                if state["status"] != "working" or time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            self.assertEqual(state["status"], "preview")
            self.assertIn("Provider timed out.", state["preview"]["warning"])
            self.assertEqual(state["preview"]["low_confidence_count"], 2)
            self.assertIsNone(state["target_uids"])

    def test_poll_observes_separate_session_changes(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(bridge, "JOBS_DIR", pathlib.Path(tmp)):
            job = {"job_id": "abc123def456", "status": "pending"}
            bridge._save_job(job)
            sm.save_json(bridge._job_path(job["job_id"]), {**job, "status": "cancelled"})
            self.assertEqual(bridge._load_job(job["job_id"])["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()

// Spotify Mix Organizer — Spotify Desktop 1.3.14.3042
(function MixOrganizer() {
    const platform = window.Spicetify?.Platform;
    const history = platform?.History;
    if (!history?.listen || !platform.PlaylistAPI || !document.body) {
        setTimeout(MixOrganizer, 300);
        return;
    }
    if (window.__mixOrganizerLoaded) return;
    window.__mixOrganizerLoaded = true;

    const BRIDGE_URL = "http://127.0.0.1:8765";
    const BRIDGE_TOKEN = "__MIX_BRIDGE_TOKEN__";
    const AUDIO_ATTRIBUTES_V2 = 222;
    const api = platform.PlaylistAPI;

    function getCurrentPlaylistId() {
        return history.location?.pathname?.match(/^\/playlist\/([A-Za-z0-9]+)(?:\/|$)/)?.[1];
    }

    const button = document.createElement("button");
    button.type = "button";
    button.id = "mix-organizer-button";
    const style = document.createElement("style");
    style.textContent = [
        "#mix-organizer-button { display:inline-flex; flex:0 0 auto; align-items:center; justify-content:center;",
        "height:32px; border:0; border-radius:500px; padding:0 16px; white-space:nowrap;",
        "font-family:inherit; font-size:.875rem; font-weight:700;",
        "background:rgba(var(--spice-rgb-text,255,255,255),.102); color:var(--spice-text,#fff); cursor:pointer }",
        "#mix-organizer-button:hover:enabled { transform:scale(1.04); background:rgba(var(--spice-rgb-text,255,255,255),.18) }",
        "#mix-organizer-button:disabled { opacity:.6; cursor:progress }",
        "#mix-organizer-dialog { width:min(570px,calc(100vw - 48px)); box-sizing:border-box; max-height:80vh;",
        " border:1px solid #444; border-radius:12px; padding:24px; color:#fff; background:#242424; font:inherit }",
        "#mix-organizer-dialog::backdrop { background:#0009 }",
        "#mix-organizer-dialog h2 { margin:0 0 12px }",
        "#mix-organizer-dialog p { color:#ddd; line-height:1.45; margin:12px 0 }",
        "#mix-organizer-dialog a { color:#a9f5b8; text-decoration:underline }",
        "#mix-organizer-dialog label { display:block; margin:16px 0 }",
        "#mix-organizer-dialog select { display:block; width:100%; padding:8px; margin-top:6px;",
        " font:inherit; color:#fff; background:#333; border:1px solid #777; border-radius:4px }",
        "#mix-organizer-dialog progress { display:block; width:100%; accent-color:#1ed760 }",
        "#mix-organizer-dialog progress[hidden] { display:none }",
        "#mix-organizer-dialog .mix-actions { display:flex; justify-content:flex-end; gap:12px; margin-top:20px }",
        "#mix-organizer-dialog button { font:inherit; font-weight:700; cursor:pointer; border:0; border-radius:40px;",
        " padding:8px 16px; background:#444; color:#fff }",
        "#mix-organizer-dialog button:last-child:not(:only-child) { background:#1ed760; color:#111 }",
        "#mix-organizer-dialog button:disabled { opacity:.6; cursor:wait }",
        "#mix-organizer-dialog ol { list-style:decimal; max-height:38vh; overflow:auto; margin:12px 0; padding-left:36px }",
        "#mix-organizer-dialog li { padding:8px 4px; border-bottom:1px solid #444 }",
        "#mix-organizer-dialog small { display:block; color:#ddd; overflow-wrap:anywhere }",
    ].join("");
    document.head.append(style);

    function setBusy(busy) {
        button.disabled = busy;
        button.setAttribute("aria-busy", String(busy));
        button.textContent = busy ? "Organising…" : "Auto Organise Mix";
    }

    function mount() {
        const pid = getCurrentPlaylistId();
        const page = pid && document.querySelector('[data-testid="playlist-page"][data-test-uri="spotify:playlist:' + pid + '"]');
        // The full Mix pill sits in a carousel. The compact Mix toggle sits in the action row.
        const toolbar = page?.querySelector('[data-testid="playlist-toolbar"] [data-carousel-item]');
        const actions = page?.querySelector('[data-action-bar-row-slot="actions"], [data-testid="action-bar-row-actions"]');
        const mix = toolbar?.querySelector('.JLdZjdFwZcZ8FUp0TVBj button[aria-pressed], button[aria-label="Mix"]')
            || actions?.querySelector('button[aria-label="Mix"], button.iWWs5ailJSjBH8Dsl9DQ, button.Zr1MhYWusl39K67ikuFo');
        const row = mix?.closest('[data-carousel-item], [data-action-bar-row-slot="actions"], [data-testid="action-bar-row-actions"]')
            || toolbar || actions;
        if (!row) {
            button.remove();
            return;
        }
        // Insert outside Spotify's tooltip and animated on/off wrappers.
        let anchor = mix;
        while (anchor && anchor.parentElement !== row) anchor = anchor.parentElement;
        const height = mix?.offsetHeight || 32;
        if (button.style.height !== height + "px") button.style.height = height + "px";
        if (anchor) {
            if (anchor.nextElementSibling !== button) anchor.after(button);
        } else if (button.parentElement !== row) {
            row.append(button);
        }
    }

    let frame = 0;
    function scheduleMount() {
        if (frame) return;
        frame = requestAnimationFrame(() => {
            frame = 0;
            mount();
        });
    }

    function extractMixMeta(item) {
        let bpm = null;
        let camelot = null;
        for (const raw of [item, item.audioAttributesV2, item.extensions?.audioAttributesV2,
            item.extensions?.AudioAttributesV2, item.extensions?.[AUDIO_ATTRIBUTES_V2], item.extensions?.AUDIO_ATTRIBUTES_V2]) {
            if (!raw) continue;
            const data = raw.data || raw;
            const tempo = Number(data.bpm);
            const key = data.key?.camelotKey ?? data.trackKey?.camelotKey ?? data.camelotKey;
            const code = String(key?.value ?? key ?? "").trim().toUpperCase();
            if (Number.isFinite(tempo) && tempo > 0) bpm ??= Math.round(tempo * 10) / 10;
            if (/^(1[0-2]|[1-9])[AB]$/.test(code)) camelot ??= code;
            if (bpm && camelot) break;
        }
        return { spotify_bpm: bpm, spotify_camelot: camelot };
    }

    async function fetchAllPlaylistItems(uri, hints = false) {
        const options = { limit: 100, offset: 0 };
        if (hints) options.trackExtensions = [AUDIO_ATTRIBUTES_V2];
        let playlist;
        try {
            playlist = await api.getPlaylist(uri, {}, options);
        } catch (err) {
            if (!hints) throw err;
            return fetchAllPlaylistItems(uri);
        }
        const meta = playlist.metadata;
        if (meta.uri && meta.uri !== uri) throw new Error("Wrong playlist returned.");
        if (meta.isOwnedBySelf === false && !meta.permissions?.canDelete) {
            throw new Error("Open a playlist you can edit.");
        }
        const total = playlist.contents.totalLength;
        const rows = [...playlist.contents.items];
        while (rows.length < total) {
            const page = await api.getContents(uri, { ...options, offset: rows.length });
            if (page.totalLength !== total || !page.items.length) throw new Error("Playlist changed during export.");
            rows.push(...page.items);
        }
        if (!rows.length || rows.length !== total) throw new Error("Empty or incomplete playlist.");
        const seen = new Set();
        const items = rows.map((it, orig_index) => {
            if (!it?.uid || seen.has(it.uid)) throw new Error("Missing or duplicate playlist row ID.");
            seen.add(it.uid);
            const is_local = Boolean(it.isLocal || it.uri?.startsWith("spotify:local:"));
            return {
                orig_index, uid: it.uid, uri: it.uri || null, name: it.name || "<unavailable>",
                artists: (it.artists || []).map(a => a?.name).filter(Boolean),
                album: it.album?.name ?? it.albumName ?? null,
                duration_ms: it.duration?.milliseconds ?? it.duration_ms ?? null,
                type: it.type, is_local, movable: Boolean(it.uri && !is_local),
                ...extractMixMeta(it),
            };
        });
        return {
            playlist_uri: uri, playlist_id: uri.split(":").pop(), name: meta.name,
            snapshot_id: meta.revisionId ?? meta.snapshotId ?? null, items,
        };
    }

    const same = (a, b) => a.length === b.length && a.every((uid, i) => uid === b[i]);

    async function moveBlocks(uri, state, target, progress) {
        const work = state.order;
        for (let dst = 0; dst < work.length; dst++) {
            progress?.(dst, work.length);
            if (work[dst] === target[dst]) continue;
            const src = work.indexOf(target[dst], dst);
            if (src < 0) throw new Error("Unknown playlist row.");
            let len = 1;
            while (src + len < work.length && work[src + len] === target[dst + len]) len++;
            const block = work.slice(src, src + len);
            state.next = work.slice();
            state.next.splice(src, len);
            state.next.splice(dst, 0, ...block);
            // PlaylistAPI serializes rows and the destination using their uid fields.
            await api.move(uri, block.map(uid => ({ uid })), { before: { uid: work[dst] } });
            work.splice(src, len);
            work.splice(dst, 0, ...block);
            state.moves++;
        }
        progress?.(work.length, work.length);
    }

    async function applyTargetUids(snapshot, target, progress) {
        const uri = snapshot.playlist_uri;
        const original = snapshot.items.map(it => it.uid);
        const ids = new Set(original);
        const readOrder = async () => {
            const live = await fetchAllPlaylistItems(uri);
            return live.items.map(it => it.uid);
        };
        if (!Array.isArray(target) || target.length !== ids.size || new Set(target).size !== ids.size
            || target.some(uid => !ids.has(uid))
            || snapshot.items.some((it, i) => !it.movable && target[i] !== it.uid)) {
            throw new Error("Invalid target order.");
        }
        if (!same(await readOrder(), original)) throw new Error("Playlist changed since export. Re-run Auto Organise.");
        const state = { order: original.slice(), moves: 0 };
        try {
            await moveBlocks(uri, state, target, progress);
            if (!same(await readOrder(), target)) throw new Error("Order verification failed.");
            return { verified: true, move_count: state.moves };
        } catch {
            // A failed request may still have moved its block. Never undo unrelated edits.
            let rollback = "unverified";
            try {
                const live = await readOrder();
                if (same(live, original)) rollback = "unchanged";
                else if (same(live, state.order) || (state.next && same(live, state.next))) {
                    await moveBlocks(uri, { order: live, moves: 0 }, original);
                    if (same(await readOrder(), original)) rollback = "restored";
                } else rollback = "skipped";
            } catch { /* Leave the backup and recovery record for manual inspection. */ }
            return { verified: false, move_count: state.moves, rollback };
        }
    }

    async function bridgeFetch(path, payload) {
        let res;
        try {
            res = await fetch(BRIDGE_URL + path, {
                method: payload ? "POST" : "GET",
                headers: { "Content-Type": "application/json", "X-Mix-Token": BRIDGE_TOKEN },
                body: payload ? JSON.stringify(payload) : undefined,
                credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(15000),
            });
        } catch {
            throw new Error("Cannot reach bridge. Run py bridge.py serve.");
        }
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "Bridge HTTP " + res.status);
        return data;
    }

    function element(tag, text) {
        const node = document.createElement(tag);
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function openOrganiser() {
        const dialog = element("dialog");
        dialog.id = "mix-organizer-dialog";
        dialog.setAttribute("aria-labelledby", "mix-organizer-title");
        const title = element("h2", "Organise mix");
        title.id = "mix-organizer-title";
        const status = element("p");
        status.setAttribute("role", "status");
        const progress = element("progress");
        progress.setAttribute("aria-label", "Mix organisation progress");
        progress.hidden = true;
        const content = element("div");
        const actions = element("div");
        actions.className = "mix-actions";
        dialog.append(title, status, progress, content, actions);
        document.body.append(dialog);
        dialog.showModal();

        function setStatus(message, value, max) {
            if (status.textContent !== message) status.textContent = message;
            progress.hidden = value === undefined;
            if (max) {
                if (progress.max !== max) progress.max = max;
                if (progress.value !== value) progress.value = value;
            } else {
                progress.removeAttribute("value");
            }
        }

        function choose(...labels) {
            actions.replaceChildren();
            return new Promise(resolve => {
                function complete(choice) {
                    actions.replaceChildren();
                    dialog.oncancel = event => event.preventDefault();
                    resolve(choice);
                }
                dialog.oncancel = event => {
                    event.preventDefault();
                    complete(labels[0]);
                };
                for (const label of labels) {
                    const control = element("button", label);
                    control.type = "button";
                    control.onclick = () => complete(label);
                    actions.append(control);
                }
                actions.firstElementChild?.focus();
            });
        }

        dialog.oncancel = event => event.preventDefault();
        return { dialog, content, choose, setStatus };
    }

    function addSelect(container, caption, options) {
        const label = element("label", caption);
        const select = element("select");
        for (const [value, name] of options) {
            const option = element("option", name);
            option.value = value;
            select.append(option);
        }
        label.append(select);
        container.append(label);
        return select;
    }

    function renderPreview(ui, preview) {
        const stats = [];
        if (preview.missing_bpm_count) stats.push(preview.missing_bpm_count + " without BPM");
        if (preview.low_confidence_count) stats.push(preview.low_confidence_count + " low confidence");
        const awkward = preview.ordered.filter(row => row.transition_from_prev?.cost > 10).length;
        if (awkward) stats.push(awkward + " awkward transitions");
        ui.setStatus(preview.ordered.length + " tracks" + (stats.length ? " · " + stats.join(" · ") : ""));
        const order = element("ol");
        order.setAttribute("aria-label", "Proposed track order");
        order.tabIndex = 0;
        for (const row of preview.ordered) {
            const item = element("li", row.name || "Unavailable track");
            const flags = [row.artists.join(", "), row.bpm ? row.bpm + " BPM" : "BPM unknown",
                row.camelot || "Key unknown"];
            if (row.confidence === "low") flags.push("Low confidence");
            if (!row.movable) flags.push("Pinned");
            item.append(element("small", flags.filter(Boolean).join(" · ")));
            const transition = row.transition_from_prev;
            if (transition?.cost > 10 || /incoming (?:x|÷)2/.test(transition?.bpm_note || "")) {
                item.append(element("small", [transition.bpm_note, transition.key_note].filter(Boolean).join(" · ")));
            }
            if (row.note) item.append(element("small", row.note));
            order.append(item);
        }
        ui.content.replaceChildren(order);
        if (preview.warning) ui.content.prepend(element("p", preview.warning));
    }

    async function waitForPreview(path, ui) {
        const deadline = Date.now() + 30 * 60 * 1000;
        while (Date.now() < deadline) {
            const job = await bridgeFetch(path);
            if (job.status === "preview") return job.preview;
            if (job.status === "cancelled") return null;
            if (job.status !== "working") throw new Error(job.error || "The job is no longer running.");
            const step = job.progress;
            if (step?.stage === "catalog") {
                ui.setStatus(`Checking ${step.provider} · ${step.checked} of ${step.total} tracks`, step.checked, step.total);
            } else if (step?.stage === "research") {
                ui.setStatus(`Researching tracks ${step.checked + 1}–${step.checked + step.batch} of ${step.total}`,
                    step.checked, step.total);
            } else {
                ui.setStatus(step?.stage === "organise" ? "Building track order…" : "Checking tempo and key…", null);
            }
            await new Promise(resolve => setTimeout(resolve, 750));
        }
        throw new Error("Timed out waiting for plan. No moves made.");
    }

    async function applyApproved(path, snapshot, target, ui) {
        ui.content.replaceChildren();
        ui.setStatus("Checking the current playlist order…", null);
        let result;
        let message;
        try {
            result = await applyTargetUids(snapshot, target, (done, total) => {
                ui.setStatus(done === total ? "Verifying playlist order…" :
                    `Placing tracks · ${done} of ${total} checked`, done, total);
            });
            message = result.verified ? `Mix organised and verified (${result.move_count} moves).` :
                ["restored", "unchanged"].includes(result.rollback) ? "Reorder failed. Original order verified." :
                    "Reorder failed. Check the playlist and the saved backup.";
        } catch (err) {
            result = { verified: false, move_count: 0, rollback: "not_started" };
            message = err.message;
        }
        try {
            await bridgeFetch(path + "/done", result);
        } catch {
            message += " The bridge could not save the final status.";
        }
        ui.setStatus(message);
        await ui.choose("Done");
    }

    async function onButtonClick() {
        const pid = getCurrentPlaylistId();
        if (!pid || button.disabled || button.closest("[data-test-uri]")?.dataset.testUri !== "spotify:playlist:" + pid) return;
        setBusy(true);
        const ui = openOrganiser();
        let jobPath;
        let approved = false;
        try {
            const organiser = addSelect(ui.content, "Metadata", [
                ["codex", "Codex"], ["claude", "Claude"], ["gemini", "Gemini"], ["local", "Quick local plan"],
            ]);
            const direction = addSelect(ui.content, "Tempo direction", [
                ["free", "Best transitions"], ["asc", "Build tempo"], ["desc", "Ease down"],
            ]);
            const credit = element("p", "Catalogue metadata from ");
            const reccoLink = element("a", "ReccoBeats");
            reccoLink.href = "https://reccobeats.com/";
            reccoLink.target = "_blank";
            reccoLink.rel = "noopener noreferrer";
            const link = element("a", "GetSongBPM");
            link.href = "https://getsongbpm.com/";
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            credit.append(reccoLink, " and ", link, ".");
            ui.content.append(credit);
            if (await ui.choose("Cancel", "Build preview") !== "Build preview") return;
            ui.content.replaceChildren();
            ui.setStatus("Reading playlist and Mix BPM/key…", null);
            const snapshot = await fetchAllPlaylistItems("spotify:playlist:" + pid, true);
            const resp = await bridgeFetch("/export", { ...snapshot, organiser: organiser.value, direction: direction.value });
            if ("manual" in resp) throw new Error("The bridge is out of date. Restart it before building a preview.");
            jobPath = "/job/" + encodeURIComponent(resp.job_id);
            const waiting = waitForPreview(jobPath, ui);
            const stop = ui.choose("Cancel");
            const preview = await Promise.race([waiting, stop.then(() => null)]);
            if (!preview) return;
            renderPreview(ui, preview);
            if (await ui.choose("Cancel", "Apply order") !== "Apply order") return;
            if (getCurrentPlaylistId() !== pid) throw new Error("Return to this playlist and build a fresh preview.");
            const job = await bridgeFetch(jobPath + "/approve", {});
            approved = true;
            await applyApproved(jobPath, snapshot, job.target_uids, ui);
        } catch (err) {
            ui.content.replaceChildren();
            ui.setStatus(err.message);
            await ui.choose("Close");
        } finally {
            if (jobPath && !approved) {
                try {
                    await bridgeFetch(jobPath + "/cancel", {});
                } catch { /* The bridge may already have ended the job. */ }
            }
            ui.dialog.remove();
            setBusy(false);
        }
    }

    setBusy(false);
    button.addEventListener("click", onButtonClick);
    const observer = new MutationObserver(scheduleMount);
    function onNavigate() {
        observer.disconnect();
        if (getCurrentPlaylistId()) {
            observer.observe(document.body, {
                childList: true, subtree: true, attributes: true, attributeFilter: ["data-test-uri"],
            });
        }
        scheduleMount();
    }
    const unlisten = history.listen(() => queueMicrotask(onNavigate));
    window.addEventListener("pagehide", event => {
        if (event.persisted) return;
        observer.disconnect();
        unlisten?.();
        cancelAnimationFrame(frame);
        button.remove();
        style.remove();
        delete window.__mixOrganizerLoaded;
    });
    onNavigate();
})();

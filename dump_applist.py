#!/usr/bin/env python3
"""Maintain a full Steam app-id database — every product type, split into
per-type files (game, tool, dlc, application, music, video, demo, hardware,
...), plus a combined applist.json with the steamcmd-installable subset
(game + tool + application) in the classic GetAppList shape gamefetcher
consumes.

Uses anonymous PICS — the same keyless Steam-client protocol steamcmd uses;
no account, no Web API key. This exists because Valve removed the keyless
ISteamApps/GetAppList and its replacement (IStoreService, key-gated) exposes
no tools, so no public database carries dedicated servers released after
mid-2023.

Steam no longer accepts anonymous logons over the legacy TCP CM protocol, so
this connects over WebSocket via the SolsticeGameStudios fork of
ValvePython/steam (see requirements.txt).

Files under --data-dir:
    all.json      [{appid, name, type}]      — master, source of truth
    <type>.json   [{appid, name}]            — one per product type
    applist.json  {"applist":{"apps":[...]}} — game+tool+application combined
    meta.json     {changenumber, scanned_to} — incremental-update state

Bootstrap / full rebuild (~30 min — scans the whole id space):
    python dump_applist.py --scan-to auto --scan-from 1
Incremental (seconds — only apps changed since the last run; falls back to a
full rebuild when the last run is older than the PICS change history):
    python dump_applist.py
Tail rescan (minutes — catches new releases the changes feed misses):
    python dump_applist.py --rescan-tail 1000000
"""

import argparse
import json
import sys
import time
from pathlib import Path

import gevent
from steam.client import SteamClient
from steam.core.cm import CMClient
from steam.core.connection import Connection, WebsocketConnection
from steam.enums import EResult
from wsproto import events as wsevents
from wsproto.connection import ConnectionState

# The subset steamcmd can install; what gamefetcher's combined file carries.
# Dedicated servers appear as both "game" (Rust DS) and "tool" (Palworld DS).
# Every other type still gets its own per-type file.
INSTALLABLE_TYPES = {"game", "tool", "application"}
# 5000 ids per PICS call measured at ~1s (vs 0.7s for 500) — bigger batches
# are nearly free, the pause dominates politeness.
BATCH = 5000
BATCH_PAUSE = 0.5
PICS_TIMEOUT = 60
# After ~150 batches a CM session starts answering PICS with bare ids and no
# app data, indistinguishable from an empty id range. Every request carries
# an app that always exists; if it comes back without a name, the answer is
# bogus and the batch is retried on another CM.
CANARY_APPID = 730
BATCH_RETRIES = 5
LOGIN_ATTEMPTS = 10
LOGIN_BACKOFF_MAX = 30
WS_CLOSE_TIMEOUT = 5
CHECKPOINT = 100_000


def _ws_disconnect(self):
    # The fork waits forever for the closing handshake; CMs often just drop
    # the TCP connection instead.
    self.event_wsdisconnected.clear()
    if self.ws.state == ConnectionState.OPEN:
        try:
            self.socket.sendall(self.ws.send(wsevents.CloseConnection(code=1000)))
            self.socket.shutdown(2)
        except OSError:
            pass
        self.event_wsdisconnected.wait(timeout=WS_CLOSE_TIMEOUT)
    Connection.disconnect(self)


WebsocketConnection.disconnect = _ws_disconnect


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(path)


def login(client: SteamClient) -> bool:
    for attempt in range(1, LOGIN_ATTEMPTS + 1):
        result = client.anonymous_login()
        if result == EResult.OK:
            return True
        print(f"anonymous login failed on {client.current_server_addr}: {result!r} "
              f"(attempt {attempt}), retrying", file=sys.stderr)
        time.sleep(min(5 * attempt, LOGIN_BACKOFF_MAX))
    return False


def reconnect(client: SteamClient) -> None:
    if client.current_server_addr:
        client.cm_servers.mark_bad(client.current_server_addr)
    client.disconnect()
    # The fork's connection object cannot be reused after a close.
    client.connection = WebsocketConnection()
    if not login(client):
        raise RuntimeError("anonymous login failed after reconnect")


def fetch(client: SteamClient, chunk: list[int]) -> dict:
    for _ in range(BATCH_RETRIES):
        try:
            info = client.get_product_info(apps=chunk + [CANARY_APPID],
                                           timeout=PICS_TIMEOUT) or {}
        except (Exception, gevent.Timeout) as e:
            print(f"  product info failed on {client.current_server_addr}: {e!r}, "
                  "switching server", file=sys.stderr)
        else:
            apps = info.get("apps") or {}
            canary = apps.get(CANARY_APPID) or {}
            if (canary.get("common") or {}).get("name"):
                return apps
            print(f"  bogus product info from {client.current_server_addr} "
                  f"({len(apps)} bare apps), switching server", file=sys.stderr)
        reconnect(client)
    raise RuntimeError(f"no valid product info for ids {chunk[0]}..{chunk[-1]}")


def probe(client: SteamClient, ids: list[int], apps: dict[int, dict]) -> int:
    """Fetch product info for ids in batches; record every named app with
    its product type. Returns how many apps the probed range contained."""
    found = 0
    wanted = set(ids)
    for i in range(0, len(ids), BATCH):
        chunk = ids[i : i + BATCH]
        for appid, data in fetch(client, chunk).items():
            appid = int(appid)
            if appid not in wanted:
                continue
            common = data.get("common") or {}
            name = common.get("name")
            if not name:
                continue
            app_type = (common.get("type") or "unknown").lower()
            apps[appid] = {"name": name, "type": app_type}
            found += 1
        done = min(i + BATCH, len(ids))
        if done % 100000 < BATCH or done == len(ids):
            print(f"  probed {done}/{len(ids)} ids, kept {len(apps)} apps", file=sys.stderr)
        time.sleep(BATCH_PAUSE)
    return found


def write_outputs(data_dir: Path, apps: dict[int, dict]) -> None:
    ordered = sorted(apps.items())
    save_json(data_dir / "all.json",
              [{"appid": a, "name": v["name"], "type": v["type"]} for a, v in ordered])

    by_type: dict[str, list] = {}
    for appid, v in ordered:
        by_type.setdefault(v["type"], []).append({"appid": appid, "name": v["name"]})
    for app_type, entries in sorted(by_type.items()):
        save_json(data_dir / f"{app_type}.json", entries)

    installable = [{"appid": a, "name": v["name"]}
                   for a, v in ordered if v["type"] in INSTALLABLE_TYPES]
    save_json(data_dir / "applist.json", {"applist": {"apps": installable}})

    counts = ", ".join(f"{t}:{len(v)}" for t, v in sorted(by_type.items()))
    print(f"wrote {len(apps)} apps ({counts}); installable: {len(installable)}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    ap.add_argument("--scan-to", default="0",
                    help="bootstrap/backfill scan of the id space: 'auto' to scan until the "
                         "ids run out (stops after 200k consecutive empty ids), or an explicit "
                         "integer ceiling")
    ap.add_argument("--scan-from", type=int, default=0,
                    help="override scan start (default: continue after the stored ceiling)")
    ap.add_argument("--rescan-tail", type=int, default=0, metavar="N",
                    help="re-probe the last N ids below the stored ceiling and continue "
                         "until the ids run out; catches apps that went public without "
                         "showing up in the changes feed")
    args = ap.parse_args()

    apps: dict[int, dict] = {
        entry["appid"]: {"name": entry["name"], "type": entry.get("type", "unknown")}
        for entry in load_json(args.data_dir / "all.json", [])
    }
    meta = load_json(args.data_dir / "meta.json", {"changenumber": 0, "scanned_to": 0})

    if args.rescan_tail:
        auto, ceiling = True, 100_000_000
        start = max(1, meta["scanned_to"] - args.rescan_tail + 1)
    else:
        # 'auto' keeps scanning until two consecutive checkpoints (200k ids)
        # contain nothing — i.e. past the end of the assigned id space (a
        # hard 100M backstop guards against the heuristic ever misfiring).
        auto = args.scan_to == "auto"
        ceiling = 100_000_000 if auto else int(args.scan_to)
        start = args.scan_from or meta["scanned_to"] + 1
    full_scan = bool(ceiling) and start == 1

    client = SteamClient(protocol=CMClient.PROTOCOL_WEBSOCKET)
    if not login(client):
        print(f"anonymous login failed after {LOGIN_ATTEMPTS} attempts", file=sys.stderr)
        return 1

    try:
        # Incremental pass: everything that changed since the last run.
        if meta["changenumber"]:
            changes = client.get_changes_since(
                meta["changenumber"], app_changes=True, package_changes=False)
            if changes.force_full_app_update and not full_scan:
                # The changes feed only reaches a few hours back and GitHub
                # cron often skips runs for longer than that; storing the new
                # changenumber without a rescan would drop every change in
                # the gap.
                print(f"changenumber {meta['changenumber']} is older than the PICS "
                      "change history, rescanning the whole id space", file=sys.stderr)
                auto, ceiling, start = True, 100_000_000, 1
            changed = [c.appid for c in (changes.app_changes or [])]
            print(f"incremental: {len(changed)} changed apps since "
                  f"{meta['changenumber']}", file=sys.stderr)
            probe(client, changed, apps)
            meta["changenumber"] = changes.current_change_number
        else:
            # First run: record the baseline before scanning so nothing
            # slips between the scan and the next incremental run.
            meta["changenumber"] = client.get_changes_since(
                1, app_changes=True, package_changes=False).current_change_number
            print(f"baseline changenumber: {meta['changenumber']}", file=sys.stderr)

        # Id-space scan, checkpointed every CHECKPOINT ids. Without
        # --scan-from a re-run continues after the stored ceiling; with it,
        # the scan starts over from that id.
        if ceiling:
            print(f"scanning ids from {start}"
                  + (" until they run out" if auto else f" to {ceiling}"), file=sys.stderr)
            empty_streak = 0
            for chunk_start in range(start, ceiling + 1, CHECKPOINT):
                chunk_end = min(chunk_start + CHECKPOINT - 1, ceiling)
                found = probe(client, list(range(chunk_start, chunk_end + 1)), apps)
                meta["scanned_to"] = max(meta["scanned_to"], chunk_end)
                write_outputs(args.data_dir, apps)
                save_json(args.data_dir / "meta.json", meta)
                print(f"checkpoint: scanned to {chunk_end} ({found} apps in this chunk)",
                      file=sys.stderr)
                if auto:
                    empty_streak = empty_streak + 1 if found == 0 else 0
                    if empty_streak >= 2:
                        print("id space exhausted, stopping", file=sys.stderr)
                        break
    finally:
        client.logout()

    write_outputs(args.data_dir, apps)
    save_json(args.data_dir / "meta.json", meta)
    return 0


if __name__ == "__main__":
    sys.exit(main())

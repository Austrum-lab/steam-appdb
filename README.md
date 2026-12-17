# steam-appdb

Open database of **all** Steam app ids — games, dedicated-server tools, DLC,
software, music, videos, hardware — split into per-type JSON files. Built
over anonymous PICS (the keyless Steam-client protocol steamcmd itself uses):
no account, no API key.

## Why

Valve removed the keyless `ISteamApps/GetAppList`, and its key-gated
replacement exposes no tools — so dedicated servers can't be listed through
the Web API at all. Anonymous PICS still sees everything; this repo keeps
that data public and fresh.

## How it updates

`.github/workflows/update.yml` runs the pipeline **every hour** (cron
`17 * * * *`), plus a daily tail rescan (cron `41 4 * * *`) and manual
`workflow_dispatch`:

1. checkout + `pip install -r requirements.txt`;
2. `python dump_applist.py --data-dir data` — anonymous PICS login over
   WebSocket, asks the changes feed what changed since the changenumber
   stored in `data/meta.json`, re-probes only those app ids (seconds per
   run), rewrites the files in `data/`; then `python verify.py`;
3. commits and pushes `data/` if anything changed (only on `master`).

The daily run adds `--rescan-tail 1000000`: it re-probes the top million ids
and continues until they run out (a few minutes). The changes feed does not
report every app that goes public — before the tail rescan existed, about 6%
of the database (mostly recent releases) was missing.

Manual runs pick a `mode`: `incremental`, `tail`, or `full` (rebuild from id
1, ~30 minutes).

### When it fails

A failing run on `master` opens an issue (one at a time, until it is closed).

PICS keeps only a few hours of change history (~6–7k changenumbers, roughly
3–4 hours), and GitHub regularly skips scheduled runs for longer than that.
When the stored changenumber has fallen out of the window, the run rebuilds
the database from id 1 instead (~30 minutes) rather than silently skipping
the gap.

### Transport

Steam no longer accepts anonymous logons over the legacy TCP CM protocol —
the only one ValvePython/steam 1.4.4 supports. `requirements.txt` pins the
[SolsticeGameStudios fork](https://github.com/SolsticeGameStudios/steam),
which adds the WebSocket transport. `dump_applist.py` works around three
problems in it: CM sessions that start returning bare ids without app data
(detected with a canary app on every request, then the CM is switched),
disconnects that wait forever for a closing handshake, and connection objects
that cannot be reused after a close.

## Repository layout

```
dump_applist.py               the dumper (anonymous PICS, incremental)
verify.py                     sanity checks for a bootstrapped data/
requirements.txt
.github/workflows/update.yml  the update pipeline (hourly)
data/                         generated:
  all.json                    [{appid, name, type}] — master list
  game.json, tool.json, dlc.json, application.json,
  music.json, video.json, demo.json, hardware.json, ...
                              [{appid, name}] per product type
  applist.json                {"applist":{"apps":[...]}} — the
                              steamcmd-installable subset (game+tool+application)
  meta.json                   PICS changenumber + scanned ceiling
```

## Setup

1. Create a public repo and copy this directory's contents into it.
2. Bootstrap the database once (locally is fine, takes roughly 30–60
   minutes — batches of 5000 ids per PICS call, checkpoint every 100k):

   ```sh
   pip install -r requirements.txt
   python dump_applist.py --scan-to auto
   git add data/ && git commit -m "bootstrap" && git push
   ```

   `auto` scans the id space from the beginning and stops by itself once
   200k consecutive ids turn out empty — i.e. past the end of Steam's
   assigned id range (an explicit integer ceiling is also accepted). If the
   run dies, re-run the same command: it resumes from the last checkpoint.
   To rebuild an existing database from scratch, add `--scan-from 1`.

   Check the result before pushing: `python verify.py` (file consistency +
   spot checks of well-known apps and dedicated servers) — expect `ALL GOOD`.

3. Done — the pipeline keeps `data/` fresh from here on.

## Wiring into gamefetcher

https://github.com/Austrum-lab/game-fetcher-cli

Point at the installable subset (single URL, classic GetAppList shape), or at
individual per-type files — both shapes are parsed:

```yaml
# gamefetcher.yaml
app_list_urls:
  - https://raw.githubusercontent.com/<owner>/steam-appdb/master/data/applist.json
```

Once this repo is live it can replace all of gamefetcher's default sources.

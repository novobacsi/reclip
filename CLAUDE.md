# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

ReClip is a self-hosted video/audio downloader: a thin Flask wrapper around the `yt-dlp` CLI with a single-page vanilla-JS frontend. It can also record live streams. The entire backend is `app.py`; the entire frontend is `templates/index.html` (HTML + CSS + JS in one file, no build step).

## Running

```bash
./reclip.sh                       # dev: creates ./venv, installs deps, updates yt-dlp, runs on :8899
docker compose up --build         # containerized (gunicorn), persists downloads in a named volume
python3 app.py                    # run directly (assumes deps + yt-dlp + ffmpeg already present)
```

- Settings come from environment variables; `.env.example` documents all of them. Docker Compose passes an optional `.env` (`env_file` with `required: false`, Compose ≥ 2.24) and `reclip.sh` sources it. Keep `.env.example`, the README table and this list in sync when adding a setting.
- `PORT` (default 8899) and `HOST` (default 127.0.0.1) are read from the environment. `reclip.sh` and Docker bind appropriately; note the raw `app.py` default host is loopback-only.
- `RECLIP_MAX_DOWNLOADS` (default 4) caps concurrent downloads **and** live recordings server-wide, across all users; extra downloads wait FIFO in the `queued` status, while a live recording takes a slot in `start_download` via `_try_acquire_slot` (only if one is free and nobody waits) or is refused with `503 Server busy`.
- `RECLIP_TIMEOUT` (default 300) is the per-download time limit in seconds; `0` disables it. Live recordings never time out.
- `RECLIP_MAX_LIVE_DURATION` (default 28800 = 8 h) stops a live recording at that length and saves it like a manual Stop; `0` disables it.
- `RECLIP_RETENTION_HOURS` (default 24, decimals allowed, `0` = keep forever): `_cleanup` runs at startup and every 10 min (`_cleanup_loop` thread) and deletes files of jobs finished longer ago, plus "<job_id>.*" files no history entry knows (older than 1 h). It only ever touches files named like a job ID and skips running jobs. History rows stay with `file = NULL`; old jobs are dropped from the in-memory `jobs` dict (via `finished_at`, set by `_db_finish`).
- `RECLIP_DATA_DIR` (default `./data`, Docker volume `reclip-data` at `/app/data`) holds `reclip.db`, the SQLite download history.
- Cookies: `DATA_DIR/cookies.txt` (Netscape format, normalized by `_parse_cookies` to what yt-dlp accepts, mode 0600, written atomically) is managed in the page's Advanced panel via `GET`/`PUT`/`DELETE /api/cookies`. `GET` returns only presence, domains and mtime — **never** cookie values. Every yt-dlp call wraps in `with _cookies_args() as cookies:`, which yields `["--cookies", <private temp copy in DATA_DIR/.cookies-tmp>]` (yt-dlp rewrites the jar on exit, so jobs must not share one file; the folder is wiped at startup in case a crash left copies) or `[]`. New yt-dlp calls must use it too. yt-dlp quotes rejected cookie lines **with their values** in its output, so any yt-dlp output shown to users or logged must go through `_redact_cookies(line, active)` (it only redacts when cookies were passed to that call; otherwise yt-dlp's normal "use --cookies" sign-in hints stay visible).
- `RECLIP_ALLOWED_HOSTS` (optional, comma-separated; entries normalized by `_host_name`: port and trailing dot dropped, bare IPv6 bracketed): `_check_host` (`before_request`) answers `400` for any other `Host`; loopback names are always allowed. Unset = any host. Behind a proxy the app sees whatever Host the proxy passes (the README's nginx example sets `Host $host`).
- Set `RECLIP_NO_UPDATE=1` to skip the automatic `yt-dlp` upgrade that both `reclip.sh` and `docker-entrypoint.sh` run on startup.
- Docker image is rootless: runs as `1000:1000`, app code owned by root (not writable), only `/app/downloads` and `/app/data` writable. `HOME=/tmp`; the entrypoint installs yt-dlp updates with `pip --target /tmp/ytdlp`, first on `PYTHONPATH` (the image's `/usr/local/bin/yt-dlp` launcher imports whichever `yt_dlp` comes first), so it works for any `--user` uid and with `read_only: true`; compose mounts `/tmp` as a size-limited, noexec tmpfs — don't rely on executing anything from `/tmp`. The entrypoint exits with a message if a data folder isn't writable. Compose also sets `cap_drop: ALL`, `no-new-privileges`, `pids_limit` — keep the image working under all of them (no root steps at runtime, nothing written outside `/tmp` and the two data folders).

There is **no test suite, no linter, and no build tooling**. `yt-dlp` and `ffmpeg` are external CLI programs invoked via `subprocess`, not Python-library dependencies — they must be on `PATH`. `ffmpeg` is also called directly to finalize stopped live recordings.

## Architecture

Request flow, all driven by the frontend calling JSON endpoints in `app.py`:

1. **`POST /api/info`** — runs `yt-dlp --no-playlist -j <url>`, then collapses the format list to one best (highest `tbr`) entry per resolution height. Returns title/thumbnail/duration/uploader, the resolution picker options, and `is_live`.
2. **`POST /api/playlist`** — runs `yt-dlp --flat-playlist -J <url>` and returns member URLs. The frontend (`go()` in index.html) detects playlist URLs, expands them into individual URLs, then calls `/api/info` per video.
3. **`POST /api/download`** — takes `url`, `format`, `format_id`, `title`, and for live streams `live`, `from_start`, `height`. Creates a 10-char `job_id`, stores a record in the in-memory `jobs` dict (status `queued`, or `downloading` for live), and spawns a **daemon thread** running `run_download`. Returns immediately with `job_id`.
4. **`GET /api/status/<job_id>`** — polled every second by the frontend until status is `done` or `error`. Statuses: `queued` → `downloading` → (`finalizing`, live only) → `done` / `error`. Also returns `progress`/`speed`/`eta`, `queue_position` while queued, and `elapsed`/`bytes` for a running live recording (which has no percentage).
5. **`GET /api/file/<job_id>`** — serves the finished file with the sanitized title as the download name; `410` once the file has expired or was deleted, `404` if the job isn't finished.
6. **`POST /api/stop/<job_id>`** — stops a running live recording (rejected for non-live jobs).
7. **`GET /api/history`** (`?limit=`, default 50) — past jobs newest first, never with server file paths; **`DELETE /api/history/<job_id>`** removes the entry and its files (409 while running).
8. **`GET /api/slots`** — server-wide load (`max`, `active`, `queued`, `live`), shown as the dot indicator under the URL box; refreshed every 10s.
9. **`GET /health`** — `200 {"status":"ok","version":…}` if yt-dlp and ffmpeg are on `PATH` and the download and data folders are writable, else `503` with `problems`. Used by the Dockerfile `HEALTHCHECK`; keep it cheap (no subprocesses).

Key design points to preserve when editing:

- **`jobs` is an in-process dict**, and the download slots (`_slots` condition, `_active`, `_waiting`) are in-process too. The SQLite history (`jobs` table) is the persistent copy: `_db_insert` on creation (status `running`), `_db_finish` in `run_download`'s `finally` — the single place every outcome is recorded; don't add other writes for intermediate states. At import, before serving, `_restore_history` reloads `done` jobs into `jobs` and snapshots the `running` rows left by a restart; `_settle_interrupted` then handles those in a background thread, one at a time with per-row error handling (live → `_salvage_live`, files kept if that fails; others → files removed, `error`). Rows stay `running` until settled, and DELETE refuses `running` rows. The DB stores file *names* (joined with `DOWNLOAD_DIR`), never paths. History rows are never deleted automatically (only files are, see `RECLIP_RETENTION_HOURS`). In-memory state is not shared across workers — this is why the Docker `gunicorn` command runs `-w 1 --threads 4`. Adding workers would break status polling and the download cap. `_cleanup` drops jobs that finished more than `RECLIP_RETENTION_HOURS` ago; with `0` the dict still grows without bound.
- **`run_download` vs `_run_download`**: `run_download` acquires a slot (blocking in FIFO order; live jobs already hold one from `start_download`), flips the status to `downloading`, calls `_run_download`, and releases the slot in `finally` for every job. Put download logic in `_run_download`.
- **yt-dlp runs via `Popen`**, not `subprocess.run`, with `--newline --progress-template "download:PROGRESS|pct|speed|eta"`. stdout+stderr are read line by line: `PROGRESS|` lines update the job's progress fields; other lines go into a 30-line `tail` used for errors (`_error_line` prefers the last `ERROR:` line) and logged to stderr on failure (`_log_failure`). The running process is stored in `job["proc"]` so `/api/stop` can signal it. yt-dlp runs in its **own process group** (`start_new_session=True`) because it starts ffmpeg: kills (timeout, the 30 s stop fallback) go through `_kill_tree` (`os.killpg`), never `proc.kill()`, or ffmpeg is orphaned and keeps the output pipe open. A graceful Stop still sends SIGINT to yt-dlp alone so it can finalize. Since the group doesn't get terminal signals, `_kill_running_jobs` (`atexit`) SIGTERMs running jobs on a normal shutdown (the dev server maps SIGTERM/SIGHUP to `sys.exit` for this; nothing runs on SIGKILL, where the next start settles interrupted jobs). Whether a job's processes are still alive is tracked by `proc.group_done` (initialized right after `Popen`, set once the output pipe closed, i.e. every process that shared yt-dlp's output is gone), **not** `proc.poll()`: yt-dlp can exit while ffmpeg keeps running, and `poll()` would reap it. `_kill_tree` sends nothing once `group_done` is set, since the group id could then be reused.
- **Downloads write to `./downloads/`** using `<job_id>.%(ext)s` as the output template. After yt-dlp finishes, `_run_download` picks the final file (prefers exactly `<job_id>.mp4`/`.mp3`), deletes the other artifacts for that job, and records the real path in `job["file"]`. A non-zero yt-dlp exit is treated as success if the final file exists; a failed non-live download removes its files.
- **`parse_ytdlp_json`** exists because some extractors emit multiple JSON objects even with `--no-playlist`; a plain `json.loads` on the full stdout raises "Extra data". Use it (return first line) rather than `json.loads(result.stdout)` when parsing `-j` output. Note `/api/playlist` uses `-J` (single JSON doc) and can parse directly.
- **Format selection** in `_run_download`: audio → `-x --audio-format mp3`; live with a height → `-f "bv*[height<=H]+ba/b[height<=H]/bv*+ba/b"` (live format IDs differ between the HLS and `--live-from-start` DASH manifests, so select by height, not `format_id`); a chosen resolution → `-f <format_id>+bestaudio/best --merge-output-format mp4`; default → `bestvideo+bestaudio/best`.
- **Filename sanitizing**: the client-supplied `title` (editable in the UI before download) is stripped of `\/:*?"<>|`, truncated to 100 chars, and used only as the HTTP download name — the on-disk name stays `<job_id>.<ext>`.
- **Timeouts**: non-live downloads are killed after `RECLIP_TIMEOUT` seconds (default 300, `0` = never) by a `threading.Timer` (their files are removed); live recordings are instead stopped cleanly (not killed) after `RECLIP_MAX_LIVE_DURATION`. info/playlist calls time out at 60s; the live-salvage ffmpeg remux at 600s.

### Live recordings

- `/api/stop` and the max-length timer both go through `_stop_live`, which sets `job["stopping"]` and sends **SIGINT** (not SIGKILL) so yt-dlp shuts ffmpeg down cleanly; a 30s timer kills its process group (`_kill_tree`) if it hangs.
- Stopping (or a live stream failing) interrupts yt-dlp before post-processing, leaving an MPEG-TS stream named `<job_id>.mp4` or separate `.part` streams (with `--live-from-start`). `_salvage_live` remuxes these with ffmpeg into `<job_id>.live.mp4` (or re-encodes to `.live.mp3`) while the job shows `finalizing`. If salvage fails, the raw files are **kept** on disk for manual recovery rather than deleted (until `RECLIP_RETENTION_HOURS` expires).

### Security headers and page content

`_security_headers` (`after_request`) sets a CSP (`'unsafe-inline'` is needed for the inline script and `onclick` handlers; `connect-src 'self'`, `frame-ancestors 'none'`, `object-src 'none'`, `base-uri 'none'`), `nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`. If the page starts loading something from a new origin, extend the CSP. `MAX_CONTENT_LENGTH` is 2 MiB. Everything that comes from yt-dlp or a site (titles, thumbnails, format IDs, errors) is untrusted: `/api/info` only passes http(s) thumbnails and formats with a positive numeric height and an ID matching `FORMAT_ID_RE`, and the page must insert such values with `esc()` / `escAttr()` or `textContent` — never raw into HTML or inline handlers (use `data-*` attributes instead).

### Relative URLs (reverse proxy / sub-path)

Every URL in index.html is relative (`fetch('api/…')`, `static/favicon.svg`, `api/file/…`) so the app works behind a proxy that serves it under a sub-path like `/reclip/` with the prefix stripped. Never add a leading `/` to a new URL. An inline script at the top of `<head>` redirects a path without a trailing slash (`/reclip` → `/reclip/`), since relative URLs would otherwise resolve against the parent path. README has tested nginx and Caddy examples.

### Frontend queueing

There are two independent limits: the server cap (`RECLIP_MAX_DOWNLOADS`) and a per-browser-tab cap, `MAX_CONCURRENT = 2` in index.html (`enqueueDownload` / `pumpQueue`). Every download, including "Download All", goes through the client queue; live recordings skip the client queue but hold a server slot (refused when none is free). A card waiting on the server shows "Server busy · waiting for a slot (#N in line)". During polling, the progress text and bar are updated in place rather than re-rendering the card, so the spinner doesn't restart every tick.

## Versioning

Releases follow [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) and semver git tags (`vX.Y.Z`). The `VERSION` file holds the current release and is read once at startup (`APP_VERSION`, shown in the page footer); the release commit bumps it, moves `CHANGELOG.md`'s `[Unreleased]` section to the new version, and gets the tag.

## yt-dlp coupling

Extractors for sites like Instagram/Facebook break frequently and are fixed by updating yt-dlp — hence the startup auto-update. When debugging "site X stopped working," first suspect a stale yt-dlp, not this code.

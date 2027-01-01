# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.7.1] - 2027-01-01
### Fixed
- A download that hit the time limit (or a recording that had to be force-stopped) could leave its ffmpeg process running: it kept writing after cleanup, and the job stayed "downloading" and held its slot until ffmpeg exited. yt-dlp and everything it starts are now stopped together, also when ReClip itself is stopped.
- A download that finished just as its time limit hit is no longer deleted as "timed out".

## [1.7.0] - 2027-01-01
### Added
- `.env.example` documenting every setting; Docker Compose (optional `env_file`) and `reclip.sh` read a `.env` file. The compose file shows how to publish on loopback only behind a reverse proxy.
- Reverse proxy support, including serving ReClip under a sub-path such as `example.com/reclip/` (all frontend URLs are now relative); README has nginx, Caddy and Traefik examples and explains how to keep ReClip reachable only through the proxy.
- Download history (SQLite, in `RECLIP_DATA_DIR`, default `./data`; Docker volume `reclip-data`): a History section lists past downloads with Save and Delete; `GET /api/history` and `DELETE /api/history/<id>`.
- Finished downloads stay downloadable after a restart; downloads interrupted by a restart are marked as failed, and interrupted live recordings are finalized from what was recorded.
- Cookies for sites that need a sign-in, managed in the page's new Advanced section (upload or paste a `cookies.txt`); stored in the data folder, used for every yt-dlp call, and never sent back to the browser. `GET`/`PUT`/`DELETE /api/cookies`.
- `RECLIP_ALLOWED_HOSTS`: optional list of host names ReClip answers to (loopback always allowed), protecting against DNS rebinding. The README's nginx example now passes the public host name on.
- `RECLIP_RETENTION_HOURS` (default 24, `0` = keep forever): finished files, kept raw files of failed recordings and leftover files are deleted automatically; history entries stay and show "file removed". Old jobs are also dropped from memory, which previously grew without limit (unless retention is `0`). `/api/file` answers `410 File expired` for such jobs.

### Changed
- Live recordings now count against `RECLIP_MAX_DOWNLOADS` like downloads. When all slots are busy, a new recording is refused with "Server busy" (it can't wait in line like a download, because the stream moves on).
- Docker image hardened: the app code is read-only for the (unprivileged) runtime user, the base image is `python:3.12-slim-bookworm`, Flask and gunicorn versions are bounded, and yt-dlp updates go to `/tmp` so the container runs with any user id (`user:` / `--user`, with folders owned by that user) and a read-only root filesystem. The compose file now enables `read_only`, `cap_drop: ALL`, `no-new-privileges` and a process limit. The container stops with a clear message if the downloads or data folder isn't writable.

### Security
- Security headers on every response: Content-Security-Policy, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`. ReClip can no longer be shown inside an iframe (e.g. a dashboard panel). Request bodies are limited to 2 MiB.
- Fixed HTML injection in the page from site-supplied data: a crafted thumbnail URL or format ID could run script in ReClip's page. Thumbnails must be http(s) URLs, only valid format IDs are offered, and both are escaped.

## [1.6.0] - 2027-01-01
### Added
- `RECLIP_TIMEOUT` sets the per-download time limit in seconds (default 300, `0` = no limit).
- `RECLIP_MAX_LIVE_DURATION` limits live recordings (default 8 hours, `0` = no limit); at the limit the recording is stopped and saved like a manual Stop, and the card notes it.
- The running version is shown in the page footer, linking to this changelog (read from the new `VERSION` file).
- `GET /health` endpoint and a Docker `HEALTHCHECK`: reports whether yt-dlp, ffmpeg and the download folder are usable.

### Changed
- A download that hits the time limit now says so, including the limit, instead of "Request timed out — try again".

### Fixed
- Stopping a live recording twice (e.g. a repeated Stop request) no longer sends a second interrupt that could abort finalizing.

## [1.5.2] - 2027-01-01
### Fixed
- A title containing control characters (e.g. a newline) no longer makes the finished file impossible to download.
- An out-of-range `height` (e.g. `1e400`) no longer causes a server error.
- Playlist entries that aren't http(s) URLs are skipped instead of showing up as failed cards.

### Security
- URLs sent to `/api/info`, `/api/playlist` and `/api/download` must be http(s) URLs and are passed to yt-dlp after `--`, so a crafted value (e.g. `--load-info-json=…`) can no longer be interpreted as a yt-dlp option.
- `/api/download` rejects unknown `format` values and malformed `format_id`s; malformed JSON bodies return 400 instead of a server error.

## [1.5.1] - 2027-01-01
### Changed
- README rewritten for the current features: configuration table, live recording guide, Docker Compose instructions, and this fork's clone URL.
- New screenshots of the current UI.

### Removed
- Outdated demo video and screenshot from the original UI.
- Line counts from the README and `CLAUDE.md`.

## [1.5.0] - 2027-01-01
### Added
- Live stream recording: live videos show a LIVE badge and a "Record" button, with an optional "From start" mode (`--live-from-start`).
- While recording, cards show elapsed time and size on disk, and a "Stop" button (`POST /api/stop/<job_id>`).
- Stopped or interrupted recordings are remuxed with ffmpeg into a playable mp4/mp3; if that fails, the raw files are kept on the server for manual recovery.
- `/api/info` returns `is_live`; `/api/slots` reports the number of running live recordings.
- `CLAUDE.md` with architecture notes for developers.

### Changed
- Live recordings bypass both download limits and have no timeout.
- Live quality is selected by resolution height instead of format ID.

## [1.4.0] - 2027-01-01
### Added
- Server-wide cap on concurrent downloads across all users, set with `RECLIP_MAX_DOWNLOADS` (default 4); extra jobs wait in FIFO order.
- Cards waiting for a server slot show their position in line.
- `GET /api/slots` endpoint and a server load indicator under the URL box, refreshed every 10 seconds.

### Changed
- New jobs start in the `queued` status; `/api/status` returns `queue_position` while queued.

## [1.3.0] - 2027-01-01
### Added
- Client-side download queue: at most 2 downloads run at once per browser tab; the rest show as "Queued…".

### Changed
- "Download All" queues every ready card and runs them in parallel (up to the limit) instead of one after another.

## [1.2.1] - 2027-01-01
### Added
- yt-dlp's last output lines are logged to stderr when a download fails.

### Fixed
- Failed or timed-out downloads no longer leave partial files in `downloads/`.
- A download is no longer reported as failed when yt-dlp exits with an error after the final file was written.
- Error messages show yt-dlp's actual `ERROR:` line instead of whatever line was printed last.
- The finished file is picked reliably (exact `<job_id>.mp4`/`.mp3` preferred).

## [1.2.0] - 2027-01-01
### Added
- Live download progress on each card: percentage, speed, ETA and a progress bar.
- `/api/status` now returns `progress`, `speed` and `eta` fields.

### Changed
- yt-dlp is now run as a streamed subprocess; the 5-minute download timeout is enforced by a timer.

## [1.1.0] - 2027-01-01
### Added
- Editable filename on each card before downloading; the edited title is used as the saved file's name.

## [1.0.0] - 2026-07-10
### Added
- Initial fork of ReClip (upstream commit `1d161d1`).

[Unreleased]: https://github.com/novobacsi/reclip/compare/v1.7.1...HEAD
[1.7.1]: https://github.com/novobacsi/reclip/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/novobacsi/reclip/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/novobacsi/reclip/compare/v1.5.2...v1.6.0
[1.5.2]: https://github.com/novobacsi/reclip/compare/v1.5.1...v1.5.2
[1.5.1]: https://github.com/novobacsi/reclip/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/novobacsi/reclip/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/novobacsi/reclip/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/novobacsi/reclip/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/novobacsi/reclip/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/novobacsi/reclip/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/novobacsi/reclip/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/novobacsi/reclip/releases/tag/v1.0.0

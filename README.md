# ReClip

A self-hosted, open-source video and audio downloader with a clean web UI. Paste links from YouTube, TikTok, Instagram, Twitter/X, and 1000+ other sites — download as MP4 or MP3, or record live streams.

Fork of [averygan/reclip](https://github.com/averygan/reclip) with download progress, live stream recording, and download queueing. See the [changelog](CHANGELOG.md) for what's new.

![Python](https://img.shields.io/badge/python-3.8+-blue)
![License](https://img.shields.io/badge/license-MIT-green)

![ReClip](assets/preview.png)

## Features

- Download videos from 1000+ supported sites (via [yt-dlp](https://github.com/yt-dlp/yt-dlp))
- MP4 video or MP3 audio extraction
- Quality/resolution picker
- Bulk downloads — paste multiple URLs at once, with automatic deduplication
- YouTube playlists are expanded into individual videos
- Editable filename before downloading
- Live progress: percentage, speed, ETA and a progress bar
- Live stream recording — record from now or from the start of the stream, stop whenever you like
- Download history that survives restarts, with Save and Delete for past downloads
- Cookies for sites that need a sign-in, managed from the browser
- Download queue: a server-wide limit on concurrent downloads, with your place in line and a load indicator
- yt-dlp updates itself on startup, so broken site extractors get fixed automatically
- Clean, responsive UI — no frameworks, no build step

## Quick Start

```bash
brew install yt-dlp ffmpeg    # or apt install ffmpeg && pip install yt-dlp
git clone https://github.com/novobacsi/reclip.git
cd reclip
./reclip.sh
```

Open **http://localhost:8899**.

Or with Docker Compose 2.24 or newer (`docker compose version`; downloads and history are kept in named volumes):

```bash
docker compose up --build -d
```

Or a one-off container:

```bash
docker build -t reclip . && docker run -p 8899:8899 reclip
```

The container runs as an unprivileged user (uid 1000) and needs no root, no extra capabilities and no writable root filesystem — the compose file enables all of that hardening (`read_only`, `cap_drop: ALL`, `no-new-privileges`). To run as a different user, set `user: "UID:GID"` in `docker-compose.yml` (or `docker run --user`) and mount folders owned by that user for `/app/downloads` and `/app/data`; the named volumes belong to uid 1000. If a folder isn't writable, the container stops with a message saying so.

The container reports its health to Docker (`docker ps` shows `healthy` once it has started). Monitors such as Uptime Kuma can use `GET /health`: it returns `200` when yt-dlp, ffmpeg and the download and data folders are usable, otherwise `503` with the problems listed.

## Configuration

Copy `.env.example` to `.env` and uncomment what you want to change — Docker Compose and `reclip.sh` both read it. Or set these environment variables directly:

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8899` | Port to listen on when running `app.py` / `reclip.sh`. The Docker image always listens on 8899; change the published port with `-p` or `ports:` instead. |
| `HOST` | `127.0.0.1` | Address to bind when running `app.py` / `reclip.sh`. Set to `0.0.0.0` to reach ReClip from other devices on your network — ReClip has no login, so only on a trusted network. Docker always binds `0.0.0.0`. |
| `RECLIP_TIMEOUT` | `300` | Time limit per download, in seconds. `0` means no limit (a stuck download then holds its slot until restart). Live recordings have no limit. |
| `RECLIP_MAX_LIVE_DURATION` | `28800` | Maximum length of a live recording, in seconds (default 8 hours). The recording is stopped and saved when it's reached. `0` means no limit. |
| `RECLIP_MAX_DOWNLOADS` | `4` | Maximum concurrent downloads and live recordings across all users. Extra downloads wait in line; a live recording is refused ("Server busy") when all slots are in use. |
| `RECLIP_RETENTION_HOURS` | `24` | How long finished files are kept on the server, in hours. `0` keeps them forever. History entries stay and show "file removed". |
| `RECLIP_DATA_DIR` | `./data` | Where the download history database and stored cookies are kept. Docker Compose stores it in the `reclip-data` volume. |
| `RECLIP_ALLOWED_HOSTS` | unset | Comma-separated host names ReClip may be reached by, e.g. `reclip.example.com,192.168.1.10`. Other `Host` headers get `400`, which protects against DNS rebinding (a malicious website using your browser to reach ReClip on your network). Ports are ignored; write IPv6 addresses as `[fd00::5]`. `localhost`, `127.0.0.1` and `[::1]` always work. Unset allows any host. Behind a reverse proxy, list the public name (see below). |
| `RECLIP_NO_UPDATE` | unset | Set to `1` to skip the automatic yt-dlp update on startup. |

## Reverse proxy

ReClip works at the root of a domain (`reclip.example.com`) or under a sub-path (`example.com/reclip/`). For a sub-path, the proxy must **strip the prefix** before passing requests on, because ReClip itself always serves from `/`. ReClip has no login, so put authentication in front of it (e.g. your proxy's basic auth or an SSO middleware) if it's reachable from outside your network — and make sure ReClip itself is only reachable through the proxy: with Docker, publish the port on loopback only (`"127.0.0.1:8899:8899"`) or drop `ports:` and put the proxy on the same Docker network. (Docker's published ports bypass host firewalls like ufw.) `reclip.sh` already listens on `127.0.0.1` only.

**nginx** — sub-path:

```nginx
location /reclip/ {
    proxy_pass http://127.0.0.1:8899/;   # trailing slash strips /reclip
    proxy_set_header Host $host;         # pass the public name (for RECLIP_ALLOWED_HOSTS)
    proxy_read_timeout 120s;             # fetching video info can take up to 60 s
    proxy_buffering off;                 # stream large files straight to the browser
    client_max_body_size 2m;             # room for uploading a cookies.txt (max 1 MiB)
}
```

**Caddy** — sub-path (`handle_path` strips the prefix):

```caddy
example.com {
    redir /reclip /reclip/
    handle_path /reclip/* {
        reverse_proxy 127.0.0.1:8899
    }
}
```

Or a whole subdomain:

```caddy
reclip.example.com {
    reverse_proxy 127.0.0.1:8899
}
```

**Traefik** — Docker labels for the `reclip` service, sub-path (not tested by us; adapt to your setup):

```yaml
labels:
  - traefik.enable=true
  - traefik.http.routers.reclip.rule=Path(`/reclip`) || PathPrefix(`/reclip/`)
  - traefik.http.routers.reclip.middlewares=reclip-strip
  - traefik.http.middlewares.reclip-strip.stripprefix.prefixes=/reclip
  - traefik.http.services.reclip.loadbalancer.server.port=8899
```

ReClip sends its own security headers (including `X-Frame-Options: DENY`, so it can't be embedded in an iframe); don't add conflicting ones at the proxy.

If you set `RECLIP_ALLOWED_HOSTS`, list the public name the browser uses (e.g. `example.com`): Caddy and Traefik pass it on by default, and the nginx example above does so with `proxy_set_header Host $host`.

Opening the sub-path without the trailing slash (`/reclip`) ends up at `/reclip/`: nginx and Caddy redirect it themselves, and otherwise the page redirects itself.

## Usage

1. Paste one or more video URLs into the input box
2. Choose **MP4** (video) or **MP3** (audio)
3. Click **Fetch** to load video info and thumbnails
4. Optionally edit the filename and pick a quality/resolution
5. Click **Download** on individual videos, or **Download All**

Each card shows its progress while downloading, and the file is saved automatically when it's done. Each browser tab runs up to 2 downloads at once; when the server is busy, a card shows its place in line.

![Download in progress](assets/preview-progress.png)

### Recording a live stream

Paste the URL of a stream that is live right now (a channel's `/live` URL works too). The card gets a **LIVE** badge and a **Record** button. Turn on **From start** to record from the beginning of the stream instead of from now.

![Live stream ready to record](assets/preview-live-ready.png)

While recording, the card shows the elapsed time and size. Click **Stop** to finish — ReClip finalizes the recording into a playable file and saves it. Recordings are stopped and saved automatically after 8 hours (see `RECLIP_MAX_LIVE_DURATION`). Each recording uses one of the server's download slots (`RECLIP_MAX_DOWNLOADS`) for as long as it runs; if all slots are busy, **Record** is refused with "Server busy" instead of waiting, since a live stream can't be paused.

![Recording a live stream](assets/preview-live.png)

### History

The **History** section under the cards lists past downloads — from everyone using this server — with **Save** while the file is still there and **Delete** to remove the entry and its file. Files are deleted automatically 24 hours after they finished (`RECLIP_RETENTION_HOURS`); the entries stay. It survives restarts: finished files stay downloadable, a download interrupted by a restart shows as failed, and an interrupted live recording is finalized from what was recorded so far.

### Cookies (sites that need a sign-in)

Some downloads only work when you're signed in: age-restricted or members-only videos, Instagram, or YouTube asking you to "confirm you're not a bot" (common on servers and VPNs). Open **Advanced**, then upload or paste a `cookies.txt` file exported from a browser where you're signed in (Netscape format, e.g. with the "Get cookies.txt LOCALLY" extension). ReClip stores it in the data folder and uses it for every download. Tip: export from a private/incognito window and close it afterwards, so the browser doesn't rotate the session away; re-export when downloads start asking for a sign-in again.

Keep in mind: the cookies give access to those accounts and are used for **everyone's** downloads on this server. They are never shown again after saving, but anyone who can open ReClip can replace or remove them — another reason to keep ReClip private or behind a login.

## Supported Sites

Anything [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), including:

YouTube, TikTok, Instagram, Twitter/X, Reddit, Facebook, Vimeo, Twitch, Dailymotion, SoundCloud, Loom, Streamable, Pinterest, Tumblr, Threads, LinkedIn, and many more.

If a site suddenly stops working, it's usually fixed by a newer yt-dlp — restart ReClip to update it. If it asks you to sign in, add cookies (see above).

## Stack

- **Backend:** Python + Flask, single file
- **Frontend:** Vanilla HTML/CSS/JS (single file, no build step)
- **Download engine:** [yt-dlp](https://github.com/yt-dlp/yt-dlp) + [ffmpeg](https://ffmpeg.org/) (both must be installed)
- **Python dependencies:** 2 (Flask, yt-dlp)

## Disclaimer

This tool is intended for personal use only. Please respect copyright laws and the terms of service of the platforms you download from. The developers are not responsible for any misuse of this tool.

## License

[MIT](LICENSE)

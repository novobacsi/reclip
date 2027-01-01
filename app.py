import os
import sys
import time
import uuid
import signal
import glob
import json
import re
import shutil
import subprocess
import threading
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file, render_template

app = Flask(__name__)
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}


def _read_version():
    """Version from the VERSION file next to app.py, or "0.0.0-dev" if it's missing."""
    try:
        with open(os.path.join(os.path.dirname(__file__), "VERSION")) as f:
            return f.read().strip() or "0.0.0-dev"
    except OSError:
        return "0.0.0-dev"


APP_VERSION = _read_version()

# Server-wide cap on concurrent (non-live) downloads, shared by all users.
# Extra jobs wait in FIFO order in the "queued" state. Live recordings are
# exempt: they can't wait (the stream moves on) and may run for hours.
MAX_DOWNLOADS = max(1, int(os.environ.get("RECLIP_MAX_DOWNLOADS", "4")))
# Per-download time limit in seconds; 0 disables it. Live recordings never time out.
DOWNLOAD_TIMEOUT = max(0, int(os.environ.get("RECLIP_TIMEOUT", "300")))
# Maximum length of a live recording in seconds (default 8 h); 0 disables it.
MAX_LIVE_DURATION = max(0, int(os.environ.get("RECLIP_MAX_LIVE_DURATION", "28800")))
_slots = threading.Condition()
_active = set()    # job_ids currently holding a slot
_waiting = []      # job_ids queued for a slot, oldest first


def _acquire_slot(job_id):
    with _slots:
        _waiting.append(job_id)
        while _waiting[0] != job_id or len(_active) >= MAX_DOWNLOADS:
            _slots.wait()
        _waiting.pop(0)
        _active.add(job_id)


def _release_slot(job_id):
    with _slots:
        _active.discard(job_id)
        _slots.notify_all()


def _queue_position(job_id):
    """1-based position in the wait queue, or None if not waiting."""
    with _slots:
        try:
            return _waiting.index(job_id) + 1
        except ValueError:
            return None


# yt-dlp format IDs (e.g. "137", "hls-1080p", "dash-video=1234"). yt-dlp
# itself replaces format-spec syntax (/ + , [ ] ( ) whitespace) in IDs, so
# rejecting those keeps a client from passing a custom format spec.
FORMAT_ID_RE = re.compile(r"[\w.=:-]+")


def _validate_url(url):
    """Return the stripped URL if it is an http(s) URL with a host, else None.

    The URL is passed to yt-dlp as a command-line argument, so anything else
    (in particular a value starting with "-") must be rejected before it can
    be parsed as a yt-dlp option.
    """
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


def _request_data():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def parse_ytdlp_json(stdout):
    """Parse yt-dlp JSON output.

    With ``-j`` yt-dlp prints one JSON object per line. Some extractors
    emit multiple videos even with ``--no-playlist``, so stdout contains
    several objects and a plain ``json.loads`` raises "Extra data".
    Return the first valid object.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        return json.loads(line)
    raise ValueError("yt-dlp returned no data")


def _job_files(job_id):
    return glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))


def _remove_job_files(job_id):
    for f in _job_files(job_id):
        try:
            os.remove(f)
        except OSError:
            pass


def _error_line(tail):
    """Most relevant line to show the user: the last ERROR line, else the last line."""
    for line in reversed(tail):
        if line.startswith("ERROR:"):
            return line
    return tail[-1] if tail else ""


def _log_failure(job_id, returncode, tail, note):
    """Log yt-dlp's last output lines; the UI only shows the final one."""
    print(f"[reclip] job {job_id}: yt-dlp exited {returncode} ({note})",
          file=sys.stderr, flush=True)
    for line in tail:
        print(f"[reclip] job {job_id}:   {line}", file=sys.stderr, flush=True)


def _salvage_live(job_id, format_choice):
    """Build a proper file from what a stopped live recording left behind.

    Stopping a live recording interrupts yt-dlp before its post-processing
    runs, so it leaves either an MPEG-TS stream named ``<job_id>.mp4`` (the
    ffmpeg live downloader) or separate ``.part`` streams (--live-from-start),
    without the merge / mp4 fixup / mp3 conversion. Remux with ffmpeg.
    Returns the output path, or None if there was nothing usable.
    """
    final = os.path.join(DOWNLOAD_DIR, f"{job_id}.mp4")
    if os.path.exists(final) and os.path.getsize(final) > 0:
        inputs = [final]
    else:
        inputs = [
            f for f in _job_files(job_id)
            if os.path.getsize(f) > 0 and not f.endswith((".ytdl", ".json"))
        ]
    if not inputs:
        return None
    audio = format_choice == "audio"
    out = os.path.join(DOWNLOAD_DIR, f"{job_id}.live.{'mp3' if audio else 'mp4'}")
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for f in inputs:
        cmd += ["-i", f]
    if audio:
        cmd += ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]
    else:
        for i in range(len(inputs)):
            cmd += ["-map", str(i)]
        cmd += ["-c", "copy", "-movflags", "+faststart"]
    cmd.append(out)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
        return None
    return out


def _stop_live(job, proc):
    """Ask a live recording to stop; _run_download then finalizes the file.

    SIGINT (not SIGKILL) lets yt-dlp tell ffmpeg to quit cleanly, so the
    recorded file is playable. If yt-dlp hangs on shutdown it is killed after
    30 s, and the .part files it left are remuxed instead. Stopping twice is a
    no-op: a second SIGINT would make yt-dlp abort instead of finishing.
    """
    if job.get("stopping"):
        return
    job["stopping"] = True
    proc.send_signal(signal.SIGINT)
    t = threading.Timer(30, lambda: proc.poll() is None and proc.kill())
    t.daemon = True
    t.start()


def run_download(job_id, url, format_choice, format_id, live=False, from_start=False, height=None):
    if live:
        _run_download(job_id, url, format_choice, format_id, live, from_start, height)
        return
    _acquire_slot(job_id)
    try:
        jobs[job_id]["status"] = "downloading"
        _run_download(job_id, url, format_choice, format_id, live, from_start, height)
    finally:
        _release_slot(job_id)


def _run_download(job_id, url, format_choice, format_id, live=False, from_start=False, height=None):
    job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    cmd = [
        "yt-dlp", "--no-playlist", "--newline",
        "--progress-template",
        "download:PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        "-o", out_template,
    ]

    if live and from_start:
        cmd.append("--live-from-start")

    if format_choice == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
    elif live and height:
        # Live format IDs differ between the HLS (from now) and DASH
        # (--live-from-start) manifests, and HLS live formats are muxed, so
        # select by height rather than by the format_id /api/info returned.
        h = int(height)
        cmd += ["-f", f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b",
                "--merge-output-format", "mp4"]
    elif format_id:
        cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    # "--" ends option parsing, so the URL can never be read as an option.
    cmd += ["--", url]

    # Live progress fields, polled by /api/status.
    job["progress"] = ""
    job["speed"] = ""
    job["eta"] = ""

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
        return

    # yt-dlp emits one PROGRESS line per update (see --progress-template).
    # Everything else is kept as a short tail for error reporting, replacing
    # the old subprocess.run stderr capture.
    tail = []
    timed_out = {"flag": False}

    def _kill():
        timed_out["flag"] = True
        proc.kill()

    job["proc"] = proc
    job["started"] = time.time()

    def _auto_stop():
        if proc.poll() is None and not job.get("stopping"):
            job["auto_stopped"] = True  # only if this timer is what stops it
            _stop_live(job, proc)

    # Downloads are killed at the time limit; live recordings are stopped
    # (and kept) at the maximum recording length. 0 disables either limit.
    if live:
        timer = threading.Timer(MAX_LIVE_DURATION, _auto_stop) if MAX_LIVE_DURATION else None
    else:
        timer = threading.Timer(DOWNLOAD_TIMEOUT, _kill) if DOWNLOAD_TIMEOUT else None
    if timer:
        timer.daemon = True
        timer.start()
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            if line.startswith("PROGRESS|"):
                parts = line.split("|")
                if len(parts) >= 4:
                    job["progress"] = parts[1].strip()
                    job["speed"] = parts[2].strip()
                    job["eta"] = parts[3].strip()
            elif line.strip():
                tail.append(line.strip())
                del tail[:-30]
        proc.wait()
    finally:
        if timer:
            timer.cancel()
        job.pop("proc", None)

    if timed_out["flag"]:
        _remove_job_files(job_id)
        job["status"] = "error"
        job["error"] = f"Download timed out ({DOWNLOAD_TIMEOUT}s limit)"
        return

    salvaged = None
    if job.get("stopping"):
        # User stopped a live recording; yt-dlp's exit code is meaningless
        # here. Unless it already produced the final mp3, remux what it left.
        if not (format_choice == "audio"
                and os.path.exists(os.path.join(DOWNLOAD_DIR, f"{job_id}.mp3"))):
            job["status"] = "finalizing"
            salvaged = _salvage_live(job_id, format_choice)
            if not salvaged:
                # Keep whatever is on disk so it can be recovered by hand.
                _log_failure(job_id, proc.returncode, tail, "stop: remux failed, files kept")
                job["status"] = "error"
                job["error"] = "Recording stopped but could not be finalized (files kept on server)"
                return
    elif proc.returncode != 0:
        # yt-dlp can exit non-zero even after writing the final file (e.g. a
        # live stream ending with missing fragments). Never throw away a
        # finished file, or a live recording, just because of the exit code.
        ext = "mp3" if format_choice == "audio" else "mp4"
        final = os.path.join(DOWNLOAD_DIR, f"{job_id}.{ext}")
        has_final = os.path.exists(final) and os.path.getsize(final) > 0
        if live:
            job["status"] = "finalizing"
            salvaged = _salvage_live(job_id, format_choice)
            if not salvaged and not has_final:
                _log_failure(job_id, proc.returncode, tail, "live: remux failed, files kept")
                job["status"] = "error"
                job["error"] = _error_line(tail) or "Recording failed (files kept on server)"
                return
            _log_failure(job_id, proc.returncode, tail, "live: recovered output")
        elif has_final:
            _log_failure(job_id, proc.returncode, tail, "final file present, treating as success")
        else:
            _log_failure(job_id, proc.returncode, tail, "download failed")
            _remove_job_files(job_id)
            job["status"] = "error"
            job["error"] = _error_line(tail) or "Download failed"
            return

    try:
        files = _job_files(job_id)
        if not files:
            job["status"] = "error"
            job["error"] = "Download completed but no file was found"
            return

        exact = os.path.join(DOWNLOAD_DIR, f"{job_id}.{'mp3' if format_choice == 'audio' else 'mp4'}")
        if salvaged:
            chosen = salvaged
        elif exact in files:
            chosen = exact
        elif format_choice == "audio":
            target = [f for f in files if f.endswith(".mp3")]
            chosen = target[0] if target else files[0]
        else:
            target = [f for f in files if f.endswith(".mp4")]
            chosen = target[0] if target else files[0]

        for f in files:
            if f != chosen:
                try:
                    os.remove(f)
                except OSError:
                    pass

        job["status"] = "done"
        job["file"] = chosen
        ext = os.path.splitext(chosen)[1]
        title = job.get("title", "").strip()
        # Sanitize title for filename
        if title:
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|' and c.isprintable()).strip()[:100].strip()
            job["filename"] = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)
        else:
            job["filename"] = os.path.basename(chosen)
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)


@app.route("/")
def index():
    return render_template("index.html", version=APP_VERSION)


@app.route("/api/info", methods=["POST"])
def get_info():
    url = _validate_url(_request_data().get("url"))
    if not url:
        return jsonify({"error": "A valid http(s) URL is required"}), 400

    cmd = ["yt-dlp", "--no-playlist", "-j", "--", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = parse_ytdlp_json(result.stdout)

        # Build quality options — keep best format per resolution
        best_by_height = {}
        for f in info.get("formats", []):
            height = f.get("height")
            if height and f.get("vcodec", "none") != "none":
                tbr = f.get("tbr") or 0
                if height not in best_by_height or tbr > (best_by_height[height].get("tbr") or 0):
                    best_by_height[height] = f

        formats = []
        for height, f in best_by_height.items():
            formats.append({
                "id": f["format_id"],
                "label": f"{height}p",
                "height": height,
            })
        formats.sort(key=lambda x: x["height"], reverse=True)

        return jsonify({
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
            "is_live": bool(info.get("is_live")) or info.get("live_status") == "is_live",
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    url = _validate_url(_request_data().get("url"))
    if not url:
        return jsonify({"error": "A valid http(s) URL is required"}), 400

    cmd = ["yt-dlp", "--flat-playlist", "-J", "--", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        # Some extractors give bare IDs instead of URLs; /api/info would reject them.
        urls = [u for u in (_validate_url(e.get("url")) for e in entries) if u]
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = _request_data()
    url = _validate_url(data.get("url"))
    format_choice = data.get("format", "video")
    format_id = data.get("format_id") or None
    title = data.get("title", "")
    if not isinstance(title, str):
        title = ""
    live = bool(data.get("live"))
    from_start = bool(data.get("from_start"))
    height = data.get("height")
    if height is not None:
        try:
            height = int(height)
        except (TypeError, ValueError, OverflowError):
            height = None

    if not url:
        return jsonify({"error": "A valid http(s) URL is required"}), 400
    if format_choice not in ("video", "audio"):
        return jsonify({"error": "format must be 'video' or 'audio'"}), 400
    if format_id is not None and not (isinstance(format_id, str) and FORMAT_ID_RE.fullmatch(format_id)):
        return jsonify({"error": "Invalid format_id"}), 400

    job_id = uuid.uuid4().hex[:10]
    jobs[job_id] = {
        "status": "downloading" if live else "queued",
        "url": url, "title": title, "live": live,
    }

    thread = threading.Thread(
        target=run_download,
        args=(job_id, url, format_choice, format_id),
        kwargs={"live": live, "from_start": from_start, "height": height},
    )
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    resp = {
        "status": job["status"],
        "error": job.get("error"),
        "filename": job.get("filename"),
        "progress": job.get("progress", ""),
        "speed": job.get("speed", ""),
        "eta": job.get("eta", ""),
        "live": job.get("live", False),
        "stopping": job.get("stopping", False),
        "auto_stopped": job.get("auto_stopped", False),
    }
    if job["status"] == "queued":
        resp["queue_position"] = _queue_position(job_id)
    if job.get("live") and job["status"] == "downloading":
        # A live stream has no total size, so report elapsed time and bytes
        # on disk instead of a percentage.
        size = 0
        for f in _job_files(job_id):
            try:
                size += os.path.getsize(f)
            except OSError:
                pass
        resp["elapsed"] = int(time.time() - job.get("started", time.time()))
        resp["bytes"] = size
    return jsonify(resp)


@app.route("/api/slots")
def slots():
    with _slots:
        active, queued = len(_active), len(_waiting)
    live = sum(1 for j in list(jobs.values())
               if j.get("live") and j.get("status") in ("downloading", "finalizing"))
    return jsonify({"max": MAX_DOWNLOADS, "active": active, "queued": queued, "live": live})


@app.route("/api/stop/<job_id>", methods=["POST"])
def stop_recording(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if not job.get("live"):
        return jsonify({"error": "Only live recordings can be stopped"}), 400
    proc = job.get("proc")
    if not proc or proc.poll() is not None:
        return jsonify({"error": "Recording is not running"}), 400
    _stop_live(job, proc)
    return jsonify({"ok": True})


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"error": "File not ready"}), 404
    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


@app.route("/health")
def health():
    """Liveness/readiness for Docker and monitors: 200 if downloads can work, else 503."""
    problems = [f"{tool} not found" for tool in ("yt-dlp", "ffmpeg") if not shutil.which(tool)]
    if not os.access(DOWNLOAD_DIR, os.W_OK | os.X_OK):
        problems.append("download folder not writable")
    if problems:
        return jsonify({"status": "error", "version": APP_VERSION, "problems": problems}), 503
    return jsonify({"status": "ok", "version": APP_VERSION})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)

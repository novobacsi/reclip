import os
import sys
import uuid
import glob
import json
import subprocess
import threading
from flask import Flask, request, jsonify, send_file, render_template

app = Flask(__name__)
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}

# Server-wide cap on concurrent downloads, shared by all users.
# Extra jobs wait in FIFO order in the "queued" state.
MAX_DOWNLOADS = max(1, int(os.environ.get("RECLIP_MAX_DOWNLOADS", "4")))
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


def run_download(job_id, url, format_choice, format_id):
    _acquire_slot(job_id)
    try:
        jobs[job_id]["status"] = "downloading"
        _run_download(job_id, url, format_choice, format_id)
    finally:
        _release_slot(job_id)


def _run_download(job_id, url, format_choice, format_id):
    job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    cmd = [
        "yt-dlp", "--no-playlist", "--newline",
        "--progress-template",
        "download:PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        "-o", out_template,
    ]

    if format_choice == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
    elif format_id:
        cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd.append(url)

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

    timer = threading.Timer(300, _kill)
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
        timer.cancel()

    if timed_out["flag"]:
        _remove_job_files(job_id)
        job["status"] = "error"
        job["error"] = "Download timed out (5 min limit)"
        return

    if proc.returncode != 0:
        # yt-dlp can exit non-zero even after writing the final file. Never
        # throw away a finished file just because of the exit code.
        ext = "mp3" if format_choice == "audio" else "mp4"
        final = os.path.join(DOWNLOAD_DIR, f"{job_id}.{ext}")
        has_final = os.path.exists(final) and os.path.getsize(final) > 0
        if has_final:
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
        if exact in files:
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
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:100].strip()
            job["filename"] = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)
        else:
            job["filename"] = os.path.basename(chosen)
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = ["yt-dlp", "--no-playlist", "-j", url]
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
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = ["yt-dlp", "--flat-playlist", "-J", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        urls = [entry.get("url") for entry in entries if entry.get("url")]
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.json
    url = data.get("url", "").strip()
    format_choice = data.get("format", "video")
    format_id = data.get("format_id")
    title = data.get("title", "")

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = uuid.uuid4().hex[:10]
    jobs[job_id] = {"status": "queued", "url": url, "title": title}

    thread = threading.Thread(target=run_download, args=(job_id, url, format_choice, format_id))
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
    }
    if job["status"] == "queued":
        resp["queue_position"] = _queue_position(job_id)
    return jsonify(resp)


@app.route("/api/slots")
def slots():
    with _slots:
        active, queued = len(_active), len(_waiting)
    return jsonify({"max": MAX_DOWNLOADS, "active": active, "queued": queued})


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"error": "File not ready"}), 404
    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)

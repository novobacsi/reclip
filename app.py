import os
import sys
import atexit
import time
import uuid
import signal
import glob
import json
import math
import re
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import contextmanager
import threading
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file, render_template

app = Flask(__name__)
# Request bodies are small JSON, except a cookies.txt upload (max 1 MiB).
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

DATA_DIR = os.environ.get("RECLIP_DATA_DIR") or os.path.join(os.path.dirname(__file__), "data")
os.makedirs(DATA_DIR, exist_ok=True)

# In-memory state of every known job (progress, process handle, ...). The
# SQLite history below is the persistent copy, written when a job starts and
# when it finishes, so finished files stay reachable across restarts.
jobs = {}

_db_lock = threading.Lock()
_db = sqlite3.connect(os.path.join(DATA_DIR, "reclip.db"),
                      check_same_thread=False, isolation_level=None)
_db.row_factory = sqlite3.Row
_db.execute("""
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        format TEXT NOT NULL,
        live INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,          -- running, done, error
        error TEXT,
        file TEXT,                     -- file name inside DOWNLOAD_DIR
        filename TEXT,
        size INTEGER,
        auto_stopped INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        finished_at REAL
    )""")


def _db_execute(sql, params=()):
    with _db_lock:
        return _db.execute(sql, params).fetchall()


def _db_insert(job_id, job):
    _db_execute(
        "INSERT INTO jobs (id, url, title, format, live, status, created_at)"
        " VALUES (?, ?, ?, ?, ?, 'running', ?)",
        (job_id, job["url"], job["title"], job["format"], int(job["live"]), job["created_at"]))


def _db_finish(job_id, job):
    size = None
    if job["status"] == "done":
        try:
            size = os.path.getsize(job["file"])
        except OSError:
            pass
    job["finished_at"] = time.time()  # lets the cleanup forget old jobs in memory
    # Only the name is stored, so moving the install doesn't orphan the history.
    file = os.path.basename(job["file"]) if job.get("file") else None
    _db_execute(
        "UPDATE jobs SET status = ?, error = ?, file = ?, filename = ?, size = ?,"
        " auto_stopped = ?, finished_at = ? WHERE id = ?",
        (job["status"], job.get("error"), file, job.get("filename"), size,
         int(job.get("auto_stopped", False)), job["finished_at"], job_id))


def _read_version():
    """Version from the VERSION file next to app.py, or "0.0.0-dev" if it's missing."""
    try:
        with open(os.path.join(os.path.dirname(__file__), "VERSION")) as f:
            return f.read().strip() or "0.0.0-dev"
    except OSError:
        return "0.0.0-dev"


APP_VERSION = _read_version()

# Server-wide cap on concurrent downloads and live recordings, shared by all
# users. Extra downloads wait in FIFO order in the "queued" state; a live
# recording can't wait (the stream moves on), so it is refused instead.
MAX_DOWNLOADS = max(1, int(os.environ.get("RECLIP_MAX_DOWNLOADS", "4")))
# Per-download time limit in seconds; 0 disables it. Live recordings never time out.
DOWNLOAD_TIMEOUT = max(0, int(os.environ.get("RECLIP_TIMEOUT", "300")))
# Maximum length of a live recording in seconds (default 8 h); 0 disables it.
MAX_LIVE_DURATION = max(0, int(os.environ.get("RECLIP_MAX_LIVE_DURATION", "28800")))
# How long finished files are kept, in hours (decimals allowed); 0 keeps them forever.
RETENTION_HOURS = float(os.environ.get("RECLIP_RETENTION_HOURS", "24"))
if not math.isfinite(RETENTION_HOURS) or RETENTION_HOURS < 0:
    RETENTION_HOURS = 0.0
CLEANUP_INTERVAL = 600  # seconds between cleanup passes


def _host_name(host):
    """Host without port or trailing dot: "Example.com.:8899" -> "example.com", "[::1]:80" -> "[::1]"."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[:host.find("]") + 1]
    if host.count(":") >= 2:  # a bare IPv6 address (allowlist entries only)
        return f"[{host}]"
    return host.split(":", 1)[0].rstrip(".")


# Optional Host allowlist against DNS rebinding: a malicious site that rebinds
# its name to this server's address still sends its own name as Host.
# Loopback names are always allowed (Docker's health check uses them).
ALLOWED_HOSTS = {_host_name(h) for h in os.environ.get("RECLIP_ALLOWED_HOSTS", "").split(",")
                 if h.strip()}
ALLOWED_HOSTS |= {"localhost", "127.0.0.1", "[::1]"} if ALLOWED_HOSTS else set()
ORPHAN_AGE = 3600       # files with no history entry are removed once this old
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
        # Wake the next waiter too: if two slots freed up at once it may have
        # checked (and gone back to sleep) before this one moved out of the way.
        _slots.notify_all()


def _try_acquire_slot(job_id):
    """Take a slot only if one is free right now and nobody is waiting (live recordings)."""
    with _slots:
        if _waiting or len(_active) >= MAX_DOWNLOADS:
            return False
        _active.add(job_id)
        return True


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
# Job IDs are generated by start_download (10 hex chars). Anything else must
# never reach _job_files, which globs "<job_id>.*" in the downloads folder.
JOB_ID_RE = re.compile(r"[0-9a-f]{10}")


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


COOKIES_FILE = os.path.join(DATA_DIR, "cookies.txt")
COOKIES_MAX_BYTES = 1024 * 1024
COOKIES_HEADER = "# Netscape HTTP Cookie File"  # yt-dlp refuses files without it
COOKIES_HEADER_RE = re.compile(r"#( Netscape)? HTTP Cookie File")  # what yt-dlp checks
# Per-call copies live here, not in /tmp, so copies left by a crash are wiped at startup.
COOKIES_TMP_DIR = os.path.join(DATA_DIR, ".cookies-tmp")
shutil.rmtree(COOKIES_TMP_DIR, ignore_errors=True)
os.makedirs(COOKIES_TMP_DIR, mode=0o700, exist_ok=True)
for _f in glob.glob(os.path.join(DATA_DIR, ".cookies-*.txt")):  # from a crash mid-upload
    try:
        os.remove(_f)
    except OSError:
        pass


def _parse_cookies(text):
    """Normalize a Netscape cookies.txt. Returns (text, domains), or None if invalid.

    Lines are "domain, subdomains flag, path, secure, expiry, name, value",
    tab-separated; "#HttpOnly_" marks an HttpOnly cookie, other "#" lines are
    comments. Anything yt-dlp would reject must be rejected (or fixed) here:
    yt-dlp prints rejected lines, values included, into its error output.
    """
    domains, out = set(), []
    for line in text.splitlines():
        prefix = ""
        if line.startswith("#HttpOnly_"):
            prefix, line = "#HttpOnly_", line[len("#HttpOnly_"):]
        elif not line.strip() or line.startswith("#"):
            out.append(line)
            continue
        fields = line.split("\t")
        if len(fields) != 7 or not fields[0]:
            return None
        fields[1] = "TRUE" if fields[0].startswith(".") else "FALSE"  # must match the dot
        fields[3] = fields[3].upper()
        if fields[3] not in ("TRUE", "FALSE") or not re.fullmatch(r"[0-9]*(\.[0-9]+)?", fields[4]):
            return None
        fields[4] = fields[4].split(".")[0]  # some exporters write fractional seconds
        domains.add(fields[0].lstrip("."))
        out.append(prefix + "\t".join(fields))
    if not domains:
        return None
    text = "\n".join(out) + "\n"
    if not COOKIES_HEADER_RE.match(text):
        text = COOKIES_HEADER + "\n" + text
    return text, sorted(domains)


def _redact_cookies(line, active):
    """Hide yt-dlp output about the cookies file when one was passed: it can quote values.

    Without --cookies there is nothing to leak, and yt-dlp's own "use --cookies"
    hints on sign-in errors stay visible.
    """
    if active and "cookie" in line.lower():
        prefix = "ERROR: " if line.startswith("ERROR:") else ""
        return prefix + ("Sign-in failed or the stored cookies could not be used;"
                         " they may have expired, re-export them under Advanced")
    return line


@contextmanager
def _cookies_args():
    """yt-dlp arguments for the stored cookies (none if there are none).

    Each call gets its own temporary copy: yt-dlp writes the cookie jar back
    when it exits, and concurrent jobs must not race on one file.
    """
    try:
        with open(COOKIES_FILE, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        data = None
    if data is None:
        yield []
        return
    fd, path = tempfile.mkstemp(dir=COOKIES_TMP_DIR, suffix=".txt")  # mode 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        yield ["--cookies", path]
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# Inline script/handlers are used throughout index.html, hence 'unsafe-inline';
# the rest still limits what injected content could load, embed or contact.
CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src https://fonts.gstatic.com",
    "img-src 'self' data: http: https:",  # video thumbnails come from many CDNs
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


@app.errorhandler(413)
def _too_large(e):
    return jsonify({"error": "Request too large"}), 413


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


@app.before_request
def _check_host():
    if ALLOWED_HOSTS and _host_name(request.host) not in ALLOWED_HOSTS:
        return jsonify({"error": "Host not allowed"}), 400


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
    if not JOB_ID_RE.fullmatch(job_id):
        return []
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
            and ".live." not in os.path.basename(f)  # output of an earlier, interrupted salvage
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


def _download_name(title, path):
    """HTTP download name: the sanitized title plus the file's extension."""
    ext = os.path.splitext(path)[1]
    safe = "".join(c for c in (title or "").strip()
                   if c not in r'\/:*?"<>|' and c.isprintable()).strip()[:100].strip()
    return f"{safe}{ext}" if safe else os.path.basename(path)


def _kill_tree(proc, sig=signal.SIGKILL):
    """Signal yt-dlp and everything it started (ffmpeg): each job runs in its
    own process group (start_new_session), so killing yt-dlp alone would leave
    ffmpeg running and writing.

    Works even after yt-dlp itself exited while ffmpeg lives on: the group id
    stays reserved as long as any member is alive. Once group_done is set
    (the output pipe closed, so every process that held it is gone) the id
    could be reused, so then nothing is sent.
    """
    if proc.group_done:
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


@atexit.register
def _kill_running_jobs():
    """On a normal shutdown (Ctrl-C, gunicorn stop) don't leave downloads running:
    in their own process groups they no longer get the terminal's signals.
    Interrupted live recordings are finalized at the next start."""
    for job in list(jobs.values()):
        proc = job.get("proc")
        if proc:
            _kill_tree(proc, signal.SIGTERM)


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
    t = threading.Timer(30, lambda: _kill_tree(proc))
    t.daemon = True
    t.start()


def run_download(job_id, url, format_choice, format_id, live=False, from_start=False, height=None):
    job = jobs[job_id]
    try:
        if not live:
            _acquire_slot(job_id)  # live recordings got theirs in start_download
        try:
            job["status"] = "downloading"
            with _cookies_args() as cookies:
                _run_download(job_id, url, format_choice, format_id, live, from_start, height, cookies)
        finally:
            _release_slot(job_id)
    finally:
        # Every outcome ends up here, so this is the one place that records it.
        if job["status"] not in ("done", "error"):
            job["status"] = "error"
            job["error"] = "Internal error"
        _db_finish(job_id, job)


def _run_download(job_id, url, format_choice, format_id, live=False, from_start=False, height=None,
                  cookies=()):
    job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    cmd = [
        "yt-dlp", "--no-playlist", "--newline",
        "--progress-template",
        "download:PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        "-o", out_template, *cookies,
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
            start_new_session=True,  # own process group, see _kill_tree
        )
        # True once the output pipe closed: yt-dlp and every process that
        # shared its output are gone. Used instead of poll(), see _kill_tree.
        proc.group_done = False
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
        _kill_tree(proc)

    job["proc"] = proc
    job["started"] = time.time()

    def _auto_stop():
        if not proc.group_done and not job.get("stopping"):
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
                tail.append(_redact_cookies(line.strip(), bool(cookies)))
                del tail[:-30]
        proc.wait()
        proc.group_done = True
    except BaseException:
        # Don't leave yt-dlp/ffmpeg running unmonitored if reading failed.
        _kill_tree(proc)
        proc.wait()
        proc.group_done = True
        raise
    finally:
        if timer:
            timer.cancel()
        job.pop("proc", None)

    # Only a real kill counts: if yt-dlp finished just as the timer fired, keep the file.
    if timed_out["flag"] and proc.returncode != 0:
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
        job["filename"] = _download_name(job.get("title"), chosen)
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)


@app.route("/")
def index():
    return render_template("index.html", version=APP_VERSION,
                           retention_hours=f"{RETENTION_HOURS:g}" if RETENTION_HOURS else None)


@app.route("/api/info", methods=["POST"])
def get_info():
    url = _validate_url(_request_data().get("url"))
    if not url:
        return jsonify({"error": "A valid http(s) URL is required"}), 400

    try:
        with _cookies_args() as cookies:
            cmd = ["yt-dlp", "--no-playlist", "-j", *cookies, "--", url]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            used_cookies = bool(cookies)
        if result.returncode != 0:
            return jsonify({"error": _redact_cookies(result.stderr.strip().split("\n")[-1], used_cookies)}), 400

        info = parse_ytdlp_json(result.stdout)

        # Build quality options — keep best format per resolution
        best_by_height = {}
        for f in info.get("formats", []):
            height = f.get("height")
            # These values come from the site and end up in the page: only offer
            # formats /api/download would accept.
            if not (isinstance(height, (int, float)) and height > 0
                    and isinstance(f.get("format_id"), str) and FORMAT_ID_RE.fullmatch(f["format_id"])
                    and f.get("vcodec", "none") != "none"):
                continue
            height = int(height)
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
            "thumbnail": _validate_url(info.get("thumbnail")) or "",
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

    try:
        with _cookies_args() as cookies:
            cmd = ["yt-dlp", "--flat-playlist", "-J", *cookies, "--", url]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            used_cookies = bool(cookies)
        if result.returncode != 0:
            return jsonify({"error": _redact_cookies(result.stderr.strip().split("\n")[-1], used_cookies)}), 400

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
    if live and not _try_acquire_slot(job_id):
        return jsonify({"error": "Server busy: all download slots are in use. Try again later."}), 503
    job = {
        "status": "downloading" if live else "queued",
        "url": url, "title": title, "live": live,
        "format": format_choice, "created_at": time.time(),
    }
    try:
        _db_insert(job_id, job)  # first, so a DB failure leaves no half-registered job
        jobs[job_id] = job
        thread = threading.Thread(
            target=run_download,
            args=(job_id, url, format_choice, format_id),
            kwargs={"live": live, "from_start": from_start, "height": height},
        )
        thread.daemon = True
        thread.start()
    except BaseException:
        # run_download never ran, so nothing else would give the slot back.
        _release_slot(job_id)
        raise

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


def _cookies_status():
    try:
        with open(COOKIES_FILE, encoding="utf-8", errors="replace") as f:
            parsed = _parse_cookies(f.read())
        domains = parsed[1] if parsed else []
        updated = os.path.getmtime(COOKIES_FILE)
    except FileNotFoundError:
        return {"present": False, "domains": [], "updated_at": None}
    return {"present": True, "domains": domains, "updated_at": updated}


@app.route("/api/cookies", methods=["GET"])
def get_cookies():
    # Never return the cookies themselves: anyone who can reach the page could read them.
    return jsonify(_cookies_status())


@app.route("/api/cookies", methods=["PUT"])
def put_cookies():
    raw = request.stream.read(COOKIES_MAX_BYTES + 1)  # bounded, even for chunked bodies
    if len(raw) > COOKIES_MAX_BYTES:
        return jsonify({"error": "Cookies file is too large (max 1 MiB)"}), 413
    text = raw.decode("utf-8-sig", errors="replace")
    parsed = None if "\0" in text else _parse_cookies(text)
    if not parsed:
        return jsonify({"error": "Not a valid cookies.txt file (Netscape format, tab-separated)"}), 400
    # Write to a private temp file, then rename, so a reader never sees half a file.
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".cookies-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(parsed[0])
        os.replace(tmp, COOKIES_FILE)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return jsonify(_cookies_status())


@app.route("/api/cookies", methods=["DELETE"])
def delete_cookies():
    try:
        os.remove(COOKIES_FILE)
    except FileNotFoundError:
        pass
    return jsonify(_cookies_status())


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
    # Not proc.poll(): yt-dlp may have exited while its ffmpeg keeps recording.
    if not proc or proc.group_done:
        return jsonify({"error": "Recording is not running"}), 400
    _stop_live(job, proc)
    return jsonify({"ok": True})


def _history_entry(row):
    return {
        "id": row["id"],
        "url": row["url"],
        "title": row["title"],
        "format": row["format"],
        "live": bool(row["live"]),
        "status": row["status"],
        "error": row["error"],
        "filename": row["filename"],
        "size": row["size"],
        "auto_stopped": bool(row["auto_stopped"]),
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
        "file_available": bool(row["file"]) and os.path.exists(os.path.join(DOWNLOAD_DIR, row["file"])),
    }


@app.route("/api/history")
def history():
    try:
        limit = min(500, max(1, int(request.args.get("limit", 50))))
    except ValueError:
        limit = 50
    rows = _db_execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))
    return jsonify({"items": [_history_entry(r) for r in rows]})


@app.route("/api/history/<job_id>", methods=["DELETE"])
def delete_history(job_id):
    rows = _db_execute("SELECT status FROM jobs WHERE id = ?", (job_id,)) \
        if JOB_ID_RE.fullmatch(job_id) else []
    if not rows:
        return jsonify({"error": "Job not found"}), 404
    job = jobs.get(job_id)
    # "running" in the DB also covers a recording being finalized after a restart.
    if rows[0]["status"] == "running" or (job and job["status"] not in ("done", "error")):
        return jsonify({"error": "Job is still running"}), 409
    _remove_job_files(job_id)
    _db_execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    jobs.pop(job_id, None)
    return jsonify({"ok": True})


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if job and job["status"] == "done":
        try:
            return send_file(job["file"], as_attachment=True, download_name=job["filename"])
        except FileNotFoundError:
            pass  # removed by cleanup or DELETE while this request was on its way
    elif job or not JOB_ID_RE.fullmatch(job_id) or \
            not _db_execute("SELECT 1 FROM jobs WHERE id = ? AND status = 'done'", (job_id,)):
        return jsonify({"error": "File not ready"}), 404
    return jsonify({"error": "File expired"}), 410


@app.route("/health")
def health():
    """Liveness/readiness for Docker and monitors: 200 if downloads can work, else 503."""
    problems = [f"{tool} not found" for tool in ("yt-dlp", "ffmpeg") if not shutil.which(tool)]
    if not os.access(DOWNLOAD_DIR, os.W_OK | os.X_OK):
        problems.append("download folder not writable")
    if not os.access(DATA_DIR, os.W_OK | os.X_OK):
        problems.append("data folder not writable")
    if problems:
        return jsonify({"status": "error", "version": APP_VERSION, "problems": problems}), 503
    return jsonify({"status": "ok", "version": APP_VERSION})


def _restore_history():
    """Reload finished jobs and settle the ones the last shutdown interrupted.

    Runs at import, before any request is served, so a job started after boot
    can never be mistaken for an interrupted one. Only the slow part (remuxing
    interrupted live recordings) is left to a background thread.
    """
    for row in _db_execute("SELECT * FROM jobs WHERE status = 'done'"):
        path = os.path.join(DOWNLOAD_DIR, row["file"] or "")
        if row["file"] and os.path.exists(path):
            jobs[row["id"]] = {"status": "done", "url": row["url"], "title": row["title"],
                               "live": bool(row["live"]), "format": row["format"],
                               "file": path, "filename": row["filename"],
                               "auto_stopped": bool(row["auto_stopped"]),
                               "finished_at": row["finished_at"] or time.time()}
    interrupted = _db_execute("SELECT * FROM jobs WHERE status = 'running'")
    threading.Thread(target=_settle_interrupted, args=(interrupted,), daemon=True).start()


def _settle_interrupted(rows):
    """Settle each interrupted job; one failure must not leave the rest "running"."""
    for row in rows:
        try:
            job = _settle_one(row)
        except Exception as e:
            # Files are kept: whatever went wrong, don't lose a recording.
            job = {"status": "error", "error": f"Could not settle after restart: {e}"}
        _db_finish(row["id"], job)


def _settle_one(row):
    """Interrupted downloads can't be resumed: remove their partial files.
    Interrupted live recordings are finalized from what was recorded so far;
    if that fails their raw files are kept for manual recovery.
    """
    job = {"status": "error", "error": "Interrupted by restart", "title": row["title"]}
    if not row["live"]:
        _remove_job_files(row["id"])
        return job
    salvaged = _salvage_live(row["id"], row["format"])
    if not salvaged:
        # A previous restart may have finished the remux but died before recording it.
        done = [f for f in _job_files(row["id"])
                if ".live." in os.path.basename(f) and os.path.getsize(f) > 0]
        salvaged = done[0] if done else None
    if not salvaged:
        job["error"] = "Interrupted by restart; could not be finalized (files kept on server)"
        return job
    for f in _job_files(row["id"]):
        if f != salvaged:
            try:
                os.remove(f)
            except OSError:
                pass
    job.update(status="done", error=None, file=salvaged, url=row["url"], live=True,
               format=row["format"], filename=_download_name(row["title"], salvaged))
    jobs[row["id"]] = job  # same dict: _db_finish then stamps its finished_at
    return job


def _cleanup():
    """Delete files of jobs that finished more than RETENTION_HOURS ago.

    Works from the files on disk, so it also catches raw files kept after a
    failed recording and files no history entry knows about (older than
    ORPHAN_AGE). Only ReClip's own "<job_id>.*" files are ever touched, and
    never those of a running job. History entries are kept ("file removed").
    """
    now = time.time()
    cutoff = now - RETENTION_HOURS * 3600
    for job_id, job in list(jobs.items()):
        if (job.get("finished_at") or now) < cutoff:
            jobs.pop(job_id, None)
    rows = {r["id"]: r for r in _db_execute("SELECT id, status, finished_at FROM jobs")}
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
        job_id = os.path.basename(path).split(".", 1)[0]
        job = jobs.get(job_id)
        if not JOB_ID_RE.fullmatch(job_id) or (job and job.get("finished_at") is None):
            continue  # not ours, or still running
        row = rows.get(job_id)
        try:
            if row is None:
                expired = os.path.getmtime(path) < now - ORPHAN_AGE
            else:
                expired = row["status"] != "running" and (row["finished_at"] or now) < cutoff
            if expired:
                os.remove(path)
                print(f"[reclip] cleanup: removed {os.path.basename(path)}", file=sys.stderr, flush=True)
        except OSError:
            pass
    _db_execute("UPDATE jobs SET file = NULL WHERE file IS NOT NULL AND finished_at < ?", (cutoff,))


def _cleanup_loop():
    while True:
        try:
            _cleanup()
        except Exception as e:
            print(f"[reclip] cleanup failed: {e}", file=sys.stderr, flush=True)
        time.sleep(CLEANUP_INTERVAL)


_restore_history()
if RETENTION_HOURS:
    threading.Thread(target=_cleanup_loop, daemon=True).start()


if __name__ == "__main__":
    # Exit normally on SIGTERM / terminal hang-up so _kill_running_jobs runs
    # (gunicorn installs its own handlers, so this is for the dev server only).
    for _sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(_sig) is not signal.SIG_IGN:  # keep `nohup` working
            signal.signal(_sig, lambda *_: sys.exit(0))
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)

import os
import re
import json
import time
import shutil
import sqlite3
import threading
import subprocess
import urllib.request
from urllib.parse import urlparse, parse_qs
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

BASE_DIR = os.getcwd()
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
DB_PATH = os.path.join(BASE_DIR, "turboload.db")
COOKIE_FILE = "/tmp/cookies.txt"
POT_SERVER_SCRIPT = "/opt/bgutil/server/build/main.js"
CF_YT_RELAY_URL = os.environ.get(
    "CF_YT_RELAY_URL",
    "https://yt-relay-test.shamsushaz14.workers.dev"
).rstrip("/")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

active_processes = {}
cancel_flags = {}
db_lock = threading.Lock()
pot_server_ready = False

YT_CLIENTS = ["android_vr", "tv_embedded", "mweb"]


def start_pot_server():
    global pot_server_ready
    if not os.path.exists(POT_SERVER_SCRIPT):
        return
    server_dir = os.path.dirname(os.path.dirname(POT_SERVER_SCRIPT))
    while True:
        try:
            proc = subprocess.Popen(
                ["node", POT_SERVER_SCRIPT],
                cwd=server_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            pot_server_ready = True
            proc.wait()
        except Exception:
            pass
        pot_server_ready = False
        time.sleep(5)


threading.Thread(target=start_pot_server, daemon=True).start()


def get_cookie_path():
    raw_cookies = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if raw_cookies:
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            f.write(raw_cookies)
        return COOKIE_FILE
    if os.path.exists(COOKIE_FILE):
        return COOKIE_FILE
    return None


def get_yt_args(url, client=None):
    u = (url or "").lower()
    args = []
    if "youtube.com" in u or "youtu.be" in u:
        args += ["--js-runtimes", "node"]
        if pot_server_ready:
            args += ["--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"]
        cpath = get_cookie_path()
        if cpath:
            args += ["--cookies", cpath]
        elif client:
            args += ["--extractor-args", f"youtube:player_client={client}"]
    return args


def extract_yt_id(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", url or "")
    if m:
        return m.group(1)
    qs = parse_qs(urlparse(url or "").query)
    if "v" in qs and qs["v"]:
        return qs["v"][0][:11]
    return None


def safe_filename(name):
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', "", (name or "YouTube_Video")).strip()
    return cleaned[:75] or "YouTube_Video"


def fetch_json(url, timeout=15):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "TurboLoad/1.0", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def pick_max_height(quality):
    if quality == "1080":
        return 1080
    if quality == "720":
        return 720
    if quality == "480":
        return 480
    return 1080


def run_ffmpeg_with_progress(task_id, cmd, duration, est_bytes, out_path):
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1
    )
    active_processes[task_id] = proc
    last_err = ""
    last_update = 0.0

    for raw in proc.stdout:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("out_time_us="):
            now = time.time()
            if now - last_update >= 0.7:
                last_update = now
                try:
                    us = int(line.split("=", 1)[1])
                    pct = round(min((us / 1_000_000.0) / duration * 100.0, 99.0), 1) if duration > 0 else 45.0
                    cur_bytes = os.path.getsize(out_path) if os.path.exists(out_path) else 0
                    update_task(
                        task_id,
                        status="DOWNLOADING",
                        progress=max(pct, 5.0),
                        downloaded_bytes=cur_bytes,
                        total_bytes=max(est_bytes, cur_bytes)
                    )
                except Exception:
                    pass
        elif not any(line.startswith(k) for k in ("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time", "dup_frames=", "drop_frames=", "speed=", "progress=")):
            last_err = line

    proc.wait()
    active_processes.pop(task_id, None)

    flag = cancel_flags.pop(task_id, None)
    if flag:
        return "STOPPED", flag, ""

    if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
        return "OK", "", ""
    return "FAIL", "", last_err or "Cloudflare relay merge failed"


def cf_worker_youtube_download(task_id, url, quality):
    if not CF_YT_RELAY_URL:
        return "FAIL", "", "Relay URL not configured"

    video_id = extract_yt_id(url)
    if not video_id:
        return "FAIL", "", "Invalid YouTube URL"

    max_h = pick_max_height(quality)
    update_task(task_id, status="FETCHING", title="Connecting via Cloudflare Relay...", progress=5)

    try:
        info = fetch_json(f"{CF_YT_RELAY_URL}/?id={video_id}&mode=info&maxh={max_h}", timeout=15)
    except Exception as e:
        return "FAIL", "", f"Relay error: {str(e)[:120]}"

    if not info.get("ok"):
        return "FAIL", "", info.get("reason") or info.get("status") or "Relay blocked"

    title = safe_filename(info.get("title") or f"YouTube_{video_id}")
    duration = float(info.get("duration") or 0)
    est_bytes = int(info.get("est_bytes") or 0)
    has_video = bool(info.get("has_video"))
    has_audio = bool(info.get("has_audio"))
    has_muxed = bool(info.get("has_muxed"))
    audio_is_mp4 = bool(info.get("audio_is_mp4"))

    ext = "mp3" if quality == "audio" else "mp4"
    out_path = os.path.join(DOWNLOAD_DIR, f"{title} [{video_id}].{ext}")
    update_task(task_id, status="DOWNLOADING", title=title, progress=10, total_bytes=est_bytes)

    recon = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    base_ff = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1"]

    if quality == "audio":
        cmd = base_ff + recon + [
            "-i", f"{CF_YT_RELAY_URL}/?id={video_id}&mode=audio",
            "-vn", "-c:a", "libmp3lame", "-q:a", "2", out_path
        ]
    elif has_video and has_audio:
        audio_codec = "copy" if audio_is_mp4 else "aac"
        cmd = base_ff + recon + [
            "-i", f"{CF_YT_RELAY_URL}/?id={video_id}&mode=video&maxh={max_h}"
        ] + recon + [
            "-i", f"{CF_YT_RELAY_URL}/?id={video_id}&mode=audio",
            "-c:v", "copy", "-c:a", audio_codec, "-movflags", "+faststart", out_path
        ]
    elif has_muxed:
        cmd = base_ff + recon + [
            "-i", f"{CF_YT_RELAY_URL}/?id={video_id}&mode=muxed",
            "-c", "copy", "-movflags", "+faststart", out_path
        ]
    else:
        return "FAIL", "", "No downloadable stream found"

    status, flag, err = run_ffmpeg_with_progress(task_id, cmd, duration, est_bytes, out_path)

    if status == "FAIL" and quality != "audio" and has_muxed and (has_video and has_audio):
        cmd_mux = base_ff + recon + [
            "-i", f"{CF_YT_RELAY_URL}/?id={video_id}&mode=muxed",
            "-c", "copy", "-movflags", "+faststart", out_path
        ]
        status, flag, err = run_ffmpeg_with_progress(task_id, cmd_mux, duration, est_bytes, out_path)

    if status == "OK":
        fname = os.path.basename(out_path)
        fsize = os.path.getsize(out_path)
        update_task(
            task_id,
            status="COMPLETED",
            title=title,
            filename=fname,
            filepath=out_path,
            category="AUDIO" if quality == "audio" else "VIDEO",
            progress=100,
            downloaded_bytes=fsize,
            total_bytes=fsize,
            speed=0,
            eta=0,
            error=""
        )
    return status, flag, err


def clean_error(err_line):
    msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[^:]+:\s*)?", "", (err_line or "").strip())
    return msg[:180] or "Download failed"


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock:
        conn = get_db()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                title TEXT DEFAULT 'Fetching media...',
                filename TEXT DEFAULT '',
                filepath TEXT DEFAULT '',
                platform TEXT DEFAULT 'Web',
                category TEXT DEFAULT 'VIDEO',
                quality TEXT DEFAULT 'best',
                status TEXT DEFAULT 'QUEUED',
                progress REAL DEFAULT 0,
                downloaded_bytes INTEGER DEFAULT 0,
                total_bytes INTEGER DEFAULT 0,
                speed REAL DEFAULT 0,
                eta INTEGER DEFAULT 0,
                thumbnail TEXT DEFAULT '',
                error TEXT DEFAULT '',
                created_at REAL DEFAULT 0
            )
        """)
        conn.commit()
        conn.close()


init_db()


def detect_platform(url):
    u = (url or "").lower()
    if "youtube.com" in u or "youtu.be" in u:
        return "YouTube"
    if "instagram.com" in u or "instagr.am" in u:
        return "Instagram"
    if "facebook.com" in u or "fb.watch" in u:
        return "Facebook"
    if "twitter.com" in u or "x.com" in u:
        return "X"
    if "threads.net" in u or "threads.com" in u:
        return "Threads"
    if "pinterest.com" in u or "pin.it" in u:
        return "Pinterest"
    return urlparse(url).netloc.replace("www.", "") or "Web"


def detect_category(filename, quality=""):
    if quality == "audio":
        return "AUDIO"
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv"):
        return "VIDEO"
    if ext in (".mp3", ".m4a", ".wav", ".ogg", ".flac", ".aac", ".opus"):
        return "AUDIO"
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        return "IMAGE"
    if ext in (".pdf", ".doc", ".docx", ".txt", ".xls", ".xlsx", ".ppt"):
        return "DOCUMENT"
    if ext in (".zip", ".rar", ".7z", ".tar", ".gz"):
        return "ARCHIVE"
    if ext == ".apk":
        return "APK"
    return "VIDEO"


def update_task(task_id, **kwargs):
    if not kwargs:
        return
    cols = ", ".join(f"{k}=?" for k in kwargs.keys())
    vals = list(kwargs.values()) + [task_id]
    with db_lock:
        conn = get_db()
        conn.execute(f"UPDATE downloads SET {cols} WHERE id=?", vals)
        conn.commit()
        conn.close()


def get_task(task_id):
    with db_lock:
        conn = get_db()
        row = conn.execute("SELECT * FROM downloads WHERE id=?", (task_id,)).fetchone()
        conn.close()
        return dict(row) if row else None


def attempt_ytdlp(task_id, url, quality, client=None):
    out_template = os.path.join(DOWNLOAD_DIR, "%(title).80s [%(id)s].%(ext)s")
    cmd = [
        "yt-dlp",
        "--newline",
        "--continue",
        "--no-playlist",
        "--no-warnings",
        "--progress-template",
        "download:PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s",
        "--print", "after_move:FINAL_PATH|%(filepath)s",
        "-o", out_template,
    ] + get_yt_args(url, client=client)

    if quality == "audio":
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    elif quality == "1080":
        cmd += ["-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best", "--merge-output-format", "mp4"]
    elif quality == "720":
        cmd += ["-f", "bestvideo[height<=720]+bestaudio/best[height<=720]/best", "--merge-output-format", "mp4"]
    elif quality == "480":
        cmd += ["-f", "bestvideo[height<=480]+bestaudio/best[height<=480]/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]/bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd.append(url)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1
    )
    active_processes[task_id] = proc
    final_path = ""
    last_err = ""

    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("PROG|"):
            parts = line.split("|")
            if len(parts) >= 6:
                def to_num(v):
                    try:
                        return float(v) if v not in ("NA", "None", "") else 0
                    except Exception:
                        return 0

                dl = int(to_num(parts[1]))
                tot = int(to_num(parts[2]) or to_num(parts[3]))
                spd = to_num(parts[4])
                eta = int(to_num(parts[5]))
                pct = round((dl / tot) * 100, 1) if tot > 0 else 0
                update_task(
                    task_id,
                    status="DOWNLOADING",
                    downloaded_bytes=dl,
                    total_bytes=tot,
                    speed=spd,
                    eta=eta,
                    progress=min(pct, 99.9)
                )
        elif line.startswith("FINAL_PATH|"):
            final_path = line.split("|", 1)[1].strip()
        elif "ERROR:" in line:
            last_err = line

    proc.wait()
    active_processes.pop(task_id, None)

    flag = cancel_flags.pop(task_id, None)
    if flag:
        return "STOPPED", flag, ""

    if proc.returncode == 0 and final_path and os.path.exists(final_path):
        fname = os.path.basename(final_path)
        fsize = os.path.getsize(final_path)
        cat = detect_category(fname, quality)
        title = os.path.splitext(fname)[0]
        update_task(
            task_id,
            status="COMPLETED",
            title=title,
            filename=fname,
            filepath=final_path,
            category=cat,
            progress=100,
            downloaded_bytes=fsize,
            total_bytes=fsize,
            speed=0,
            eta=0,
            error=""
        )
        return "OK", "", ""

    return "FAIL", "", last_err


def run_download(task_id):
    task = get_task(task_id)
    if not task:
        return

    url = task["url"]
    quality = task["quality"] or "best"
    platform = task["platform"] or detect_platform(url)
    cancel_flags[task_id] = None
    update_task(task_id, status="FETCHING", error="", speed=0, eta=0)

    try:
        # Use Cloudflare Worker Relay FIRST for YouTube (cookie-free)
        if platform == "YouTube" and CF_YT_RELAY_URL and not get_cookie_path():
            st, flag, cf_err = cf_worker_youtube_download(task_id, url, quality)
            if st == "OK":
                return
            if st == "STOPPED":
                if flag == "PAUSED":
                    update_task(task_id, status="PAUSED", speed=0, eta=0)
                elif flag == "CANCELLED":
                    update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled by user")
                return
            last_err = cf_err
        else:
            last_err = ""

        clients_to_try = YT_CLIENTS if platform == "YouTube" else [None]
        for client in clients_to_try:
            st, flag, err = attempt_ytdlp(task_id, url, quality, client=client)
            if st == "OK":
                return
            if st == "STOPPED":
                if flag == "PAUSED":
                    update_task(task_id, status="PAUSED", speed=0, eta=0)
                elif flag == "CANCELLED":
                    update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled by user")
                return
            last_err = err or last_err
            if "not a bot" not in (err or "").lower() and "sign in" not in (err or "").lower():
                break

        update_task(
            task_id,
            status="FAILED",
            speed=0,
            eta=0,
            error=clean_error(last_err)
        )
    except Exception as e:
        active_processes.pop(task_id, None)
        cancel_flags.pop(task_id, None)
        update_task(task_id, status="FAILED", speed=0, eta=0, error=str(e)[:180])


@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "app": "TurboLoad Cloud Engine",
        "pot_server": pot_server_ready,
        "cf_yt_relay": bool(CF_YT_RELAY_URL)
    })


@app.route("/api/dashboard", methods=["GET"])
def api_dashboard():
    with db_lock:
        conn = get_db()
        rows = [dict(r) for r in conn.execute("SELECT * FROM downloads ORDER BY id DESC LIMIT 100").fetchall()]
        conn.close()

    active = [d for d in rows if d["status"] in ("QUEUED", "FETCHING", "DOWNLOADING")]
    completed = [d for d in rows if d["status"] == "COMPLETED"]
    failed = [d for d in rows if d["status"] == "FAILED"]
    total_speed = sum(float(d.get("speed") or 0) for d in active)

    app_used = 0
    file_count = 0
    for root, _, files in os.walk(DOWNLOAD_DIR):
        for f in files:
            fp = os.path.join(root, f)
            if os.path.isfile(fp):
                app_used += os.path.getsize(fp)
                file_count += 1

    disk = shutil.disk_usage(DOWNLOAD_DIR)
    disk_pct = round((disk.used / disk.total) * 100, 1) if disk.total else 0

    categories = {}
    for d in completed:
        c = d.get("category") or "VIDEO"
        categories[c] = categories.get(c, 0) + 1

    return jsonify({
        "stats": {
            "active": len(active),
            "completed": len(completed),
            "failed": len(failed),
            "speed": total_speed
        },
        "storage": {
            "app_used": app_used,
            "file_count": file_count,
            "disk_total": disk.total,
            "disk_free": disk.free,
            "disk_percent": disk_pct,
            "download_dir": DOWNLOAD_DIR
        },
        "categories": categories,
        "downloads": rows
    })


@app.route("/api/download", methods=["POST"])
def api_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    quality = (data.get("quality") or "best").strip()
    if not url:
        return jsonify({"error": "Valid URL is required"}), 400

    platform = detect_platform(url)
    cat = "AUDIO" if quality == "audio" else "VIDEO"

    with db_lock:
        conn = get_db()
        cur = conn.execute(
            """INSERT INTO downloads (url, title, platform, category, quality, status, created_at)
               VALUES (?, ?, ?, ?, ?, 'QUEUED', ?)""",
            (url, f"{platform} Media", platform, cat, quality, time.time())
        )
        task_id = cur.lastrowid
        conn.commit()
        conn.close()

    threading.Thread(target=run_download, args=(task_id,), daemon=True).start()
    return jsonify({"ok": True, "id": task_id, "platform": platform})


@app.route("/api/file/<int:task_id>", methods=["GET"])
def api_file(task_id):
    task = get_task(task_id)
    if not task or not task.get("filepath") or not os.path.exists(task["filepath"]):
        return jsonify({"error": "File not found"}), 404
    return send_file(task["filepath"], as_attachment=True, download_name=task.get("filename") or "media.mp4")


@app.route("/api/cancel/<int:task_id>", methods=["POST"])
def api_cancel(task_id):
    cancel_flags[task_id] = "CANCELLED"
    proc = active_processes.get(task_id)
    if proc:
        proc.terminate()
    else:
        update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled")
    return jsonify({"ok": True})


@app.route("/api/pause/<int:task_id>", methods=["POST"])
def api_pause(task_id):
    cancel_flags[task_id] = "PAUSED"
    proc = active_processes.get(task_id)
    if proc:
        proc.terminate()
    update_task(task_id, status="PAUSED", speed=0, eta=0)
    return jsonify({"ok": True, "status": "PAUSED"})


@app.route("/api/resume/<int:task_id>", methods=["POST"])
def api_resume(task_id):
    task = get_task(task_id)
    if not task:
        return jsonify({"error": "Task not found"}), 404
    update_task(task_id, status="QUEUED", error="")
    threading.Thread(target=run_download, args=(task_id,), daemon=True).start()
    return jsonify({"ok": True, "status": "QUEUED"})


@app.route("/api/retry/<int:task_id>", methods=["POST"])
def api_retry(task_id):
    return api_resume(task_id)


@app.route("/api/delete/<int:task_id>", methods=["DELETE"])
def api_delete(task_id):
    del_file = request.args.get("file", "false").lower() == "true"
    task = get_task(task_id)
    if task:
        proc = active_processes.get(task_id)
        if proc:
            cancel_flags[task_id] = "CANCELLED"
            proc.terminate()
        if del_file and task.get("filepath") and os.path.exists(task["filepath"]):
            try:
                os.remove(task["filepath"])
            except Exception:
                pass
        with db_lock:
            conn = get_db()
            conn.execute("DELETE FROM downloads WHERE id=?", (task_id,))
            conn.commit()
            conn.close()
    return jsonify({"ok": True})


@app.route("/api/clear-failed", methods=["POST"])
def api_clear_failed():
    with db_lock:
        conn = get_db()
        conn.execute("DELETE FROM downloads WHERE status='FAILED'")
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/update-engine", methods=["POST"])
def api_update_engine():
    try:
        res = subprocess.run(
            ["pip", "install", "-U", "yt-dlp[default]", "bgutil-ytdlp-pot-provider"],
            capture_output=True,
            text=True,
            timeout=180
        )
        ver = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True).stdout.strip()
        if res.returncode == 0:
            return jsonify({"ok": True, "version": ver, "message": f"yt-dlp updated ({ver})"})
        return jsonify({"ok": False, "error": (res.stderr or res.stdout or "Update failed")[-200:]}), 500
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, threaded=True)

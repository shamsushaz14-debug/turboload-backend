import os
import re
import json
import time
import shutil
import sqlite3
import threading
import subprocess
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

BASE_DIR = os.getcwd()
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
DB_PATH = os.path.join(BASE_DIR, "turboload.db")
COOKIE_FILE = "/tmp/cookies.txt"
POT_SERVER_SCRIPT = "/opt/bgutil/server/build/main.js"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

active_processes = {}
cancel_flags = {}
db_lock = threading.Lock()
pot_server_ready = False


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


def get_yt_args(url):
    u = (url or "").lower()
    args = []
    if "youtube.com" in u or "youtu.be" in u:
        args += ["--js-runtimes", "node"]
        if pot_server_ready:
            args += ["--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"]
        cpath = get_cookie_path()
        if cpath:
            args += ["--cookies", cpath]
        else:
            args += ["--extractor-args", "youtube:player_client=mweb,tv_embedded,web"]
    return args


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


def run_download(task_id):
    task = get_task(task_id)
    if not task:
        return

    url = task["url"]
    quality = task["quality"] or "best"
    cancel_flags[task_id] = None
    update_task(task_id, status="FETCHING", error="", speed=0, eta=0)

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
    ] + get_yt_args(url)

    if quality == "audio":
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    elif quality == "1080":
        cmd += ["-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best", "--merge-output-format", "mp4"]
    elif quality == "720":
        cmd += ["-f", "bestvideo[height<=720]+bestaudio/best[height<=720]/best", "--merge-output-format", "mp4"]
    elif quality == "480":
        cmd += ["-f", "bestvideo[height<=480]+bestaudio/best[height<=480]/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd.append(url)

    try:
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
        if flag == "PAUSED":
            update_task(task_id, status="PAUSED", speed=0, eta=0)
            return
        if flag == "CANCELLED":
            update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled by user")
            return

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
        else:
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
        "pot_server": pot_server_ready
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


@app.route("/api/preview", methods=["POST"])
def api_preview():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "URL required"}), 400
    try:
        cmd = ["yt-dlp", "-J", "--no-playlist", "--no-warnings", "--skip-download"] + get_yt_args(url) + [url]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if res.returncode != 0 or not res.stdout.strip():
            return jsonify({"ok": False, "error": "Preview unavailable"}), 404
        info = json.loads(res.stdout)
        size = info.get("filesize") or info.get("filesize_approx") or 0
        if not size and info.get("formats"):
            sizes = [f.get("filesize") or f.get("filesize_approx") or 0 for f in info["formats"]]
            size = max(sizes) if sizes else 0
        return jsonify({
            "ok": True,
            "title": info.get("title") or "Media File",
            "thumbnail": info.get("thumbnail") or "",
            "duration": info.get("duration") or 0,
            "filesize": size,
            "platform": info.get("extractor_key") or detect_platform(url),
            "ext": info.get("ext") or "mp4"
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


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


@app.route("/api/move", methods=["POST"])
def api_move():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    folder = "".join(c for c in (data.get("folder") or "Moved") if c.isalnum() or c in (" ", "_", "-")).strip() or "Moved"
    target_dir = os.path.join(DOWNLOAD_DIR, folder)
    os.makedirs(target_dir, exist_ok=True)

    moved = 0
    for tid in ids:
        task = get_task(tid)
        if task and task.get("filepath") and os.path.exists(task["filepath"]):
            dst = os.path.join(target_dir, os.path.basename(task["filepath"]))
            if task["filepath"] != dst:
                shutil.move(task["filepath"], dst)
                update_task(tid, filepath=dst)
                moved += 1
    return jsonify({"ok": True, "moved": moved, "folder": folder})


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

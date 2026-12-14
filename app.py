import os
import re
import json
import time
import uuid
import shutil
import sqlite3
import threading
import subprocess
import urllib.request
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file, make_response
from flask_cors import CORS

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

BASE_DIR = os.getcwd()
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
THUMB_DIR = os.path.join(BASE_DIR, "thumbs")
DB_PATH = os.path.join(BASE_DIR, "turboload.db")
COOKIE_FILE = "/tmp/cookies.txt"
POT_SERVER_SCRIPT = "/opt/bgutil/server/build/main.js"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(THUMB_DIR, exist_ok=True)

active_processes = {}
cancel_flags = {}
db_lock = threading.Lock()
pot_server_ready = False

YT_CLIENTS = ["android_vr", "tv_embedded", "mweb"]
UA_CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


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


def clean_error(err_line):
    msg = re.sub(r"^(?:ERROR:\s*|\[download\]\s*Got error:\s*)+", "", (err_line or "").strip())
    msg = re.sub(r"^\[[^\]]+\]\s*[^:]+:\s*", "", msg).strip()
    if "HTTP Error 500" in msg:
        return "Source server HTTP 500 — tap ↻ retry or update yt-dlp in Settings"
    return msg[:180] or "Download failed — tap retry"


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
                uid TEXT DEFAULT '',
                url TEXT NOT NULL,
                title TEXT DEFAULT 'Fetching media...',
                filename TEXT DEFAULT '',
                filepath TEXT DEFAULT '',
                platform TEXT DEFAULT 'Web',
                category TEXT DEFAULT 'VIDEO',
                quality TEXT DEFAULT 'best',
                resolution TEXT DEFAULT '',
                status TEXT DEFAULT 'QUEUED',
                progress REAL DEFAULT 0,
                downloaded_bytes INTEGER DEFAULT 0,
                total_bytes INTEGER DEFAULT 0,
                speed REAL DEFAULT 0,
                eta INTEGER DEFAULT 0,
                thumbnail TEXT DEFAULT '',
                has_thumb INTEGER DEFAULT 0,
                error TEXT DEFAULT '',
                created_at REAL DEFAULT 0
            )
        """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(downloads)").fetchall()}
        if "resolution" not in cols:
            conn.execute("ALTER TABLE downloads ADD COLUMN resolution TEXT DEFAULT ''")
        if "uid" not in cols:
            conn.execute("ALTER TABLE downloads ADD COLUMN uid TEXT DEFAULT ''")
        if "has_thumb" not in cols:
            conn.execute("ALTER TABLE downloads ADD COLUMN has_thumb INTEGER DEFAULT 0")
        conn.execute("""
            UPDATE downloads
            SET status='FAILED', speed=0, eta=0, error='Interrupted by server restart — tap retry'
            WHERE status IN ('QUEUED', 'FETCHING', 'DOWNLOADING')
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
    if "facebook.com" in u or "fb.watch" in u or "fb.com" in u:
        return "Facebook"
    if "twitter.com" in u or "x.com" in u:
        return "X"
    if "threads.net" in u or "threads.com" in u:
        return "Threads"
    if "pinterest.com" in u or "pin.it" in u:
        return "Pinterest"
    if "reddit.com" in u or "redd.it" in u:
        return "Reddit"
    if "tiktok.com" in u:
        return "TikTok"
    if "snapchat.com" in u:
        return "Snapchat"
    if "linkedin.com" in u:
        return "LinkedIn"
    if "sharechat.com" in u:
        return "ShareChat"
    if "t.me" in u or "telegram." in u:
        return "Telegram"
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


def thumb_path_for(task_uid, task_id):
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(task_uid or "")) or f"id_{task_id}"
    return os.path.join(THUMB_DIR, f"{safe}.jpg")


def cache_thumbnail_bg(task_id, task_uid, thumb_url):
    if not thumb_url or not thumb_url.startswith("http"):
        return
    tpath = thumb_path_for(task_uid, task_id)
    try:
        req = urllib.request.Request(thumb_url, headers={"User-Agent": UA_CHROME})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read(2 * 1024 * 1024)
            if data and len(data) > 500:
                with open(tpath, "wb") as f:
                    f.write(data)
                update_task(task_id, has_thumb=1)
    except Exception:
        pass


def generate_thumb_from_video(task_id, task_uid, filepath, overwrite=True):
    """Extract a guaranteed actual 1-frame JPEG from THIS exact downloaded video."""
    if not filepath or not os.path.exists(filepath):
        return False
    tpath = thumb_path_for(task_uid, task_id)
    if not overwrite and os.path.exists(tpath) and os.path.getsize(tpath) > 600:
        return True
    try:
        res = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-ss", "00:00:00.6", "-i", filepath,
                "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4",
                tpath
            ],
            capture_output=True, text=True, timeout=15
        )
        if res.returncode == 0 and os.path.exists(tpath) and os.path.getsize(tpath) > 500:
            update_task(task_id, has_thumb=1)
            return True
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", filepath,
                "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4",
                tpath
            ],
            capture_output=True, text=True, timeout=15
        )
        ok = os.path.exists(tpath) and os.path.getsize(tpath) > 500
        if ok:
            update_task(task_id, has_thumb=1)
        return ok
    except Exception:
        return False


def probe_video_info(filepath):
    """Reliable JSON ffprobe inspection for video resolution and audio codec/profile."""
    info = {
        "has_audio": False,
        "audio_count": 0,
        "acodec": "",
        "aprofile": "",
        "channels": 0,
        "vcodec": "",
        "res_label": ""
    }
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-print_format", "json",
                "-show_streams",
                filepath
            ],
            capture_output=True, text=True, timeout=15
        )
        data = json.loads(probe.stdout or "{}")
        streams = data.get("streams") or []
        for s in streams:
            ctype = (s.get("codec_type") or "").lower()
            cname = (s.get("codec_name") or "").lower()
            if ctype == "audio":
                info["audio_count"] += 1
                if not info["has_audio"]:
                    info["has_audio"] = True
                    info["acodec"] = cname
                    info["aprofile"] = (s.get("profile") or "").lower()
                    info["channels"] = int(s.get("channels") or 0)
            elif ctype == "video" and not info["vcodec"]:
                info["vcodec"] = cname
                w = int(s.get("width") or 0)
                h = int(s.get("height") or 0)
                if w > 0 and h > 0:
                    short_side = min(w, h)
                    if short_side >= 2100:
                        info["res_label"] = f"4K ({w}x{h})"
                    elif short_side >= 1400:
                        info["res_label"] = f"2K ({w}x{h})"
                    elif short_side >= 1000:
                        info["res_label"] = f"1080p ({w}x{h})"
                    elif short_side >= 700:
                        info["res_label"] = f"720p ({w}x{h})"
                    elif short_side >= 460:
                        info["res_label"] = f"480p ({w}x{h})"
                    else:
                        info["res_label"] = f"{short_side}p ({w}x{h})"
    except Exception:
        pass
    return info


def ensure_android_audio_and_probe(filepath):
    """
    Guarantees Android/Vivo Gallery compatible MP4 + Stereo AAC-LC audio
    without exhausting Render Free Tier 512MB RAM.
    """
    if not filepath or not os.path.exists(filepath):
        return filepath, "", False
    base, ext = os.path.splitext(filepath)
    if ext.lower() not in (".mp4", ".mkv", ".webm", ".mov"):
        return filepath, "", True

    info = probe_video_info(filepath)
    has_audio = info["has_audio"]
    acodec = info["acodec"]
    aprofile = info["aprofile"]
    res_label = info["res_label"]

    is_standard_aac_lc = (
        has_audio
        and acodec == "aac"
        and info["audio_count"] == 1
        and (not aprofile or "lc" in aprofile)
        and info["channels"] <= 2
    )

    if ext.lower() == ".mp4" and is_standard_aac_lc:
        return filepath, res_label, True

    if not has_audio and ext.lower() == ".mp4":
        return filepath, res_label, False

    tmp_mp4 = base + "_fixed.mp4"
    try:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-threads", "1",
            "-i", filepath,
            "-map", "0:v:0",
        ]
        if has_audio:
            cmd += [
                "-map", "0:a:0",
                "-c:v", "copy",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "160k",
            ]
        else:
            cmd += ["-c:v", "copy"]
        cmd += ["-movflags", "+faststart", tmp_mp4]

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if res.returncode == 0 and os.path.exists(tmp_mp4) and os.path.getsize(tmp_mp4) > 1000:
            target = base + ".mp4"
            if os.path.exists(filepath) and filepath != target:
                os.remove(filepath)
            os.replace(tmp_mp4, target)
            return target, res_label, has_audio
    except Exception:
        pass

    if os.path.exists(tmp_mp4):
        try:
            os.remove(tmp_mp4)
        except Exception:
            pass
    return filepath, res_label, has_audio


def build_quality_args(quality, mode="hd"):
    """
    mode:
      - 'hd': Orientation-aware HD DASH + Audio, fallback to progressive with audio
      - 'progressive': Single muxed MP4 with audio (bypasses Facebook/Meta DASH HTTP 500)
      - 'ffmpeg': Direct FFmpeg stream downloader fallback (bypasses Python HTTP 500)
    """
    if quality == "audio":
        return ["-x", "--audio-format", "mp3", "--audio-quality", "0"]

    sort_map = {
        "best": "res,fps,vcodec:h264,acodec:aac,ext:mp4:m4a",
        "1080": "res:1080,fps,vcodec:h264,acodec:aac,ext:mp4:m4a",
        "720":  "res:720,fps,vcodec:h264,acodec:aac,ext:mp4:m4a",
        "480":  "res:480,fps,vcodec:h264,acodec:aac,ext:mp4:m4a",
        "360":  "res:360,fps,vcodec:h264,acodec:aac,ext:mp4:m4a",
    }
    sort_spec = sort_map.get(quality, sort_map["best"])

    if mode == "progressive":
        return [
            "-f", "b[acodec!=none][ext=mp4]/b[acodec!=none]/bv*+ba/b",
            "-S", sort_spec,
            "--merge-output-format", "mp4"
        ]

    if mode == "ffmpeg":
        return [
            "-f", "b[acodec!=none][ext=mp4]/b[acodec!=none]/bv*+ba/b",
            "-S", sort_spec,
            "--downloader", "ffmpeg",
            "--merge-output-format", "mp4"
        ]

    return [
        "-f", "bv*[acodec=none]+ba[vcodec=none]/bv*+ba/b[acodec!=none]/b",
        "-S", sort_spec,
        "--merge-output-format", "mp4"
    ]


def attempt_ytdlp(task_id, task_uid, url, quality, client=None, mode="hd"):
    attempt_tag = uuid.uuid4().hex[:5]
    out_template = os.path.join(DOWNLOAD_DIR, f"%(title).70s [%(id)s_{task_uid[:6]}_{attempt_tag}].%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-simulate",
        "--progress",
        "--newline",
        "--no-continue",
        "--no-part",
        "--force-ipv4",
        "--no-playlist",
        "--no-warnings",
        "--no-mtime",
        "--no-check-certificates",
        "--geo-bypass",
        "--concurrent-fragments", "1",
        "--socket-timeout", "18",
        "--retries", "4",
        "--fragment-retries", "4",
        "--retry-sleep", "http:2",
        "--print", "before_dl:META<<<%(width)sx%(height)s<<<%(thumbnail)s<<<%(title).90s",
        "--progress-template",
        "download:PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s",
        "--print", "after_move:FINAL_PATH<<<%(filepath)s",
        "-o", out_template,
    ] + get_yt_args(url, client=client) + build_quality_args(quality, mode=mode)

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
    last_output_line = ""
    last_prog_ts = 0.0
    last_activity = [time.time()]
    timed_out = [False]
    start_ts = time.time()

    def watchdog():
        while proc.poll() is None:
            now = time.time()
            if (now - last_activity[0] > 95) or (now - start_ts > 360):
                timed_out[0] = True
                try:
                    proc.terminate()
                    time.sleep(2)
                    if proc.poll() is None:
                        proc.kill()
                except Exception:
                    pass
                return
            time.sleep(3)

    threading.Thread(target=watchdog, daemon=True).start()

    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        last_activity[0] = time.time()

        if line.startswith("META<<<"):
            parts = line.split("<<<", 3)
            raw_res = parts[1].strip() if len(parts) > 1 else ""
            t_thumb = parts[2].strip() if len(parts) > 2 and parts[2].strip().startswith("http") else ""
            t_title = parts[3].strip() if len(parts) > 3 and parts[3].strip() not in ("NA", "None", "") else ""
            patch = {}
            if t_title:
                patch["title"] = t_title
            if re.match(r"^\d{2,4}x\d{2,4}$", raw_res):
                patch["resolution"] = raw_res
            if t_thumb:
                patch["thumbnail"] = t_thumb
                threading.Thread(target=cache_thumbnail_bg, args=(task_id, task_uid, t_thumb), daemon=True).start()
            if patch:
                update_task(task_id, **patch)
        elif line.startswith("PROG|"):
            now = time.time()
            if now - last_prog_ts < 0.25:
                continue
            last_prog_ts = now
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
        elif line.startswith("FINAL_PATH<<<"):
            final_path = line.split("<<<", 1)[1].strip()
        elif "ERROR:" in line or "HTTP Error" in line or "Unable to" in line:
            last_err = line
        else:
            last_output_line = line

    proc.wait()
    active_processes.pop(task_id, None)

    flag = cancel_flags.pop(task_id, None)
    if flag:
        return "STOPPED", flag, "", "", False

    if timed_out[0]:
        return "FAIL", "", "", "Download timed out — tap retry", False

    if proc.returncode == 0 and final_path and os.path.exists(final_path):
        res_label = ""
        has_audio = True
        if quality != "audio":
            final_path, res_label, has_audio = ensure_android_audio_and_probe(final_path)
        return "OK", final_path, res_label, "", has_audio

    err_out = last_err or (f"Exit {proc.returncode}: {last_output_line}" if last_output_line else f"Engine stopped (code {proc.returncode})")
    return "FAIL", "", "", err_out, False


def finalize_completed_task(task_id, task_uid, filepath, quality, res_label):
    if quality != "audio":
        generate_thumb_from_video(task_id, task_uid, filepath, overwrite=True)
    fname = os.path.basename(filepath)
    fsize = os.path.getsize(filepath)
    cat = detect_category(fname, quality)
    clean_title = re.sub(r"\s*\[[^\]]+_[a-f0-9]{6}(?:_[a-f0-9]{5})?\]$", "", os.path.splitext(fname)[0]).strip() or os.path.splitext(fname)[0]
    patch = {
        "status": "COMPLETED",
        "title": clean_title,
        "filename": fname,
        "filepath": filepath,
        "category": cat,
        "progress": 100,
        "downloaded_bytes": fsize,
        "total_bytes": fsize,
        "speed": 0,
        "eta": 0,
        "error": ""
    }
    if res_label:
        patch["resolution"] = res_label
    update_task(task_id, **patch)


def run_download(task_id):
    task = get_task(task_id)
    if not task:
        return

    url = task["url"]
    quality = task["quality"] or "best"
    platform = task["platform"] or detect_platform(url)
    task_uid = task.get("uid") or uuid.uuid4().hex[:12]
    if not task.get("uid"):
        update_task(task_id, uid=task_uid)

    cancel_flags[task_id] = None
    update_task(task_id, status="FETCHING", error="", speed=0, eta=0, progress=0, downloaded_bytes=0)

    try:
        last_err = ""
        clients_to_try = YT_CLIENTS if platform == "YouTube" else [None]
        for client in clients_to_try:
            # Pass 1: True HD DASH + Audio
            st, fpath, res_label, err, has_audio = attempt_ytdlp(
                task_id, task_uid, url, quality, client=client, mode="hd"
            )
            if st == "OK":
                if quality != "audio" and not has_audio:
                    update_task(task_id, status="FETCHING", progress=90)
                    st2, fpath2, res_label2, _, has_audio2 = attempt_ytdlp(
                        task_id, task_uid, url, quality, client=client, mode="progressive"
                    )
                    if st2 == "OK" and has_audio2 and fpath2 and os.path.exists(fpath2):
                        try:
                            if fpath and fpath != fpath2 and os.path.exists(fpath):
                                os.remove(fpath)
                        except Exception:
                            pass
                        fpath, res_label = fpath2, (res_label2 or res_label)
                    elif st2 == "STOPPED":
                        if fpath2 == "PAUSED":
                            update_task(task_id, status="PAUSED", speed=0, eta=0)
                        else:
                            update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled by user")
                        return
                finalize_completed_task(task_id, task_uid, fpath, quality, res_label)
                return

            if st == "STOPPED":
                if fpath == "PAUSED":
                    update_task(task_id, status="PAUSED", speed=0, eta=0)
                elif fpath == "CANCELLED":
                    update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled by user")
                return

            last_err = err or last_err

            # Pass 2 & 3 for non-YouTube (Facebook/Instagram/etc.):
            # Bypass DASH HTTP 500 via Progressive MP4, then FFmpeg Direct Downloader
            if platform != "YouTube" and quality != "audio":
                for fallback_mode in ("progressive", "ffmpeg"):
                    update_task(task_id, status="FETCHING", progress=0, downloaded_bytes=0, speed=0, eta=0)
                    st_fb, fpath_fb, res_fb, err_fb, _ = attempt_ytdlp(
                        task_id, task_uid, url, quality, client=None, mode=fallback_mode
                    )
                    if st_fb == "OK":
                        finalize_completed_task(task_id, task_uid, fpath_fb, quality, res_fb)
                        return
                    if st_fb == "STOPPED":
                        if fpath_fb == "PAUSED":
                            update_task(task_id, status="PAUSED", speed=0, eta=0)
                        else:
                            update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled by user")
                        return
                    last_err = err_fb or last_err
                break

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
        "app": "TurboLoad Fast HD Engine v5",
        "pot_server": pot_server_ready,
        "ipv4_http500_fix": True,
        "multi_stage_fallback": True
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

    resp = make_response(jsonify({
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
        "downloads": rows
    }))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.route("/api/download", methods=["POST"])
def api_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    quality = (data.get("quality") or "best").strip()
    if not url:
        return jsonify({"error": "Valid URL is required"}), 400

    platform = detect_platform(url)
    cat = "AUDIO" if quality == "audio" else "VIDEO"
    task_uid = uuid.uuid4().hex[:12]

    with db_lock:
        conn = get_db()
        cur = conn.execute(
            """INSERT INTO downloads (uid, url, title, platform, category, quality, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', ?)""",
            (task_uid, url, f"{platform} Media", platform, cat, quality, time.time())
        )
        task_id = cur.lastrowid
        conn.commit()
        conn.close()

    threading.Thread(target=run_download, args=(task_id,), daemon=True).start()
    return jsonify({"ok": True, "id": task_id, "uid": task_uid, "platform": platform})


@app.route("/api/file/<int:task_id>", methods=["GET"])
def api_file(task_id):
    task = get_task(task_id)
    if not task or not task.get("filepath") or not os.path.exists(task["filepath"]):
        return jsonify({"error": "File not found"}), 404
    return send_file(task["filepath"], as_attachment=True, download_name=task.get("filename") or "media.mp4", conditional=True)


@app.route("/api/stream/<int:task_id>", methods=["GET"])
def api_stream(task_id):
    task = get_task(task_id)
    if not task or not task.get("filepath") or not os.path.exists(task["filepath"]):
        return jsonify({"error": "File not found"}), 404
    return send_file(task["filepath"], as_attachment=False, conditional=True)


@app.route("/api/thumb/<int:task_id>", methods=["GET"])
def api_thumb(task_id):
    task = get_task(task_id)
    if not task:
        return jsonify({"error": "Task not found"}), 404

    task_uid = task.get("uid") or ""
    req_uid = (request.args.get("uid") or "").strip()
    if req_uid and task_uid and req_uid != task_uid:
        return jsonify({"error": "Thumbnail mismatch"}), 404

    local_thumb = thumb_path_for(task_uid, task_id)
    if os.path.exists(local_thumb) and os.path.getsize(local_thumb) > 500:
        resp = make_response(send_file(local_thumb, mimetype="image/jpeg"))
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    if task.get("filepath") and os.path.exists(task["filepath"]):
        if generate_thumb_from_video(task_id, task_uid, task["filepath"], overwrite=True):
            resp = make_response(send_file(local_thumb, mimetype="image/jpeg"))
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            return resp

    if task.get("thumbnail"):
        cache_thumbnail_bg(task_id, task_uid, task["thumbnail"])
        if os.path.exists(local_thumb) and os.path.getsize(local_thumb) > 500:
            resp = make_response(send_file(local_thumb, mimetype="image/jpeg"))
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            return resp

    return jsonify({"error": "Thumbnail not found"}), 404


@app.route("/api/cancel/<int:task_id>", methods=["POST"])
def api_cancel(task_id):
    cancel_flags[task_id] = "CANCELLED"
    proc = active_processes.get(task_id)
    if proc:
        try:
            proc.terminate()
        except Exception:
            pass
    else:
        update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled")
    return jsonify({"ok": True})


@app.route("/api/pause/<int:task_id>", methods=["POST"])
def api_pause(task_id):
    cancel_flags[task_id] = "PAUSED"
    proc = active_processes.get(task_id)
    if proc:
        try:
            proc.terminate()
        except Exception:
            pass
    update_task(task_id, status="PAUSED", speed=0, eta=0)
    return jsonify({"ok": True, "status": "PAUSED"})


@app.route("/api/resume/<int:task_id>", methods=["POST"])
def api_resume(task_id):
    task = get_task(task_id)
    if not task:
        return jsonify({"error": "Task not found"}), 404
    proc = active_processes.get(task_id)
    if proc:
        cancel_flags[task_id] = "CANCELLED"
        try:
            proc.terminate()
        except Exception:
            pass
        time.sleep(0.4)
    update_task(task_id, status="QUEUED", error="", progress=0, downloaded_bytes=0, speed=0, eta=0)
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
            try:
                proc.terminate()
            except Exception:
                pass
        if del_file and task.get("filepath") and os.path.exists(task["filepath"]):
            try:
                os.remove(task["filepath"])
            except Exception:
                pass
        thumb_p = thumb_path_for(task.get("uid"), task_id)
        if os.path.exists(thumb_p):
            try:
                os.remove(thumb_p)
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

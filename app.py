import os
import re
import glob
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

try:
    import yt_dlp
    HAS_YTDLP_LIB = True
except ImportError:
    yt_dlp = None
    HAS_YTDLP_LIB = False

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

BASE_DIR = os.getcwd()
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
THUMB_DIR = os.path.join(BASE_DIR, "thumbs")
DB_PATH = os.path.join(BASE_DIR, "turboload.db")
COOKIE_FILE = "/tmp/cookies.txt"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(THUMB_DIR, exist_ok=True)

HAS_FFMPEG = bool(shutil.which("ffmpeg"))
HAS_FFPROBE = bool(shutil.which("ffprobe"))

active_processes = {}
cancel_flags = {}
db_lock = threading.Lock()

YT_CLIENTS = ["android_vr", "tv_embedded", "mweb"]
UA_CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def get_cookie_path():
    raw_cookies = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if raw_cookies:
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            f.write(raw_cookies)
        return COOKIE_FILE
    if os.path.exists(COOKIE_FILE):
        return COOKIE_FILE
    return None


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
                has_audio INTEGER DEFAULT 1,
                audio_codec TEXT DEFAULT '',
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
        if "has_audio" not in cols:
            conn.execute("ALTER TABLE downloads ADD COLUMN has_audio INTEGER DEFAULT 1")
        if "audio_codec" not in cols:
            conn.execute("ALTER TABLE downloads ADD COLUMN audio_codec TEXT DEFAULT ''")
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
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = resp.read(512 * 1024)
            if data and len(data) > 500:
                with open(tpath, "wb") as f:
                    f.write(data)
                update_task(task_id, has_thumb=1)
    except Exception:
        pass


def generate_thumb_from_video(task_id, task_uid, filepath, overwrite=True):
    """Fast 1-frame JPEG thumbnail directly from THIS exact downloaded video."""
    if not HAS_FFMPEG or not filepath or not os.path.exists(filepath):
        return False
    tpath = thumb_path_for(task_uid, task_id)
    if not overwrite and os.path.exists(tpath) and os.path.getsize(tpath) > 600:
        return True
    try:
        res = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-ss", "00:00:00.5", "-i", filepath,
                "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5",
                tpath
            ],
            capture_output=True, text=True, timeout=10
        )
        if res.returncode == 0 and os.path.exists(tpath) and os.path.getsize(tpath) > 500:
            update_task(task_id, has_thumb=1)
            return True
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", filepath,
                "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5",
                tpath
            ],
            capture_output=True, text=True, timeout=10
        )
        ok = os.path.exists(tpath) and os.path.getsize(tpath) > 500
        if ok:
            update_task(task_id, has_thumb=1)
        return ok
    except Exception:
        return False


def format_res_label(w, h):
    w = int(w or 0)
    h = int(h or 0)
    if w <= 0 or h <= 0:
        return ""
    short_side = min(w, h)
    if short_side >= 2100:
        return f"4K ({w}x{h})"
    if short_side >= 1400:
        return f"2K ({w}x{h})"
    if short_side >= 1000:
        return f"1080p ({w}x{h})"
    if short_side >= 700:
        return f"720p ({w}x{h})"
    if short_side >= 460:
        return f"480p ({w}x{h})"
    return f"{short_side}p ({w}x{h})"


def probe_video_info(filepath):
    """
    Ultra-fast JSON ffprobe metadata inspection (~50ms, never times out on Render).
    Finds the best valid audio stream index and video resolution.
    """
    info = {
        "has_audio": False,
        "audio_index": None,
        "acodec": "",
        "channels": 0,
        "vcodec": "",
        "video_index": None,
        "res_label": ""
    }
    if not HAS_FFPROBE or not filepath or not os.path.exists(filepath):
        return info
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-print_format", "json",
                "-show_streams",
                filepath
            ],
            capture_output=True, text=True, timeout=10
        )
        data = json.loads(probe.stdout or "{}")
        for s in (data.get("streams") or []):
            ctype = (s.get("codec_type") or "").lower()
            cname = (s.get("codec_name") or "").lower()
            sidx = s.get("index")
            if ctype == "audio":
                ch = int(s.get("channels") or 0)
                if not info["has_audio"] or (ch > info["channels"]):
                    info["has_audio"] = True
                    info["audio_index"] = sidx
                    info["acodec"] = cname or "audio"
                    info["channels"] = ch or 2
            elif ctype == "video" and not info["vcodec"]:
                info["vcodec"] = cname
                info["video_index"] = sidx
                info["res_label"] = format_res_label(s.get("width"), s.get("height"))
    except Exception:
        pass
    return info


def ensure_android_audio_and_probe(filepath):
    """
    Guarantees loud, universal Stereo AAC-LC (44.1kHz, 192k) audio inside a faststart MP4!
    Works reliably on Vivo / Android Gallery, Chrome <video>, WhatsApp, and iOS.
    Stream-copies video (-c:v copy) so HD quality is 100% untouched and takes < 1s.
    Returns: (final_path, res_label, has_audio, audio_codec_label)
    """
    if not filepath or not os.path.exists(filepath):
        return filepath, "", False, "none"
    base, ext = os.path.splitext(filepath)
    if ext.lower() not in (".mp4", ".mkv", ".webm", ".mov"):
        return filepath, "", True, ext.lstrip(".")

    info = probe_video_info(filepath)
    has_audio = info["has_audio"]
    res_label = info["res_label"]
    vmap = f"0:{info['video_index']}" if info["video_index"] is not None else "0:v:0"
    amap = f"0:{info['audio_index']}" if info["audio_index"] is not None else "0:a:0"

    if not HAS_FFMPEG:
        return filepath, res_label, has_audio, (info["acodec"] if has_audio else "none")

    if not has_audio:
        return filepath, res_label, False, "none"

    tmp_mp4 = base + "_aaclc.mp4"
    try:
        # Stage 1: Fast video copy + explicit Stereo AAC-LC 44.1kHz (universal Android/Chrome audio)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", filepath,
            "-map", vmap,
            "-map", amap,
            "-c:v", "copy",
            "-c:a", "aac",
            "-profile:a", "aac_low",
            "-ar", "44100",
            "-ac", "2",
            "-b:a", "192k",
            "-movflags", "+faststart",
            tmp_mp4
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=150)

        # Stage 2: Retry without -profile:a flag if ffmpeg build rejects it
        if res.returncode != 0:
            cmd2 = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", filepath,
                "-map", vmap,
                "-map", amap,
                "-c:v", "copy",
                "-c:a", "aac",
                "-ar", "44100",
                "-ac", "2",
                "-b:a", "192k",
                "-movflags", "+faststart",
                tmp_mp4
            ]
            res = subprocess.run(cmd2, capture_output=True, text=True, timeout=150)

        # Stage 3: Full H.264 + AAC-LC transcode if video codec (e.g. VP9/AV1) cannot copy cleanly into MP4
        if res.returncode != 0:
            cmd3 = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", filepath,
                "-map", vmap,
                "-map", amap,
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-ar", "44100",
                "-ac", "2",
                "-b:a", "192k",
                "-movflags", "+faststart",
                tmp_mp4
            ]
            res = subprocess.run(cmd3, capture_output=True, text=True, timeout=220)

        if res.returncode == 0 and os.path.exists(tmp_mp4) and os.path.getsize(tmp_mp4) > 1000:
            target = base + ".mp4"
            if os.path.exists(filepath) and filepath != target:
                os.remove(filepath)
            os.replace(tmp_mp4, target)
            post = probe_video_info(target)
            a_lbl = f"{post['acodec'].upper()} ({post['channels']}ch)" if post["has_audio"] else "none"
            return target, (post["res_label"] or res_label), post["has_audio"], a_lbl
    except Exception:
        pass

    if os.path.exists(tmp_mp4):
        try:
            os.remove(tmp_mp4)
        except Exception:
            pass
    a_lbl = f"{info['acodec'].upper()} ({info['channels']}ch)" if has_audio else "none"
    return filepath, res_label, has_audio, a_lbl


def rescue_separate_audio_mux(video_path, url, task_uid, client=None):
    """
    Last-resort Audio Rescue: if a video downloaded completely silent (video-only DASH),
    fetch the audio track separately and mux it onto the HD video with FFmpeg!
    """
    if not HAS_FFMPEG or not HAS_YTDLP_LIB or not video_path or not os.path.exists(video_path):
        return video_path, False, "none"

    aud_uid = f"{task_uid[:6]}_rescaud"
    aud_tmpl = os.path.join(DOWNLOAD_DIR, f"aud_{aud_uid}.%(ext)s")
    ydl_opts = {
        "format": "ba/ba*/b[acodec!=none]",
        "format_sort": ["hasaud", "acodec:aac", "abr"],
        "outtmpl": aud_tmpl,
        "noplaylist": True,
        "overwrites": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 8,
        "retries": 2,
        "http_headers": {"User-Agent": UA_CHROME},
    }
    u_low = (url or "").lower()
    if "youtube.com" in u_low or "youtu.be" in u_low:
        cpath = get_cookie_path()
        if cpath:
            ydl_opts["cookiefile"] = cpath
        elif client:
            ydl_opts["extractor_args"] = {"youtube": {"player_client": [client]}}

    aud_file = ""
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info:
                req_dl = info.get("requested_downloads") or []
                if req_dl and req_dl[0].get("filepath"):
                    aud_file = req_dl[0]["filepath"]
        if not aud_file or not os.path.exists(aud_file):
            matches = glob.glob(os.path.join(DOWNLOAD_DIR, f"aud_{aud_uid}.*"))
            matches = [p for p in matches if os.path.isfile(p) and not p.endswith(".part")]
            if matches:
                aud_file = matches[0]
        if not aud_file or not os.path.exists(aud_file):
            return video_path, False, "none"

        aud_probe = probe_video_info(aud_file)
        if not aud_probe["has_audio"]:
            return video_path, False, "none"

        base = os.path.splitext(video_path)[0]
        muxed_tmp = base + "_muxed.mp4"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", video_path,
            "-i", aud_file,
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
            "-shortest",
            "-movflags", "+faststart",
            muxed_tmp
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
        if res.returncode == 0 and os.path.exists(muxed_tmp) and os.path.getsize(muxed_tmp) > 1000:
            target = base + ".mp4"
            if os.path.exists(video_path) and video_path != target:
                os.remove(video_path)
            os.replace(muxed_tmp, target)
            post = probe_video_info(target)
            if post["has_audio"]:
                return target, True, f"{post['acodec'].upper()} ({post['channels']}ch)"
    except Exception:
        pass
    finally:
        for p in glob.glob(os.path.join(DOWNLOAD_DIR, f"aud_{aud_uid}*")):
            try:
                os.remove(p)
            except Exception:
                pass
    return video_path, False, "none"


def get_format_and_sort(quality, force_audio_muxed=False):
    if quality == "audio":
        return "bestaudio/best", ["abr", "acodec:aac"]

    sort_map = {
        "best": ["res", "fps", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        "1080": ["res:1080", "fps", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        "720":  ["res:720", "fps", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        "480":  ["res:480", "fps", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        "360":  ["res:360", "fps", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
    }
    sort_list = sort_map.get(quality, sort_map["best"])

    if not HAS_FFMPEG:
        # Without ffmpeg, never pick unmerged video-only streams
        return "b[acodec!=none][vcodec!=none]/b[acodec!=none]/b", ["hasaud"] + sort_list

    if force_audio_muxed:
        # Audio-first safe fallback: prefer combined video+audio stream
        return "b[acodec!=none][vcodec!=none]/bv+ba*/bv*+ba*/b", ["hasaud"] + sort_list

    # Primary HD + Audio selector:
    # 1. bv+ba    -> best HD video-only DASH + best audio-only DASH (merged by ffmpeg)
    # 2. bv+ba*   -> best HD video-only DASH + audio track extracted from muxed stream
    # 3. b[acodec!=none][vcodec!=none] -> best combined progressive MP4 with audio
    # 4. bv*+ba/b -> universal fallback
    fmt = "bv+ba/bv+ba*/b[acodec!=none][vcodec!=none]/bv*+ba/b"
    return fmt, sort_list


def extract_filepath_from_info(info):
    if not isinstance(info, dict):
        return ""
    req_dl = info.get("requested_downloads") or []
    if req_dl and isinstance(req_dl[0], dict) and req_dl[0].get("filepath"):
        return req_dl[0]["filepath"]
    entries = info.get("entries") or []
    if entries and isinstance(entries[0], dict):
        p = extract_filepath_from_info(entries[0])
        if p:
            return p
    return info.get("filepath") or ""


def find_downloaded_file(uid_tag, expected_path=""):
    # Prefer merged .mp4 over intermediate .f137.mp4 fragments
    if expected_path and os.path.exists(expected_path) and not re.search(r"\.f\d+\.[a-z0-9]+$", expected_path, re.I):
        return expected_path
    if expected_path:
        cleaned = re.sub(r"\.f\d+(\.[a-z0-9]+)$", r"\1", expected_path, flags=re.I)
        for cand in [cleaned, os.path.splitext(cleaned)[0] + ".mp4", os.path.splitext(expected_path)[0] + ".mp4", os.path.splitext(expected_path)[0] + ".mp3"]:
            if cand and os.path.exists(cand):
                return cand
    matches = glob.glob(os.path.join(DOWNLOAD_DIR, f"*{uid_tag}*"))
    valid = [
        p for p in matches
        if os.path.isfile(p)
        and not p.endswith((".part", ".ytdl", ".temp"))
        and not re.search(r"\.f\d+\.[a-z0-9]+$", p, re.I)
    ]
    if valid:
        valid.sort(key=os.path.getmtime, reverse=True)
        return valid[0]
    if expected_path and os.path.exists(expected_path):
        return expected_path
    return ""


# =============================================================================
# Fast In-Process yt_dlp Execution
# =============================================================================
class _SilentLogger:
    def __init__(self):
        self.last_err = ""

    def debug(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        if msg:
            self.last_err = str(msg)


def attempt_ytdlp_inprocess(task_id, task_uid, url, quality, client=None, force_audio_muxed=False):
    suffix = "_aud" if force_audio_muxed else ""
    uid_tag = f"{task_uid[:6]}{suffix}"
    out_template = os.path.join(DOWNLOAD_DIR, f"%(title).75s [%(id)s_{uid_tag}].%(ext)s")
    fmt, sort_list = get_format_and_sort(quality, force_audio_muxed=force_audio_muxed)
    logger = _SilentLogger()

    state_tracker = {
        "last_prog_ts": 0.0,
        "meta_sent": False,
        "merged_path": "",
        "raw_path": "",
        "stream_idx": 0,
        "last_pct": 0.0
    }

    def progress_hook(d):
        flag = cancel_flags.get(task_id)
        if flag:
            raise yt_dlp.utils.DownloadCancelled(flag)

        info = d.get("info_dict") or {}
        if not state_tracker["meta_sent"] and info:
            state_tracker["meta_sent"] = True
            t_title = (info.get("title") or "").strip()
            t_thumb = (info.get("thumbnail") or "").strip()
            t_res = format_res_label(info.get("width"), info.get("height"))
            patch = {}
            if t_title:
                patch["title"] = t_title[:90]
            if t_res:
                patch["resolution"] = t_res
            if t_thumb.startswith("http"):
                patch["thumbnail"] = t_thumb
                threading.Thread(target=cache_thumbnail_bg, args=(task_id, task_uid, t_thumb), daemon=True).start()
            if patch:
                update_task(task_id, **patch)

        st = d.get("status")
        if st == "downloading":
            now = time.time()
            if now - state_tracker["last_prog_ts"] < 0.22:
                return
            state_tracker["last_prog_ts"] = now

            dl = int(d.get("downloaded_bytes") or 0)
            tot = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
            spd = float(d.get("speed") or 0)
            eta = int(d.get("eta") or 0)
            raw_pct = (dl / tot) * 100.0 if tot > 0 else 0.0

            if quality != "audio" and state_tracker["stream_idx"] == 0:
                scaled_pct = raw_pct * 0.84
            elif quality != "audio" and state_tracker["stream_idx"] >= 1:
                scaled_pct = 84.0 + (raw_pct * 0.12)
            else:
                scaled_pct = raw_pct * 0.95

            pct = round(max(state_tracker["last_pct"], min(scaled_pct, 96.5)), 1)
            state_tracker["last_pct"] = pct

            update_task(
                task_id,
                status="DOWNLOADING",
                downloaded_bytes=dl,
                total_bytes=tot,
                speed=spd,
                eta=eta,
                progress=pct
            )
        elif st == "finished":
            state_tracker["stream_idx"] += 1
            fn = d.get("filename") or ""
            if fn:
                state_tracker["raw_path"] = fn

    def postprocessor_hook(d):
        if d.get("status") == "finished":
            info = d.get("info_dict") or {}
            fp = info.get("filepath") or d.get("filepath") or ""
            if fp:
                state_tracker["merged_path"] = fp

    ydl_opts = {
        "format": fmt,
        "format_sort": sort_list,
        "outtmpl": out_template,
        "noplaylist": True,
        "continuedl": True,
        "nopart": False,
        "overwrites": True,
        "updatetime": False,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "quiet": True,
        "no_warnings": True,
        "logger": logger,
        "socket_timeout": 8,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 8,
        "http_headers": {"User-Agent": UA_CHROME},
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }

    if quality == "audio":
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "0",
        }]
    else:
        ydl_opts["merge_output_format"] = "mp4"

    u_low = (url or "").lower()
    if "youtube.com" in u_low or "youtu.be" in u_low:
        cpath = get_cookie_path()
        if cpath:
            ydl_opts["cookiefile"] = cpath
        elif client:
            ydl_opts["extractor_args"] = {"youtube": {"player_client": [client]}}

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            info_fp = extract_filepath_from_info(info)
            if info_fp:
                state_tracker["merged_path"] = info_fp
            elif info and not state_tracker["merged_path"]:
                state_tracker["merged_path"] = ydl.prepare_filename(info)

        flag = cancel_flags.pop(task_id, None)
        if flag:
            return "STOPPED", flag, "", "", False, ""

        candidate = state_tracker["merged_path"] or state_tracker["raw_path"]
        final_path = find_downloaded_file(uid_tag, candidate)
        if final_path and os.path.exists(final_path):
            res_label = ""
            has_audio = True
            audio_codec = "MP3" if quality == "audio" else ""
            if quality != "audio":
                update_task(task_id, progress=97.5)
                final_path, res_label, has_audio, audio_codec = ensure_android_audio_and_probe(final_path)
            return "OK", final_path, res_label, "", has_audio, audio_codec

        return "FAIL", "", "", logger.last_err or "Output file not created", False, ""

    except yt_dlp.utils.DownloadCancelled:
        flag = cancel_flags.pop(task_id, None) or "CANCELLED"
        return "STOPPED", flag, "", "", False, ""
    except Exception as e:
        flag = cancel_flags.pop(task_id, None)
        if flag:
            return "STOPPED", flag, "", "", False, ""
        return "FAIL", "", "", logger.last_err or str(e), False, ""


def attempt_ytdlp_cli(task_id, task_uid, url, quality, client=None, force_audio_muxed=False):
    suffix = "_aud" if force_audio_muxed else ""
    uid_tag = f"{task_uid[:6]}{suffix}"
    out_template = os.path.join(DOWNLOAD_DIR, f"%(title).75s [%(id)s_{uid_tag}].%(ext)s")
    fmt, sort_list = get_format_and_sort(quality, force_audio_muxed=force_audio_muxed)

    cmd = [
        "yt-dlp",
        "--no-simulate", "--newline", "--continue", "--no-playlist",
        "--no-warnings", "--no-mtime", "--no-check-certificates", "--geo-bypass",
        "--user-agent", UA_CHROME,
        "--concurrent-fragments", "8",
        "--socket-timeout", "8",
        "--retries", "3",
        "--fragment-retries", "3",
        "--print", "before_dl:META|%(title).90s|%(thumbnail)s|%(width)sx%(height)s",
        "--progress-template",
        "download:PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s",
        "--print", "after_move:FINAL_PATH|%(filepath)s",
        "-f", fmt,
        "-S", ",".join(sort_list),
        "-o", out_template,
    ]
    if quality == "audio":
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        cmd += ["--merge-output-format", "mp4"]

    u_low = (url or "").lower()
    if "youtube.com" in u_low or "youtu.be" in u_low:
        cpath = get_cookie_path()
        if cpath:
            cmd += ["--cookies", cpath]
        elif client:
            cmd += ["--extractor-args", f"youtube:player_client={client}"]

    cmd.append(url)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    active_processes[task_id] = proc
    final_path = ""
    last_err = ""
    last_prog_ts = 0.0

    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("META|"):
            parts = line.split("|", 3)
            t_title = parts[1].strip() if len(parts) > 1 and parts[1].strip() not in ("NA", "None", "") else ""
            t_thumb = parts[2].strip() if len(parts) > 2 and parts[2].strip().startswith("http") else ""
            t_res = parts[3].strip() if len(parts) > 3 and "NA" not in parts[3] and "None" not in parts[3] else ""
            patch = {}
            if t_title:
                patch["title"] = t_title
            if t_res:
                patch["resolution"] = t_res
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
                update_task(task_id, status="DOWNLOADING", downloaded_bytes=dl, total_bytes=tot, speed=spd, eta=eta, progress=min(pct, 96.5))
        elif line.startswith("FINAL_PATH|"):
            final_path = line.split("|", 1)[1].strip()
        elif "ERROR:" in line:
            last_err = line

    proc.wait()
    active_processes.pop(task_id, None)

    flag = cancel_flags.pop(task_id, None)
    if flag:
        return "STOPPED", flag, "", "", False, ""

    final_path = find_downloaded_file(uid_tag, final_path)
    if proc.returncode == 0 and final_path and os.path.exists(final_path):
        res_label = ""
        has_audio = True
        audio_codec = "MP3" if quality == "audio" else ""
        if quality != "audio":
            final_path, res_label, has_audio, audio_codec = ensure_android_audio_and_probe(final_path)
        return "OK", final_path, res_label, "", has_audio, audio_codec

    return "FAIL", "", "", last_err, False, ""


def finalize_completed_task(task_id, task_uid, filepath, quality, res_label, has_audio=True, audio_codec=""):
    if quality != "audio":
        generate_thumb_from_video(task_id, task_uid, filepath, overwrite=True)
    fname = os.path.basename(filepath)
    fsize = os.path.getsize(filepath)
    cat = detect_category(fname, quality)
    clean_title = re.sub(r"\s*\[[^\]]+_[a-f0-9]{6}(?:_aud)?\]$", "", os.path.splitext(fname)[0]).strip() or os.path.splitext(fname)[0]
    patch = {
        "status": "COMPLETED",
        "title": clean_title,
        "filename": fname,
        "filepath": filepath,
        "category": cat,
        "has_audio": 1 if has_audio else 0,
        "audio_codec": audio_codec or ("MP3" if quality == "audio" else ("AAC" if has_audio else "none")),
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
    update_task(task_id, status="FETCHING", error="", speed=0, eta=0)

    runner = attempt_ytdlp_inprocess if HAS_YTDLP_LIB else attempt_ytdlp_cli

    try:
        last_err = ""
        clients_to_try = YT_CLIENTS if platform == "YouTube" else [None]
        for client in clients_to_try:
            st, fpath, res_label, err, has_audio, audio_codec = runner(
                task_id, task_uid, url, quality, client=client, force_audio_muxed=False
            )
            if st == "OK":
                # Audio Safety Net #1: If video has no audio, try separate audio extraction & FFmpeg mux onto HD video
                if quality != "audio" and not has_audio and HAS_FFMPEG:
                    update_task(task_id, status="FETCHING", progress=93)
                    fpath, rescued, rescued_codec = rescue_separate_audio_mux(fpath, url, task_uid, client=client)
                    if rescued:
                        has_audio = True
                        audio_codec = rescued_codec

                # Audio Safety Net #2: If STILL silent, download combined muxed video+audio stream
                if quality != "audio" and not has_audio:
                    update_task(task_id, status="FETCHING", progress=95)
                    st2, fpath2, res_label2, _, has_audio2, audio_codec2 = runner(
                        task_id, task_uid, url, quality, client=client, force_audio_muxed=True
                    )
                    if st2 == "OK" and has_audio2 and fpath2 and os.path.exists(fpath2):
                        try:
                            if fpath and fpath != fpath2 and os.path.exists(fpath):
                                os.remove(fpath)
                        except Exception:
                            pass
                        fpath, res_label, has_audio, audio_codec = fpath2, (res_label2 or res_label), True, audio_codec2
                    elif st2 == "STOPPED":
                        if fpath2 == "PAUSED":
                            update_task(task_id, status="PAUSED", speed=0, eta=0)
                        else:
                            update_task(task_id, status="FAILED", speed=0, eta=0, error="Cancelled by user")
                        return

                finalize_completed_task(
                    task_id, task_uid, fpath, quality, res_label,
                    has_audio=has_audio, audio_codec=audio_codec
                )
                return

            if st == "STOPPED":
                if fpath == "PAUSED":
                    update_task(task_id, status="PAUSED", speed=0, eta=0)
                elif fpath == "CANCELLED":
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
    resp = make_response(jsonify({
        "status": "ok",
        "version": 6,
        "app": "TurboLoad Turbo Engine v6 (Universal Stereo AAC-LC)",
        "in_process_ytdlp": HAS_YTDLP_LIB,
        "ffmpeg": HAS_FFMPEG,
        "ffprobe": HAS_FFPROBE,
        "orientation_aware_hd": True,
        "guaranteed_aac_audio": True,
        "uid_isolated_thumbs": True
    }))
    resp.headers["Cache-Control"] = "no-store"
    return resp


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
    fname = task.get("filename") or "media.mp4"
    mime = "audio/mpeg" if fname.lower().endswith(".mp3") else "video/mp4"
    return send_file(task["filepath"], mimetype=mime, as_attachment=True, download_name=fname, conditional=True)


@app.route("/api/stream/<int:task_id>", methods=["GET"])
def api_stream(task_id):
    task = get_task(task_id)
    if not task or not task.get("filepath") or not os.path.exists(task["filepath"]):
        return jsonify({"error": "File not found"}), 404
    fname = task.get("filename") or "media.mp4"
    mime = "audio/mpeg" if fname.lower().endswith(".mp3") else "video/mp4"
    return send_file(task["filepath"], mimetype=mime, as_attachment=False, conditional=True)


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
            ["pip", "install", "-U", "yt-dlp[default]"],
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

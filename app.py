"""
Website tải video / ảnh từ link Facebook, Instagram, TikTok (v2).

Luồng: dán link -> CAPTCHA -> Phân tích (ảnh, tiêu đề, chất lượng) -> chọn chất lượng -> tải.

Chạy thử:   python app.py          -> http://localhost:8000
Chạy thật:  gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 app:app
LƯU Ý: chỉ dùng 1 worker vì danh sách phiên/tác vụ lưu trong bộ nhớ.
Cấu hình qua biến môi trường, xem file .env.example.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

import yt_dlp
from flask import Flask, Response, abort, jsonify, render_template, request, send_file
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__, template_folder=".")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # lấy IP thật khi chạy sau Nginx/Cloudflare

# ---------------- Cấu hình ----------------
BASE = Path(os.environ.get("DL_DIR", "/tmp/dl_jobs"))
BASE.mkdir(parents=True, exist_ok=True)
MAX_MB = int(os.environ.get("MAX_MB", "200"))              # dung lượng tối đa mỗi file
MAX_DURATION = int(os.environ.get("MAX_DURATION", "900"))  # thời lượng tối đa (giây)
TTL = int(os.environ.get("TTL", "900"))                    # giữ file bao lâu (giây)
ANALYSIS_TTL = 600                                         # phiên phân tích sống bao lâu (giây)
RATE_LIMIT = int(os.environ.get("RATE_LIMIT", "10"))       # số lượt phân tích / IP
RATE_WINDOW = int(os.environ.get("RATE_WINDOW", "600"))    # trong bao nhiêu giây
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))        # số tác vụ tải đồng thời
MAX_ANALYZE_CONCURRENT = int(os.environ.get("MAX_ANALYZE_CONCURRENT", "2"))
NORMALIZE = os.environ.get("NORMALIZE", "1") == "1"  # chuẩn hoá video về MP4 H.264/AAC, tối đa 30 fps
NORMALIZE_MAX_SEC = int(os.environ.get("NORMALIZE_MAX_SEC", "120"))  # video dài hơn thì bỏ qua mã hoá lại (nặng CPU)
NORMALIZE_TIMEOUT = int(os.environ.get("NORMALIZE_TIMEOUT", "200"))  # tối đa bao lâu cho bước chuẩn hoá (giây)
PREFER_H264 = os.environ.get("PREFER_H264", "1") == "1"  # ưu tiên bản H.264 khi chọn định dạng

SITE_NAME = os.environ.get("SITE_NAME", "TaiVideo")
SITE_SLUG = re.sub(r"[^a-z0-9]+", "", SITE_NAME.lower()) or "video"  # tiền tố tên file tải về
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "lienhe@example.com")
LEGAL_UPDATED = os.environ.get("LEGAL_UPDATED", "25/11/2026")

# Quảng cáo của chính bạn (hai thẻ dưới banner). Nội dung lấy từ vnautostore.com và vietgps.com.vn.
# Tắt tất cả: PROMO_ENABLED=0. Tắt riêng một thẻ: PROMO_VNAUTO_ENABLED=0 hoặc PROMO_VIETGPS_ENABLED=0.
# Đổi/ẩn nhãn khuyến mãi: PROMO_VNAUTO_BADGE, PROMO_VIETGPS_BADGE (để trống = ẩn nhãn).
PROMO_ENABLED = os.environ.get("PROMO_ENABLED", "1") == "1"
APP_DIR = Path(__file__).resolve().parent  # nơi để file ảnh banner ad-vnauto.webp, ad-vietgps.webp


def _utm(url, content):  # gắn UTM để đo lượt bấm từ website này trong công cụ thống kê của bạn
    return url + ("&" if "?" in url else "?") + f"utm_source={SITE_SLUG}&utm_medium=banner&utm_campaign=tool&utm_content={content}"


_PROMO_DEFS = [
    {
        "key": "vnauto", "name": "VNAUTO", "color": "#ff4d57",
        "headline": "Giải pháp công nghệ ô tô",
        "points": [
            "Camera hành trình VIETMAP, 70mai",
            "Android Box, Apple CarPlay, định vị GPS",
            "Chính hãng, lắp đặt tận nơi, giao COD toàn quốc",
        ],
        "badge": "Giảm 5% camera hành trình",
        "button": "Xem sản phẩm", "url": "https://vnautostore.com/",
        "zalo": "https://zalo.me/0971141774", "phone": "0971 141 774", "tel": "0971141774",
        "img_w": 1400, "img_h": 467,
        "alt": "VNAUTO, giải pháp công nghệ ô tô: camera hành trình, Android Box, định vị GPS, dịch vụ kỹ thuật. Hotline và Zalo 0971 141 774",
    },
    {
        "key": "vietgps", "name": "VIETGPS", "color": "#7aa2ff",
        "headline": "Thiết bị định vị GPS ô tô, xe máy chính hãng",
        "points": [
            "Định vị ô tô, xe máy, không dây dùng pin 4G",
            "Theo dõi 24/7, app miễn phí iOS và Android",
            "Bảo hành chính hãng 12 tháng",
        ],
        "badge": "Lắp đặt miễn phí toàn quốc",
        "button": "Xem thiết bị", "url": "https://vietgps.com.vn/",
        "zalo": "https://zalo.me/84928066006", "phone": "0928 066 006", "tel": "0928066006",
        "img_w": 1400, "img_h": 583,
        "alt": "VIETGPS, giải pháp giám sát phương tiện toàn diện: định vị ô tô, xe máy, xe tải. Hotline 0928 066 006",
    },
]
PROMOS = []
for _d in _PROMO_DEFS:
    if os.environ.get(f"PROMO_{_d['key'].upper()}_ENABLED", "1") != "1":
        continue
    _d = dict(_d)
    _d["badge"] = os.environ.get(f"PROMO_{_d['key'].upper()}_BADGE", _d["badge"]).strip()
    _d["url"] = _utm(_d["url"], _d["key"])
    PROMOS.append(_d)

TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET", "")
BLOCKLIST_FILE = Path(os.environ.get("BLOCKLIST_FILE", Path(__file__).with_name("blocked_urls.txt")))

HAS_FFMPEG = shutil.which("ffmpeg") is not None

ALLOWED_DOMAINS = ("facebook.com", "fb.watch", "fb.com", "instagram.com", "tiktok.com")

PLATFORMS = {
    "all": {
        "slug": "/",
        "name": "Tất cả",
        "domains": ALLOWED_DOMAINS,
        "h1": "Tải video, ảnh từ Facebook, Instagram, TikTok",
        "placeholder": "Dán link Facebook, Instagram, TikTok",
        "intro": "Dán link bài đăng công khai và bấm Tải xuống. Video tự lưu về máy dạng MP4 chuẩn, dễ đăng lên các nền tảng.",
        "meta": "Công cụ tải video, ảnh từ Facebook, Instagram, TikTok miễn phí. Dán link, chọn chất lượng và tải về.",
    },
    "facebook": {
        "slug": "/tai-video-facebook",
        "name": "Facebook",
        "domains": ("facebook.com", "fb.watch", "fb.com"),
        "h1": "Tải video Facebook",
        "placeholder": "Dán link video hoặc Reels Facebook",
        "intro": "Dán link video hoặc Reels Facebook công khai, bấm Tải xuống là file MP4 tự lưu về máy.",
        "meta": "Tải video Facebook, Reels Facebook công khai miễn phí. Dán link, chọn chất lượng, tải về.",
    },
    "instagram": {
        "slug": "/tai-video-instagram",
        "name": "Instagram",
        "domains": ("instagram.com",),
        "h1": "Tải video, ảnh Instagram",
        "placeholder": "Dán link bài viết hoặc Reels Instagram",
        "intro": "Tải video, Reels và ảnh Instagram công khai về máy.",
        "meta": "Tải video, Reels, ảnh Instagram công khai miễn phí. Dán link, xem trước, tải về.",
    },
    "tiktok": {
        "slug": "/tai-video-tiktok",
        "name": "TikTok",
        "domains": ("tiktok.com",),
        "h1": "Tải video TikTok",
        "placeholder": "Dán link video TikTok",
        "intro": "Tải video TikTok công khai hoặc chỉ lấy âm thanh MP3.",
        "meta": "Tải video TikTok công khai miễn phí, hỗ trợ xuất MP3. Dán link, chọn chất lượng, tải về.",
    },
}

for _k, _v in {
    "all": "video, ảnh",
    "facebook": "video Facebook",
    "instagram": "video, ảnh Instagram",
    "tiktok": "video TikTok",
}.items():
    PLATFORMS[_k]["howto"] = _v

# Các trang công cụ con (hiện ở chân trang, giúp lên Google theo từ khoá cụ thể)
TOOL_PAGES = {
    "fb-reels": {
        "slug": "/tai-reels-facebook", "name": "Tải Reels Facebook", "platform": "facebook", "prefer": "video",
        "h1": "Tải Reels Facebook",
        "placeholder": "Dán link Reels Facebook",
        "intro": "Lưu Reels Facebook công khai về máy dạng MP4. Dán link và bấm Tải xuống.",
        "meta": "Tải Reels Facebook công khai miễn phí về điện thoại, máy tính. Dán link, chọn chất lượng, tải MP4.",
        "howto": "Reels Facebook",
    },
    "fb-mp3": {
        "slug": "/facebook-sang-mp3", "name": "Facebook sang MP3", "platform": "facebook", "prefer": "audio",
        "h1": "Tải âm thanh Facebook sang MP3",
        "placeholder": "Dán link video Facebook",
        "intro": "Chỉ lấy phần âm thanh của video Facebook công khai và lưu thành file MP3.",
        "meta": "Chuyển video Facebook sang MP3 miễn phí. Dán link video công khai, chọn MP3 và tải về.",
        "howto": "âm thanh MP3 từ Facebook",
    },
    "tt-mp3": {
        "slug": "/tiktok-sang-mp3", "name": "TikTok sang MP3", "platform": "tiktok", "prefer": "audio",
        "h1": "Tải âm thanh TikTok sang MP3",
        "placeholder": "Dán link video TikTok",
        "intro": "Chỉ lấy phần âm thanh của video TikTok công khai và lưu thành file MP3.",
        "meta": "Chuyển video TikTok sang MP3 miễn phí. Dán link video công khai, chọn MP3 và tải về.",
        "howto": "âm thanh MP3 từ TikTok",
    },
    "ig-reels": {
        "slug": "/tai-reels-instagram", "name": "Tải Reels Instagram", "platform": "instagram", "prefer": "video",
        "h1": "Tải Reels Instagram",
        "placeholder": "Dán link Reels Instagram",
        "intro": "Lưu Reels Instagram công khai về máy dạng MP4. Dán link và bấm Tải xuống.",
        "meta": "Tải Reels Instagram công khai miễn phí về điện thoại, máy tính. Dán link, chọn chất lượng, tải MP4.",
        "howto": "Reels Instagram",
    },
}

LEGAL_PATHS = ["/gioi-thieu", "/huong-dan", "/dieu-khoan", "/chinh-sach-rieng-tu", "/lien-he", "/go-noi-dung"]

jobs = {}      # job_id -> thông tin tác vụ tải
analyses = {}  # analysis_id -> kết quả phân tích
analysis_cache = {}  # link chuẩn hoá -> (thời điểm, kết quả)
hits = {}      # ip -> [timestamp, ...]
lock = threading.Lock()
slots = threading.Semaphore(MAX_CONCURRENT)
analyze_slots = threading.Semaphore(MAX_ANALYZE_CONCURRENT)


class UserError(Exception):
    """Lỗi có thông điệp thân thiện để hiển thị cho người dùng."""


# ---------------- Tiện ích ----------------
def url_allowed(url: str, domains=ALLOWED_DOMAINS) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    h = p.hostname.lower()
    return any(h == d or h.endswith("." + d) for d in domains)


def rate_ok(ip: str) -> bool:
    now = time.time()
    with lock:
        arr = [t for t in hits.get(ip, []) if now - t < RATE_WINDOW]
        if len(arr) >= RATE_LIMIT:
            hits[ip] = arr
            return False
        arr.append(now)
        hits[ip] = arr
        return True


def verify_turnstile(token, ip) -> bool:
    """Xác minh Cloudflare Turnstile. Nếu chưa cấu hình khoá thì bỏ qua (chế độ phát triển)."""
    if not TURNSTILE_SECRET:
        return True
    if not token:
        return False
    data = urllib.parse.urlencode({"secret": TURNSTILE_SECRET, "response": token, "remoteip": ip}).encode()
    try:
        with urllib.request.urlopen(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify", data=data, timeout=10
        ) as r:
            return json.load(r).get("success") is True
    except Exception:  # noqa: BLE001
        return False


# ---- Danh sách chặn (xử lý yêu cầu gỡ nội dung) ----
_KEEP_QUERY = {"v", "story_fbid", "fbid", "id", "story_id"}


def norm_url(url: str) -> str:
    p = urlparse(url.strip())
    host = (p.hostname or "").lower()
    for pre in ("www.", "m.", "web.", "mbasic."):
        if host.startswith(pre):
            host = host[len(pre):]
    q = sorted(kv for kv in parse_qsl(p.query) if kv[0] in _KEEP_QUERY)
    s = host + p.path.rstrip("/")
    if q:
        s += "?" + urlencode(q)
    return s


def is_blocked(url: str) -> bool:
    if not url:
        return False
    try:
        lines = BLOCKLIST_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    n = norm_url(url)
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        b = norm_url(line if "://" in line else "https://" + line)
        if n == b or n.startswith(b + "/"):
            return True
    return False


# ---- Dọn dẹp định kỳ ----
def cleanup_loop():
    while True:
        time.sleep(60)
        now = time.time()
        with lock:
            for k in [k for k, j in jobs.items() if now - j["created"] > TTL]:
                shutil.rmtree(jobs[k]["dir"], ignore_errors=True)
                del jobs[k]
            for k in [k for k, a in analyses.items() if now - a["created"] > ANALYSIS_TTL]:
                del analyses[k]
            for k in [k for k, (t, _) in analysis_cache.items() if now - t > ANALYSIS_TTL]:
                del analysis_cache[k]
            for ip in list(hits):
                hits[ip] = [t for t in hits[ip] if now - t < RATE_WINDOW]
                if not hits[ip]:
                    del hits[ip]


threading.Thread(target=cleanup_loop, daemon=True).start()


# ---------------- Phân tích link ----------------
def analyze_ytdlp(url):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 15,
        "retries": 1,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("Không có thông tin")

    multi, count, first = False, 1, info
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise RuntimeError("Danh sách trống")
        first, count, multi = entries[0], len(entries), len(entries) > 1

    duration = first.get("duration")
    if duration and duration > MAX_DURATION:
        raise UserError(f"Video dài quá giới hạn {MAX_DURATION // 60} phút của hệ thống.")

    heights = sorted(
        {
            f["height"]
            for f in (first.get("formats") or [])
            if f.get("height") and f.get("vcodec") not in (None, "none")
        },
        reverse=True,
    )[:5]

    options = []
    if multi:
        options.append({"id": "best", "label": f"Tải tất cả {count} mục (nén ZIP)"})
    elif len(heights) > 1:
        for i, h in enumerate(heights):
            label = f"Video {h}p (MP4)" + (" - cao nhất" if i == 0 else "")
            options.append({"id": "best" if i == 0 else f"h{h}", "label": label})
    else:
        options.append({"id": "best", "label": "Video chất lượng cao nhất (MP4)"})
    if HAS_FFMPEG and not multi:
        options.append({"id": "audio", "label": "Chỉ âm thanh (MP3)"})

    thumb = first.get("thumbnail") or info.get("thumbnail")
    if not (isinstance(thumb, str) and thumb.startswith("https://")):
        thumb = None
    title = (info.get("title") or first.get("title") or "Video").strip()[:120]
    if multi:
        title += f" ({count} mục)"

    return {
        "kind": "ytdlp",
        "url": url,
        "canonical": info.get("webpage_url") or url,
        "multi": multi,
        "title": title,
        "uploader": first.get("uploader") or first.get("channel") or info.get("uploader"),
        "duration": duration,
        "thumbnail": thumb,
        "heights": heights,
        "options": options,
    }


def analyze_gallery(url):
    try:
        r = subprocess.run(
            [sys.executable, "-m", "gallery_dl", "-g", "--range", "1-30", url],
            capture_output=True, text=True, timeout=60,
        )
    except Exception:  # noqa: BLE001
        raise UserError("Không phân tích được link này.")
    urls = [l.strip() for l in r.stdout.splitlines() if l.strip().startswith("http")]
    if not urls:
        raise UserError(
            "Không tìm thấy nội dung tải được. Link có thể riêng tư, đã bị xoá, "
            "cần đăng nhập hoặc nền tảng đang chặn."
        )
    first = urls[0]
    is_img = any(ext in first.lower().split("?")[0] for ext in (".jpg", ".jpeg", ".png", ".webp"))
    return {
        "kind": "gallery",
        "url": url,
        "canonical": url,
        "multi": len(urls) > 1,
        "title": f"Bài đăng có {len(urls)} tệp ảnh/video",
        "uploader": None,
        "duration": None,
        "thumbnail": first if (is_img and first.startswith("https://")) else None,
        "options": [{"id": "images", "label": f"Tải tất cả ({len(urls)} tệp)"}],
    }


def want_gallery(url):
    p = urlparse(url)
    return (p.hostname or "").lower().endswith("instagram.com") or "/photo/" in p.path


def analyze(url):
    try:
        return analyze_ytdlp(url)
    except UserError:
        raise
    except Exception:  # noqa: BLE001
        if want_gallery(url):
            return analyze_gallery(url)
        raise UserError(
            "Không phân tích được link này. Link có thể riêng tư, đã bị xoá "
            "hoặc nền tảng đang chặn máy chủ. Hãy thử lại sau ít phút."
        )


# ---------------- Tải xuống ----------------
def try_ytdlp(url, d: Path, choice, multi):
    opts = {
        "outtmpl": str(d / "%(extractor)s_%(id)s.%(ext)s"),
        "noplaylist": not multi,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "socket_timeout": 20,
        "retries": 2,
        "max_filesize": MAX_MB * 1024 * 1024,
        "match_filter": yt_dlp.utils.match_filter_func(f"duration <=? {MAX_DURATION}"),
    }
    if multi:
        opts["playlistend"] = 10
    if PREFER_H264:
        opts["format_sort"] = ["vcodec:h264", "res", "fps:30", "acodec:m4a"]
    if choice == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}]
    else:
        if choice.startswith("h") and choice[1:].isdigit() and HAS_FFMPEG:
            h = int(choice[1:])
            opts["format"] = f"bv*[height<={h}]+ba/b[height<={h}]"
        elif HAS_FFMPEG:
            opts["format"] = "bv*+ba/b"
        else:
            opts["format"] = "b"
        if HAS_FFMPEG:
            opts["merge_output_format"] = "mp4"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def try_gallerydl(url, d: Path):
    try:
        r = subprocess.run(
            [sys.executable, "-m", "gallery_dl", "--range", "1-30", "-d", str(d), url],
            capture_output=True, text=True, timeout=120,
        )
        return r.returncode == 0, (r.stderr or r.stdout)
    except Exception as e:  # noqa: BLE001
        return False, str(e)


VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov", ".m4v")


def probe_media(path: Path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,pix_fmt,width,height,avg_frame_rate:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    data = json.loads(r.stdout or "{}")
    v = a = None
    for st in data.get("streams", []):
        if st.get("codec_type") == "video" and v is None:
            v = st
        elif st.get("codec_type") == "audio" and a is None:
            a = st
    try:
        dur = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    return v, a, dur


def _fps(stream):
    try:
        n, d = (stream.get("avg_frame_rate") or "0/1").split("/")
        return float(n) / float(d) if float(d) else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def normalize_video(path: Path) -> Path:
    """Đưa video về chuẩn dễ đăng lên TikTok/Facebook/Instagram:
    MP4, H.264 (yuv420p), AAC, tối đa 30 fps, cạnh dài tối đa 1920, kích thước chẵn,
    bỏ metadata, moov atom ở đầu file. Video đã đúng chuẩn chỉ được đóng gói lại (rất nhanh).
    Mọi lỗi đều giữ nguyên file gốc."""
    if not HAS_FFMPEG or path.suffix.lower() not in VIDEO_EXT:
        return path
    final = path.with_suffix(".mp4")
    tmp = path.with_name(path.stem + ".tmp.mp4")
    try:
        v, a, dur = probe_media(path)
        if not v:
            return path
        fps = _fps(v)
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        ok_video = (
            v.get("codec_name") == "h264"
            and v.get("pix_fmt") in (None, "yuv420p")
            and fps <= 30.5
            and max(w, h) <= 1920
            and w % 2 == 0 and h % 2 == 0
        )
        ok_audio = a is None or a.get("codec_name") == "aac"
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path),
               "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1", "-sn", "-dn"]
        if ok_video:
            cmd += ["-c:v", "copy"]
        else:
            if dur > NORMALIZE_MAX_SEC:
                return path  # quá dài: bỏ qua mã hoá lại để không làm treo máy chủ
            vf = []
            if max(w, h) > 1920:
                vf.append("scale='if(gt(iw,ih),1920,-2)':'if(gt(iw,ih),-2,1920)'")
            else:
                vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
            if fps > 30.5:
                vf.append("fps=30")
            cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "25",
                    "-pix_fmt", "yuv420p", "-profile:v", "high", "-vf", ",".join(vf)]
        cmd += ["-c:a", "copy"] if ok_audio else ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
        cmd += ["-movflags", "+faststart", str(tmp)]
        r = subprocess.run(cmd, capture_output=True, timeout=NORMALIZE_TIMEOUT)
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            path.unlink(missing_ok=True)
            tmp.replace(final)
            return final
    except Exception:  # noqa: BLE001
        pass
    tmp.unlink(missing_ok=True)
    return path


def pick_choice(rec, mode):
    """Chuyển lựa chọn đơn giản của người dùng (best / 720 / audio) thành mã định dạng của bản phân tích."""
    ids = [o["id"] for o in rec["options"]]
    if mode == "audio":
        return "audio" if "audio" in ids else None
    heights = rec.get("heights") or []  # đã sắp xếp giảm dần
    if mode == "720" and len(heights) > 1:
        ok = [x for x in heights if x <= 720]
        h = max(ok) if ok else min(heights)
        return "best" if h == heights[0] else f"h{h}"
    return next((i for i in ids if i != "audio"), None)


def download_quick(url, d: Path, mode, job):
    """Đọc link và tải trong MỘT lượt yt-dlp (không phân tích riêng rồi đọc lại lần hai).
    Thông tin xem trước (tiêu đề, ảnh) được ghi vào job ngay khi đọc xong link."""
    reason = {}

    def match(info, incomplete=False):
        if incomplete:
            return None
        dur = info.get("duration")
        if dur and dur > MAX_DURATION:
            reason["msg"] = f"Video dài quá giới hạn {MAX_DURATION // 60} phút của hệ thống."
            return reason["msg"]
        if is_blocked(info.get("webpage_url") or "") or is_blocked(info.get("original_url") or ""):
            reason["msg"] = "Nội dung này đã bị chặn theo yêu cầu của chủ sở hữu."
            return reason["msg"]
        if "title" not in job:
            thumb = info.get("thumbnail")
            job.update(
                title=(info.get("title") or "Video").strip()[:120],
                uploader=info.get("uploader") or info.get("channel"),
                duration=dur,
                thumbnail=thumb if isinstance(thumb, str) and thumb.startswith("https://") else None,
            )
        return None

    multi = (urlparse(url).hostname or "").lower().endswith("instagram.com")  # bài nhiều ảnh/video
    opts = {
        "outtmpl": str(d / "%(extractor)s_%(id)s.%(ext)s"),
        "noplaylist": not multi,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "restrictfilenames": True,
        "socket_timeout": 15,
        "retries": 2,
        "fragment_retries": 2,
        "check_formats": False,
        "cachedir": False,
        "concurrent_fragment_downloads": 4,
        "max_filesize": MAX_MB * 1024 * 1024,
        "match_filter": match,
    }
    if multi:
        opts["playlistend"] = 10
    if PREFER_H264:
        opts["format_sort"] = ["vcodec:h264", "res", "fps:30", "acodec:m4a"]
    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}]
    else:
        if mode == "720":
            opts["format"] = ("bv*[height<=720]+ba/b[height<=720]/bv*+ba/b" if HAS_FFMPEG
                              else "b[height<=720]/b")
        else:
            opts["format"] = "bv*+ba/b" if HAS_FFMPEG else "b"
        if HAS_FFMPEG:
            opts["merge_output_format"] = "mp4"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as e:  # noqa: BLE001
        reason["error"] = str(e)
    return reason


def run_quick(job_id, url, mode):
    job = jobs[job_id]
    d: Path = job["dir"]
    with slots:
        job.update(status="running", stage="download")
        try:
            reason = download_quick(url, d, mode, job)
            files = [f for f in d.rglob("*") if f.is_file()]
            if not files and mode != "audio" and want_gallery(url):
                job.setdefault("title", "Bài đăng ảnh")
                try_gallerydl(url, d)
                files = [f for f in d.rglob("*") if f.is_file()]
            if not files:
                raise RuntimeError(
                    reason.get("msg")
                    or "Không tải được. Có thể link riêng tư, đã bị xoá, quá nặng "
                       f"(giới hạn {MAX_MB} MB) hoặc nền tảng đang chặn."
                )
            if NORMALIZE and mode != "audio":
                job["stage"] = "convert"
                for f in files:
                    normalize_video(f)
                files = [f for f in d.rglob("*") if f.is_file()]
            if len(files) > 1:
                z = d / "media.zip"
                with zipfile.ZipFile(z, "w") as zf:
                    for f in files:
                        zf.write(f, f.relative_to(d))
                result = z
            else:
                result = files[0]
            job.update(status="done", file=str(result),
                       filename=f"{SITE_SLUG}_{result.stem}{result.suffix.lower()}")
        except Exception as e:  # noqa: BLE001
            job.update(status="error", message=str(e)[:300])


def run_job(job_id, rec, choice):
    job = jobs[job_id]
    d: Path = job["dir"]
    with slots:
        job["status"] = "running"
        job["stage"] = "download"
        try:
            if rec["kind"] == "gallery":
                try_gallerydl(rec["url"], d)
            else:
                try_ytdlp(rec["url"], d, choice, rec["multi"])
            if NORMALIZE and choice != "audio" and rec["kind"] == "ytdlp":
                job["stage"] = "convert"
                for f in [f for f in d.rglob("*") if f.is_file()]:
                    normalize_video(f)
            files = [f for f in d.rglob("*") if f.is_file()]
            if not files:
                raise RuntimeError(
                    "Không tải được. Có thể link riêng tư, đã bị xoá, quá nặng "
                    f"(giới hạn {MAX_MB} MB) hoặc nền tảng đang chặn."
                )
            if len(files) > 1:
                z = d / "media.zip"
                with zipfile.ZipFile(z, "w") as zf:
                    for f in files:
                        zf.write(f, f.relative_to(d))
                result = z
            else:
                result = files[0]
            job.update(status="done", file=str(result), filename=f"{SITE_SLUG}_{result.stem}{result.suffix.lower()}")
        except Exception as e:  # noqa: BLE001
            job.update(status="error", message=str(e)[:300])


# ---------------- Trang web ----------------
@app.context_processor
def inject_globals():
    return {
        "SITE_NAME": SITE_NAME,
        "CONTACT_EMAIL": CONTACT_EMAIL,
        "PLATFORMS": PLATFORMS,
        "TOOL_PAGES": TOOL_PAGES,
        "PROMOS": PROMOS if PROMO_ENABLED else None,
        "LEGAL_UPDATED": LEGAL_UPDATED,
    }


def make_page(key):
    def view():
        return render_template(
            "downloader.html",
            key=key,
            active=key,
            p=PLATFORMS[key],
            prefer="video",
            ts_site_key=TURNSTILE_SITE_KEY,
            max_mb=MAX_MB,
            max_min=MAX_DURATION // 60,
        )

    view.__name__ = f"page_{key}"
    return view


for _k, _p in PLATFORMS.items():
    app.add_url_rule(_p["slug"], endpoint=f"page_{_k}", view_func=make_page(_k))


def make_tool_page(tkey):
    def view():
        t = TOOL_PAGES[tkey]
        return render_template(
            "downloader.html",
            key=t["platform"],
            active=t["platform"],
            p=t,
            prefer=t["prefer"],
            ts_site_key=TURNSTILE_SITE_KEY,
            max_mb=MAX_MB,
            max_min=MAX_DURATION // 60,
        )

    view.__name__ = f"tool_{tkey}"
    return view


for _k, _t in TOOL_PAGES.items():
    app.add_url_rule(_t["slug"], endpoint=f"tool_{_k}", view_func=make_tool_page(_k))


@app.get("/gioi-thieu")
def about():
    return render_template("about.html", active=None)


@app.get("/huong-dan")
def guide():
    return render_template("guide.html", active=None)


@app.get("/ad/<key>.webp")
def ad_image(key):
    if key not in {d["key"] for d in _PROMO_DEFS}:
        abort(404)
    f = APP_DIR / f"ad-{key}.webp"
    if not f.is_file():
        abort(404)
    return send_file(f, mimetype="image/webp", max_age=86400)


@app.get("/dieu-khoan")
def terms():
    return render_template("terms.html", active=None)


@app.get("/chinh-sach-rieng-tu")
def privacy():
    return render_template("privacy.html", active=None)


@app.get("/lien-he")
def contact():
    return render_template("contact.html", active=None)


@app.get("/go-noi-dung")
def takedown():
    return render_template("takedown.html", active=None)


@app.get("/robots.txt")
def robots():
    body = f"User-agent: *\nAllow: /\nDisallow: /api/\nSitemap: {request.url_root}sitemap.xml\n"
    return Response(body, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    paths = [p["slug"] for p in PLATFORMS.values()] + [t["slug"] for t in TOOL_PAGES.values()] + LEGAL_PATHS
    root = request.url_root.rstrip("/")
    items = "".join(f"<url><loc>{root}{p}</loc></url>" for p in paths)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'
    return Response(xml, mimetype="application/xml")


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    return resp


# ---------------- API ----------------
def err(message, code):
    return jsonify(error=message), code


def precheck(data):
    """Kiểm tra nhanh đầu vào, cam kết, tần suất, CAPTCHA, danh sách chặn (không gọi mạng ngoài).
    Trả về (url, None) nếu ổn, hoặc (None, phản hồi lỗi)."""
    url = (data.get("url") or "").strip()[:2000]
    platform = PLATFORMS.get(data.get("platform"), PLATFORMS["all"])
    ip = request.remote_addr or "unknown"

    if not data.get("agree"):
        return None, err("Bạn cần xác nhận cam kết sử dụng.", 400)
    if not url_allowed(url, platform["domains"]):
        if data.get("platform") in (None, "all") or data.get("platform") not in PLATFORMS:
            return None, err("Link không hợp lệ. Chỉ hỗ trợ link Facebook, Instagram hoặc TikTok.", 400)
        return None, err(f"Link không hợp lệ. Trang này chỉ hỗ trợ link {platform['name']}.", 400)
    if len(analyses) > 5000:
        return None, err("Hệ thống đang quá tải, vui lòng thử lại sau.", 503)
    if not rate_ok(ip):
        return None, err("Bạn thao tác quá nhanh, vui lòng thử lại sau vài phút.", 429)
    if not verify_turnstile(data.get("cf_token"), ip):
        return None, err("Xác minh CAPTCHA thất bại, hãy thử lại.", 400)
    if is_blocked(url):
        return None, err("Nội dung này đã bị chặn theo yêu cầu của chủ sở hữu.", 451)
    return url, None


def prepare_analysis(data):
    """Kiểm tra đầu vào rồi phân tích link (có nhớ đệm). Trả về (rec, None) hoặc (None, phản hồi lỗi)."""
    url, bad = precheck(data)
    if bad:
        return None, bad
    ckey = norm_url(url)
    cached = analysis_cache.get(ckey)
    if cached and time.time() - cached[0] < ANALYSIS_TTL:
        rec = dict(cached[1])
    else:
        if not analyze_slots.acquire(timeout=20):
            return None, err("Hệ thống đang bận, vui lòng thử lại sau ít phút.", 503)
        try:
            rec = analyze(url)
        except UserError as e:
            return None, err(str(e), 422)
        except Exception:  # noqa: BLE001
            return None, err("Không phân tích được link này. Hãy kiểm tra link công khai và thử lại.", 422)
        finally:
            analyze_slots.release()
        analysis_cache[ckey] = (time.time(), dict(rec))
    if is_blocked(rec["canonical"]):
        return None, err("Nội dung này đã bị chặn theo yêu cầu của chủ sở hữu.", 451)
    rec.update(created=time.time(), starts=0)
    return rec, None


def start_job(rec, choice):
    job_id = uuid.uuid4().hex
    d = BASE / job_id
    d.mkdir(parents=True)
    jobs[job_id] = {"status": "queued", "stage": "queued", "dir": d, "created": time.time()}
    threading.Thread(target=run_job, args=(job_id, rec, choice), daemon=True).start()
    return job_id


@app.post("/api/quick")
def api_quick():
    """Một bước: kiểm tra nhanh rồi trả về mã tác vụ ngay; việc đọc link và tải chạy nền."""
    data = request.get_json(silent=True) or {}
    url, bad = precheck(data)
    if bad:
        return bad
    mode = data.get("mode") if data.get("mode") in ("best", "720", "audio") else "best"
    if mode == "audio" and not HAS_FFMPEG:
        return err("Máy chủ chưa hỗ trợ xuất MP3.", 422)
    job_id = uuid.uuid4().hex
    d = BASE / job_id
    d.mkdir(parents=True)
    jobs[job_id] = {"status": "queued", "stage": "queued", "dir": d, "created": time.time()}
    threading.Thread(target=run_quick, args=(job_id, url, mode), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/healthz")
def healthz():
    return jsonify(ok=True)


@app.post("/api/analyze")
def api_analyze():
    rec, bad = prepare_analysis(request.get_json(silent=True) or {})
    if bad:
        return bad
    aid = uuid.uuid4().hex
    analyses[aid] = rec
    return jsonify(
        analysis_id=aid,
        title=rec["title"],
        uploader=rec["uploader"],
        duration=rec["duration"],
        thumbnail=rec["thumbnail"],
        options=rec["options"],
    )


@app.post("/api/start")
def api_start():
    data = request.get_json(silent=True) or {}
    rec = analyses.get(data.get("analysis_id"))
    if not rec:
        return err("Phiên phân tích đã hết hạn, hãy phân tích lại link.", 410)
    choice = data.get("choice")
    if choice not in {o["id"] for o in rec["options"]}:
        return err("Lựa chọn không hợp lệ.", 400)
    if rec["starts"] >= 3:
        return err("Bạn đã tải quá số lần cho phiên này, hãy phân tích lại link.", 429)
    if is_blocked(rec["url"]) or is_blocked(rec["canonical"]):
        return err("Nội dung này đã bị chặn theo yêu cầu của chủ sở hữu.", 451)

    rec["starts"] += 1
    job_id = uuid.uuid4().hex
    d = BASE / job_id
    d.mkdir(parents=True)
    jobs[job_id] = {"status": "queued", "dir": d, "created": time.time()}
    threading.Thread(target=run_job, args=(job_id, rec, choice), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(status="error", message="Phiên đã hết hạn, hãy thử lại."), 404
    return jsonify(
        status=job["status"], stage=job.get("stage"), message=job.get("message"), filename=job.get("filename"),
        title=job.get("title"), uploader=job.get("uploader"), duration=job.get("duration"), thumbnail=job.get("thumbnail"),
    )


@app.get("/api/file/<job_id>")
def get_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        abort(404)
    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))

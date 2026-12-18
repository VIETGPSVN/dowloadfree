"""
Website tải video / ảnh từ link Facebook, Instagram, TikTok (v2).

Luồng: dán link -> CAPTCHA -> Phân tích (ảnh, tiêu đề, chất lượng) -> chọn chất lượng -> tải.

Chạy thử:   python app.py          -> http://localhost:8000
Chạy thật:  gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 app:app
LƯU Ý: chỉ dùng 1 worker vì danh sách phiên/tác vụ lưu trong bộ nhớ.
Cấu hình qua biến môi trường, xem file .env.example.
"""
import copy
import gzip
import hmac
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
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_REQUEST_MB", "1")) * 1024 * 1024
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
YTDLP_IMPERSONATE = os.environ.get("YTDLP_IMPERSONATE", "chrome").strip()  # Instagram có thể yêu cầu browser fingerprint

SITE_NAME = os.environ.get("SITE_NAME", "DOWLOADFREE")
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
        "tagline": "Camera hành trình, Android Box, định vị GPS chính hãng",
        "short": "Camera hành trình",
        "button": "Xem sản phẩm", "url": "https://vnautostore.com/",
        "zalo": "https://zalo.me/0971141774", "phone": "0971 141 774", "tel": "0971141774",
        "img_w": 1400, "img_h": 467, "img_m_w": 900, "img_m_h": 532,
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
        "tagline": "Định vị ô tô, xe máy, lắp đặt miễn phí toàn quốc",
        "short": "Định vị GPS ô tô",
        "button": "Xem thiết bị", "url": "https://vietgps.com.vn/",
        "zalo": "https://zalo.me/84928066006", "phone": "0928 066 006", "tel": "0928066006",
        "img_w": 1400, "img_h": 583, "img_m_w": 900, "img_m_h": 635,
        "alt": "VIETGPS, giải pháp giám sát phương tiện toàn diện: định vị ô tô, xe máy, xe tải. Hotline 0928 066 006",
    },
]
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")  # đặt để xem thống kê lượt bấm tại /thong-ke-quang-cao?token=...
ad_clicks = {}   # (thương hiệu, loại, vị trí) -> số lượt bấm (mất khi máy chủ khởi động lại; mỗi lượt vẫn có dòng AD_CLICK trong Logs)
ad_hits = {}     # ip -> [timestamp, ...]
_AD_KINDS = ("site", "zalo", "tel")
_AD_SLOTS = ("topbar", "banner", "card", "tool")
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

def _t(text):
    return text.replace("{site}", SITE_NAME)


TUTORIALS = [
    {
        "slug": "luu-video-vao-anh-iphone",
        "title": "Cách lưu video đã tải vào Ảnh trên iPhone",
        "short": "Safari lưu file vào ứng dụng Tệp. Đây là cách đưa video vào Ảnh.",
        "meta": "Hướng dẫn đưa video tải từ Safari vào ứng dụng Ảnh trên iPhone: tìm file trong Tệp rồi chọn Lưu video.",
        "intro": "Trên iPhone, Safari lưu file đã tải vào ứng dụng Tệp chứ không tự đưa vào Ảnh. Bạn chỉ cần thêm vài thao tác để video xuất hiện trong thư viện.",
        "sections": [
            {"h": "Các bước thực hiện", "ol": [
                "Mở {site} bằng <b>Safari</b>. Tránh dùng trình duyệt có sẵn trong Zalo, Messenger hay Facebook vì chúng thường chặn tải file.",
                "Dán link, bấm <b>Tải xuống</b> và chờ xử lý xong. Nếu Safari hỏi có muốn tải xuống không, hãy chọn <b>Tải xuống</b>.",
                "Chạm biểu tượng tải xuống (mũi tên trong vòng tròn) hiện trên thanh địa chỉ rồi chọn file vừa tải.",
                "Khi video mở ra, chạm nút chia sẻ (hình vuông có mũi tên đi lên) và chọn <b>Lưu video</b>.",
                "Mở ứng dụng <b>Ảnh</b>, video nằm ở mục Gần đây.",
            ]},
            {"h": "Cách khác: lấy từ ứng dụng Tệp", "ol": [
                "Mở ứng dụng <b>Tệp</b>, vào mục <b>Tải xuống</b>.",
                "Nhấn giữ file video, chọn <b>Chia sẻ</b>, rồi chọn <b>Lưu video</b>.",
            ]},
            {"h": "Không thấy nút Lưu video?", "p": [
                "Hãy tải lại video và chọn <b>Video nhẹ 720p</b>, sau đó thử lại. Nếu vẫn không được, mở trang bằng Safari thay vì ứng dụng khác.",
            ]},
        ],
    },
    {
        "slug": "luu-video-vao-thu-vien-android",
        "title": "Cách tìm video đã tải trên Android và đưa vào Thư viện",
        "short": "Video nằm trong thư mục Tải xuống. Cách tìm và chuyển sang Thư viện.",
        "meta": "Hướng dẫn tìm video đã tải trên điện thoại Android và đưa vào ứng dụng Thư viện hoặc Album.",
        "intro": "Trên Android, file tải từ trình duyệt nằm trong thư mục Tải xuống (Download). Nhiều máy hiển thị thư mục này như một album trong Thư viện, một số máy thì không.",
        "sections": [
            {"h": "Tìm file vừa tải", "ol": [
                "Chạm vào thông báo tải xong ở thanh trạng thái để mở thẳng video.",
                "Hoặc mở Chrome, chạm biểu tượng ba chấm và chọn <b>Tải xuống</b>.",
                "Hoặc mở ứng dụng <b>Tệp</b> (Files) rồi vào thư mục <b>Tải xuống</b>.",
            ]},
            {"h": "Đưa video vào Thư viện", "ol": [
                "Trong ứng dụng Tệp, vào <b>Tải xuống</b>, nhấn giữ video và chọn <b>Di chuyển</b> (hoặc <b>Sao chép</b>).",
                "Chọn thư mục <b>Movies</b> hoặc <b>DCIM</b> làm nơi lưu.",
                "Mở ứng dụng Thư viện, kéo xuống để làm mới. Nếu vẫn chưa thấy, hãy đóng hẳn rồi mở lại ứng dụng Thư viện.",
            ]},
            {"h": "Lưu ý", "p": [
                "Tên các mục trong menu có thể khác nhau tùy hãng máy (Samsung, Xiaomi, Oppo và các hãng khác). Nếu bạn mở {site} từ trình duyệt trong Zalo hay Messenger mà không tải được, hãy mở lại bằng Chrome.",
            ]},
        ],
    },
    {
        "slug": "dang-video-len-tiktok-khong-loi",
        "title": "Đăng video đã tải lên TikTok báo \"Không thể giải mã\": cách xử lý",
        "short": "Vì sao video xem được trong Thư viện nhưng TikTok vẫn báo lỗi, và cách khắc phục.",
        "meta": "Cách xử lý lỗi Không thể giải mã khi đăng video lên TikTok: nguyên nhân do mã hoá video và các cách chuyển về MP4 chuẩn.",
        "intro": "Video xem được trong Thư viện nhưng TikTok vẫn báo lỗi là chuyện khá thường gặp. Nguyên nhân thường nằm ở định dạng bên trong file, không phải ở điện thoại của bạn.",
        "sections": [
            {"h": "Vì sao xảy ra", "p": [
                "Thư viện của điện thoại phát được nhiều loại mã hoá video, còn TikTok dùng bộ giải mã phần cứng của máy nên kén hơn. Video dùng mã hoá mới (HEVC, AV1), 60 khung hình/giây hoặc độ phân giải rất cao (4K) có thể không đọc được.",
            ]},
            {"h": "{site} đã làm gì", "p": [
                "Khi tải, {site} ưu tiên bản H.264 và tự chuyển video về MP4 chuẩn (hình H.264, tiếng AAC, tối đa 30 khung hình/giây). Video dài hơn 2 phút được giữ nguyên bản gốc để không làm chậm hệ thống.",
            ]},
            {"h": "Nếu vẫn báo lỗi", "ol": [
                "Tải lại và chọn <b>Video nhẹ 720p</b>.",
                "Mở video bằng CapCut và xuất lại ở 1080p, 30 khung hình/giây.",
                "Với video dài hơn 2 phút, hãy xuất lại bằng CapCut như bước 2.",
                "Muốn kiểm tra file, cài ứng dụng MediaInfo và xem dòng <b>Format</b>: AVC (H.264) là loại TikTok đọc được dễ nhất.",
            ]},
            {"h": "Lưu ý bản quyền", "p": [
                "Chỉ đăng lại nội dung của chính bạn hoặc nội dung bạn được phép sử dụng.",
            ]},
        ],
    },
    {
        "slug": "chon-video-tot-nhat-hay-720p",
        "title": "Nên chọn Video tốt nhất hay Video nhẹ 720p?",
        "short": "So sánh các lựa chọn tải để chọn đúng cho nhu cầu của bạn.",
        "meta": "So sánh Video tốt nhất, Video nhẹ 720p và Chỉ MP3 khi tải video để chọn đúng theo dung lượng, tốc độ và nhu cầu đăng lại.",
        "intro": "{site} có ba lựa chọn khi tải. Mỗi lựa chọn hợp với một nhu cầu khác nhau.",
        "sections": [
            {"h": "Video tốt nhất", "p": [
                "Lấy chất lượng cao nhất mà bài đăng có. Hợp khi bạn muốn lưu trữ hoặc xem trên màn hình lớn. File nặng hơn và tải lâu hơn.",
            ]},
            {"h": "Video nhẹ 720p", "p": [
                "Dung lượng nhỏ hơn, tải nhanh hơn và ít gặp lỗi khi đăng lên các nền tảng. Hợp với video xem trên điện thoại. Nếu video gốc không có bản từ 720p trở xuống, {site} dùng bản tốt nhất có sẵn.",
            ]},
            {"h": "Chỉ MP3", "p": [
                "Chỉ lấy phần âm thanh, hợp với nhạc, bài nói chuyện hoặc làm nhạc nền. Lựa chọn này không áp dụng cho bài đăng chỉ có ảnh.",
            ]},
            {"h": "Gợi ý nhanh", "ol": [
                "Muốn lưu để xem lại: chọn <b>Video tốt nhất</b>.",
                "Muốn đăng lại lên TikTok, Facebook, Instagram: thử <b>Video tốt nhất</b>, nếu báo lỗi thì chọn <b>Video nhẹ 720p</b>.",
                "Mạng yếu hoặc điện thoại gần đầy bộ nhớ: chọn <b>Video nhẹ 720p</b>.",
            ]},
        ],
    },
]
for _tu in TUTORIALS:
    _tu["title"] = _t(_tu["title"]); _tu["intro"] = _t(_tu["intro"]); _tu["short"] = _t(_tu["short"]); _tu["meta"] = _t(_tu["meta"])
    for _se in _tu["sections"]:
        _se["h"] = _t(_se["h"])
        _se["p"] = [_t(x) for x in _se.get("p", [])]
        _se["ol"] = [_t(x) for x in _se.get("ol", [])]

FAQS = [(q, _t(a)) for q, a in [
    ("Dịch vụ này có miễn phí không?",
     "Có, bạn không cần tạo tài khoản hay cài phần mềm. Để hệ thống ổn định và công bằng cho mọi người, mỗi người có giới hạn số lượt trong một khoảng thời gian ngắn."),
    ("Video tải về được lưu ở đâu? Làm sao để thấy trong Thư viện hoặc Ảnh?",
     "Trên Android, file nằm trong thư mục Tải xuống. Trên iPhone, Safari lưu vào ứng dụng Tệp. Xem hướng dẫn: <a href=\"/huong-dan/luu-video-vao-anh-iphone\">lưu vào Ảnh trên iPhone</a> và <a href=\"/huong-dan/luu-video-vao-thu-vien-android\">đưa vào Thư viện trên Android</a>."),
    ("Đăng video lên TikTok, Facebook, Instagram có bị báo lỗi không?",
     "{site} lưu video thành MP4 chuẩn (hình H.264, tiếng AAC, tối đa 30 khung hình/giây) nên thường đăng được ngay. Nếu vẫn báo lỗi, xem <a href=\"/huong-dan/dang-video-len-tiktok-khong-loi\">cách xử lý lỗi không thể giải mã</a>."),
    ("Tại sao link của tôi không tải được?",
     "Thường do bài đăng ở chế độ riêng tư, đã bị xoá, yêu cầu đăng nhập, quá dài hoặc quá nặng so với giới hạn. Chúng tôi chỉ hỗ trợ nội dung công khai."),
    ("Bấm Tải xuống mà không thấy file về máy?",
     "Hãy mở {site} bằng Chrome hoặc Safari thay vì trình duyệt có sẵn trong Zalo, Messenger, Facebook vì loại này thường chặn tải file. Nếu file chưa tự tải, bấm nút <b>Tải về</b> màu vàng hiện ra sau khi xử lý xong."),
    ("Có tải được video riêng tư không?",
     "Không. {site} chỉ hỗ trợ nội dung công khai và không yêu cầu bạn đăng nhập hay cung cấp tài khoản."),
    ("Nên chọn Video tốt nhất hay Video nhẹ 720p?",
     "Chọn bản tốt nhất để lưu trữ, chọn bản nhẹ 720p để tải nhanh hơn và ít lỗi khi đăng lại. Xem chi tiết: <a href=\"/huong-dan/chon-video-tot-nhat-hay-720p\">so sánh các lựa chọn tải</a>."),
    ("Tại sao có video phải chờ lâu hơn?",
     "Video đã đúng chuẩn thì lưu gần như ngay. Video dùng mã hoá khác hoặc 60 khung hình/giây cần được chuyển về chuẩn trên nên mất thêm từ vài chục giây. Video quá dài sẽ được giữ nguyên bản gốc để không làm chậm hệ thống."),
    ("File có bị lưu trên máy chủ không?",
     "Chúng tôi không lưu trữ nội dung. File chỉ tồn tại tạm thời để bạn tải về và tự động bị xoá sau 15 phút."),
    ("Tôi có được đăng lại nội dung đã tải không?",
     "Chỉ khi bạn là chủ sở hữu hoặc được chủ sở hữu cho phép. Xem thêm <a href=\"/dieu-khoan\">Điều khoản sử dụng</a>. Nếu bạn là chủ sở hữu và muốn chặn nội dung của mình, hãy dùng trang <a href=\"/go-noi-dung\">Yêu cầu gỡ nội dung</a>."),
]]

LEGAL_PATHS = ["/gioi-thieu", "/huong-dan", "/hoi-dap", "/dieu-khoan", "/chinh-sach-rieng-tu", "/lien-he", "/go-noi-dung"]

jobs = {}      # job_id -> thông tin tác vụ tải
analyses = {}  # analysis_id -> kết quả phân tích
analysis_cache = {}  # link chuẩn hoá -> (thời điểm, kết quả)
hits = {}      # ip -> [timestamp, ...]
warm_hits = {}  # ip -> [timestamp, ...] (giới hạn riêng cho việc "làm nóng" link)
info_cache = {}    # link chuẩn hoá -> {"t", "info", "error", "event"}: thông tin link đã đọc, dùng lại cho lần tải
result_cache = {}  # (link chuẩn hoá, kiểu tải) -> job_id: dùng lại file đã tải xong hoặc tác vụ đang chạy
INFO_TTL = int(os.environ.get("INFO_TTL", "600"))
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
            for ip in list(warm_hits):
                warm_hits[ip] = [t for t in warm_hits[ip] if now - t < RATE_WINDOW]
                if not warm_hits[ip]:
                    del warm_hits[ip]
            for k in [k for k, e in info_cache.items() if now - e["t"] > INFO_TTL]:
                del info_cache[k]
            for k in [k for k, jid in result_cache.items() if jid not in jobs]:
                del result_cache[k]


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
        "impersonate": YTDLP_IMPERSONATE or None,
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


def instagram_error_hint(message):
    """Chuẩn hoá lỗi Instagram thành hướng dẫn rõ ràng; không tìm cách vượt xác thực."""
    text = (message or "").lower()
    if any(x in text for x in ("rate-limit", "rate limit", "rate_limit", "too many requests", "429", "exceeded the rate-limit")):
        return ("Instagram đang giới hạn số yêu cầu ẩn danh từ máy chủ DOWLOADFREE. "
                "Đây không phải lỗi link. Vui lòng chờ một thời gian rồi thử lại; "
                "nếu vẫn lỗi, hãy tải nội dung bằng chức năng chính thức của Instagram.")
    if any(x in text for x in ("redirected to the login", "login required", "requires login", "log in", "login", "checkpoint", "challenge", "401", "403")):
        return ("Instagram yêu cầu đăng nhập hoặc xác minh để xem nội dung này. "
                "DOWLOADFREE chỉ hỗ trợ bài đăng công khai mà máy chủ có thể truy cập "
                "khi chưa đăng nhập; công cụ không vượt qua xác thực hay quyền riêng tư.")
    if any(x in text for x in ("private", "not found", "does not exist", "404")):
        return "Không tìm thấy bài đăng công khai. Link có thể sai, đã bị xoá hoặc nội dung không công khai."
    return ""


def analyze_gallery(url):
    try:
        r = subprocess.run(
            [sys.executable, "-m", "gallery_dl", "-g", "--range", "1-30", url],
            capture_output=True, text=True, timeout=45,
        )
    except subprocess.TimeoutExpired:
        raise UserError("Instagram phản hồi quá lâu. Vui lòng thử lại sau.")
    except Exception:  # noqa: BLE001
        raise UserError("Không thể kiểm tra link Instagram lúc này. Vui lòng thử lại sau.")
    urls = [l.strip() for l in r.stdout.splitlines() if l.strip().startswith("http")]
    if not urls:
        detail = (r.stderr or "") + "\n" + (r.stdout or "")
        hint = instagram_error_hint(detail)
        if hint:
            raise UserError(hint)
        raise UserError(
            "Không tìm thấy nội dung tải được. Hãy kiểm tra bài đăng còn tồn tại và được công khai. "
            "Nếu Instagram đang giới hạn máy chủ, vui lòng thử lại sau."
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
    except Exception as ex:  # noqa: BLE001
        if want_gallery(url):
            # Thử đúng một extractor dự phòng cho bài Instagram công khai.
            # Một số bài mà yt-dlp không phân tích được vẫn có thể được gallery-dl đọc.
            # Nếu nền tảng thực sự yêu cầu đăng nhập/xác minh, analyze_gallery sẽ trả thông báo phù hợp.
            try:
                return analyze_gallery(url)
            except UserError:
                raise
            except Exception:
                hint = instagram_error_hint(str(ex))
                if hint:
                    raise UserError(hint)
                raise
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
        "impersonate": YTDLP_IMPERSONATE or None,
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
            [sys.executable, "-m", "gallery_dl", "--no-mtime", "--range", "1-30", "-d", str(d), url],
            capture_output=True, text=True, timeout=180,
        )
        return r.returncode == 0, (r.stderr or r.stdout or "").strip()[-1200:]
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def completed_download_files(directory: Path):
    """Bỏ qua file rỗng và file tải dở, tránh báo thành công với .part/.ytdl."""
    partial_suffixes = (".part", ".ytdl", ".temp", ".tmp", ".aria2")
    found = []
    for f in directory.rglob("*"):
        if not f.is_file() or f.name.endswith(partial_suffixes):
            continue
        try:
            if f.stat().st_size > 0:
                found.append(f)
        except OSError:
            continue
    return found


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


def moov_first(path: Path) -> bool:
    """True nếu moov (chỉ mục phát) nằm trước mdat: file phát/đăng ngay được, không cần đóng gói lại."""
    try:
        total = path.stat().st_size
        with open(path, "rb") as f:
            pos = 0
            while pos + 8 <= total:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size, typ = int.from_bytes(hdr[:4], "big"), hdr[4:8]
                if size == 1:
                    size = int.from_bytes(f.read(8), "big")
                elif size == 0:
                    size = total - pos
                if typ == b"moov":
                    return True
                if typ == b"mdat":
                    return False
                if size < 8:
                    break
                pos += size
    except OSError:
        pass
    return False


def _src_ok(src) -> bool:
    """Thông tin định dạng mà yt-dlp đã biết có cho thấy file chắc chắn đúng chuẩn không (khỏi phải ffprobe)."""
    if not src:
        return False
    v, a = str(src.get("vcodec") or "").lower(), str(src.get("acodec") or "").lower()
    fps, w, h = src.get("fps"), src.get("width"), src.get("height")
    if not (v.startswith("avc") or v.startswith("h264")):
        return False
    if not (a.startswith("mp4a") or a.startswith("aac")):
        return False
    if not isinstance(fps, (int, float)) or fps > 30.5:
        return False
    if not (isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0):
        return False
    if max(w, h) > 1920 or w % 2 or h % 2:
        return False
    return src.get("dynamic_range") in (None, "SDR")


def normalize_video(path: Path, src=None) -> Path:
    """Đưa video về chuẩn dễ đăng lên TikTok/Facebook/Instagram:
    MP4, H.264 (yuv420p), AAC, tối đa 30 fps, cạnh dài tối đa 1920, kích thước chẵn,
    bỏ metadata, moov atom ở đầu file. Video đã đúng chuẩn chỉ được đóng gói lại (rất nhanh).
    Mọi lỗi đều giữ nguyên file gốc."""
    if not HAS_FFMPEG or path.suffix.lower() not in VIDEO_EXT:
        return path
    final = path.with_suffix(".mp4")
    tmp = path.with_name(path.stem + ".tmp.mp4")
    known_ok = path.suffix.lower() == ".mp4" and _src_ok(src)
    if known_ok and moov_first(path):
        return path  # đã đúng chuẩn và sẵn sàng phát: không chạy ffprobe/ffmpeg, tiết kiệm CPU và thời gian
    try:
        if known_ok:
            ok_video = ok_audio = True  # chỉ cần chuyển moov lên đầu file (đóng gói lại, không mã hoá)
            w = h = 0
            fps = 0.0
            dur = 0.0
        else:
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


def _is_multi(url):
    return (urlparse(url).hostname or "").lower().endswith("instagram.com")  # bài nhiều ảnh/video


def extract_cached(url, wait=True):
    """Đọc thông tin link đúng MỘT lần và nhớ INFO_TTL giây. Ai đến sau (kể cả lúc người dùng bấm Tải xuống
    khi link đang được 'làm nóng') sẽ dùng lại kết quả hoặc chờ kết quả đang đọc dở, không đọc lại."""
    key = norm_url(url)
    with lock:
        e = info_cache.get(key)
        if e and time.time() - e["t"] > INFO_TTL:
            e = None
        owner = e is None
        if owner:
            if len(info_cache) > 300:
                for k in sorted(info_cache, key=lambda k: info_cache[k]["t"])[:50]:
                    info_cache.pop(k, None)
            e = {"t": time.time(), "info": None, "error": None, "event": threading.Event()}
            info_cache[key] = e
    if owner:
        opts = {"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 15, "retries": 2,
                "check_formats": False, "cachedir": False, "skip_download": True, "ignore_no_formats_error": True,
                "impersonate": YTDLP_IMPERSONATE or None,
                "noplaylist": not _is_multi(url)}
        if _is_multi(url):
            opts["playlistend"] = 10
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                e["info"] = ydl.extract_info(url, download=False)
        except Exception as ex:  # noqa: BLE001
            e["error"] = str(ex)
        finally:
            e["event"].set()
            if e["error"]:
                with lock:
                    if info_cache.get(key) is e:
                        info_cache.pop(key, None)  # lỗi không nhớ lại: lần sau thử lại từ đầu
    elif wait:
        e["event"].wait(timeout=150)
    return e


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
        job["src"] = {k: info.get(k) for k in ("vcodec", "acodec", "fps", "width", "height", "dynamic_range", "ext")}
        if "title" not in job:
            thumb = info.get("thumbnail")
            job.update(
                title=(info.get("title") or "Video").strip()[:120],
                uploader=info.get("uploader") or info.get("channel"),
                duration=dur,
                thumbnail=thumb if isinstance(thumb, str) and thumb.startswith("https://") else None,
            )
        return None

    multi = _is_multi(url)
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
        "concurrent_fragment_downloads": 6,
        "impersonate": YTDLP_IMPERSONATE or None,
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
    entry = extract_cached(url)
    if entry["error"] and entry["info"] is None:
        reason["error"] = entry["error"]  # lỗi đã rõ từ lần đọc đầu (riêng tư, đã xoá...): không đọc lại lần hai
        return reason
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            if entry["info"] is not None:
                try:
                    ydl.process_ie_result(copy.deepcopy(entry["info"]), download=True)  # dùng lại thông tin đã đọc
                except Exception:  # noqa: BLE001
                    ydl.download([url])  # thông tin có thể đã cũ (link hết hạn): đọc lại một lần
            else:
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
            files = completed_download_files(d)
            gallery_error = ""
            # Instagram: thử gallery-dl đúng một lần nếu yt-dlp không tạo được file.
            # Đây là extractor dự phòng cho nội dung công khai, không dùng cookie hay vượt xác thực.
            if want_gallery(url) and mode != "audio" and not files:
                for f in list(d.rglob("*")):
                    if f.is_file() and f.name.endswith((".part", ".ytdl", ".temp", ".tmp", ".aria2")):
                        f.unlink(missing_ok=True)
                ok, gallery_error = try_gallerydl(url, d)
                files = completed_download_files(d)
            if not files:
                detail = gallery_error or reason.get("error") or reason.get("msg")
                hint = instagram_error_hint(detail) if want_gallery(url) else ""
                raise RuntimeError(
                    hint or "Không tải được nội dung này. Có thể link riêng tư, đã bị xoá, "
                    "nền tảng đang giới hạn truy cập hoặc định dạng không được hỗ trợ. "
                    "Hãy kiểm tra link công khai và thử lại sau."
                )
            if NORMALIZE and mode != "audio":
                job["stage"] = "convert"
                src = job.get("src") if len(files) == 1 else None
                for f in files:
                    normalize_video(f, src)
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
    """Tải nội dung theo extractor đã phân tích; có dự phòng Instagram công khai."""
    job = jobs[job_id]
    d: Path = job["dir"]
    with slots:
        job["status"] = "running"
        job["stage"] = "download"
        try:
            download_error = ""
            if rec["kind"] == "gallery":
                ok, download_error = try_gallerydl(rec["url"], d)
                files = completed_download_files(d)
                # Nếu gallery-dl tải lỗi hoặc không tạo file, thử yt-dlp một lần.
                if not files:
                    ok2, err2 = try_ytdlp(rec["url"], d, choice, rec["multi"])
                    download_error = "\n".join(x for x in (download_error, err2) if x)
                    files = completed_download_files(d)
            else:
                ok, download_error = try_ytdlp(rec["url"], d, choice, rec["multi"])
                files = completed_download_files(d)
                # Instagram: thử gallery-dl đúng một lần nếu yt-dlp không tạo file.
                if want_gallery(rec["url"]) and choice != "audio" and not files:
                    ok2, err2 = try_gallerydl(rec["url"], d)
                    download_error = "\n".join(x for x in (download_error, err2) if x)
                    files = completed_download_files(d)

            if not files:
                hint = instagram_error_hint(download_error) if want_gallery(rec["url"]) else ""
                raise RuntimeError(
                    hint or (download_error[-500:] if download_error else
                    "Không tải được. Có thể link riêng tư, đã bị xoá, quá nặng "
                    f"(giới hạn {MAX_MB} MB) hoặc nền tảng đang chặn.")
                )

            # Chỉ xử lý các file hoàn chỉnh, tránh đóng gói file .part/.ytdl.
            if NORMALIZE and choice != "audio" and rec["kind"] == "ytdlp":
                job["stage"] = "convert"
                for f in files:
                    normalize_video(f)
                files = completed_download_files(d)

            if len(files) > 1:
                z = d / "media.zip"
                with zipfile.ZipFile(z, "w") as zf:
                    for f in files:
                        if f != z:
                            zf.write(f, f.relative_to(d))
                result = z
            else:
                result = files[0]
            job.update(status="done", file=str(result),
                       filename=f"{SITE_SLUG}_{result.stem}{result.suffix.lower()}")
        except Exception as e:  # noqa: BLE001
            job.update(status="error", message=str(e)[:500])


# ---------------- Trang web ----------------
@app.context_processor
def inject_globals():
    return {
        "SITE_NAME": SITE_NAME,
        "CONTACT_EMAIL": CONTACT_EMAIL,
        "PLATFORMS": PLATFORMS,
        "TOOL_PAGES": TOOL_PAGES,
        "TUTORIALS": TUTORIALS,
        "FAQS": FAQS,
        "YEAR": time.localtime().tm_year,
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
    base_key = key[:-2] if key.endswith("-m") else key  # "-m" = bản cắt riêng cho điện thoại
    if base_key not in {d["key"] for d in _PROMO_DEFS}:
        abort(404)
    f = APP_DIR / f"ad-{key}.webp"
    if not f.is_file():
        abort(404)
    return send_file(f, mimetype="image/webp", max_age=86400)


@app.get("/huong-dan/<slug>")
def tutorial(slug):
    t = next((x for x in TUTORIALS if x["slug"] == slug), None)
    if not t:
        abort(404)
    return render_template("tutorial.html", active=None, t=t)


@app.get("/hoi-dap")
def faq():
    return render_template("faq.html", active=None)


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


@app.post("/api/adclick")
def api_adclick():
    """Ghi nhận lượt bấm quảng cáo (gửi bằng sendBeacon, không làm chậm việc mở link)."""
    data = request.get_json(silent=True) or {}
    key, kind, slot = data.get("key"), data.get("kind"), data.get("slot")
    ip = request.remote_addr or "unknown"
    now = time.time()
    with lock:
        arr = [t for t in ad_hits.get(ip, []) if now - t < RATE_WINDOW]
        ok = len(arr) < 120
        if ok:
            arr.append(now)
        ad_hits[ip] = arr
    if ok and key in {d["key"] for d in _PROMO_DEFS} and kind in _AD_KINDS and slot in _AD_SLOTS:
        with lock:
            ad_clicks[(key, kind, slot)] = ad_clicks.get((key, kind, slot), 0) + 1
        print(f"AD_CLICK {key} {kind} {slot}", flush=True)
    return ("", 204)


@app.get("/thong-ke-quang-cao")
def ad_stats():
    tok = request.args.get("token", "")
    if not ADMIN_TOKEN or not hmac.compare_digest(tok.encode(), ADMIN_TOKEN.encode()):
        abort(404)
    with lock:
        rows = sorted(ad_clicks.items())
    names = {"site": "Xem sản phẩm", "zalo": "Zalo", "tel": "Gọi điện"}
    slots = {"topbar": "Thanh trên cùng", "banner": "Banner", "card": "Thẻ (điện thoại)", "tool": "Trong lúc tải"}
    body = "".join(f"<tr><td>{k.upper()}</td><td>{names[kd]}</td><td>{slots[sl]}</td><td>{n}</td></tr>" for (k, kd, sl), n in rows)
    total = {}
    for (k, kd, sl), n in rows:
        total[k] = total.get(k, 0) + n
    tot = "".join(f"<li><b>{k.upper()}</b>: {n} lượt bấm</li>" for k, n in sorted(total.items())) or "<li>Chưa có lượt bấm nào.</li>"
    html = ("<!doctype html><meta charset=utf-8><meta name=robots content=noindex><title>Thống kê quảng cáo</title>"
            "<body style='font:16px/1.6 system-ui;max-width:720px;margin:32px auto;padding:0 16px'>"
            "<h1>Thống kê lượt bấm quảng cáo</h1><ul>" + tot + "</ul>"
            "<table border=1 cellpadding=8 cellspacing=0 style='border-collapse:collapse;width:100%'>"
            "<tr><th>Thương hiệu</th><th>Nút</th><th>Vị trí</th><th>Lượt</th></tr>" + body + "</table>"
            "<p style='color:#666'>Số liệu tính từ lần khởi động gần nhất của máy chủ. Mỗi lượt bấm cũng có một dòng AD_CLICK trong Logs của Render.</p>")
    resp = Response(html, mimetype="text/html")
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@app.get("/robots.txt")
def robots():
    body = f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /thong-ke-quang-cao\nSitemap: {request.url_root}sitemap.xml\n"
    return Response(body, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    paths = [p["slug"] for p in PLATFORMS.values()] + [t["slug"] for t in TOOL_PAGES.values()] + LEGAL_PATHS + ["/huong-dan/" + t["slug"] for t in TUTORIALS]
    root = request.url_root.rstrip("/")
    from xml.sax.saxutils import escape
    items = "".join(f"<url><loc>{escape(root + p)}</loc></url>" for p in dict.fromkeys(paths))
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'
    return Response(xml, mimetype="application/xml")


@app.errorhandler(404)
def not_found(_error):
    return render_template("error.html", code=404, heading="Không tìm thấy trang",
                           message="Địa chỉ bạn truy cập không tồn tại hoặc đã được thay đổi."), 404


@app.errorhandler(500)
def server_error(_error):
    return render_template("error.html", code=500, heading="Hệ thống đang gặp sự cố",
                           message="Vui lòng thử lại sau ít phút. Nếu lỗi tiếp diễn, hãy liên hệ với chúng tôi."), 500


@app.after_request
def security_headers(resp):
    # Headers an toàn cơ bản; HSTS chỉ bật khi request thực sự chạy HTTPS.
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    if request.is_secure:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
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


@app.after_request
def compress(resp):
    """Nén gzip trang web và JSON: tải trang nhanh hơn trên mạng di động."""
    if (resp.status_code == 200 and not resp.direct_passthrough and "Content-Encoding" not in resp.headers
            and "gzip" in request.headers.get("Accept-Encoding", "")
            and resp.mimetype in ("text/html", "application/json", "application/xml", "text/plain")):
        data = resp.get_data()
        if len(data) > 1024:
            resp.set_data(gzip.compress(data, 5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Vary"] = "Accept-Encoding"
    return resp


def warm_ok(ip):
    now = time.time()
    with lock:
        arr = [t for t in warm_hits.get(ip, []) if now - t < RATE_WINDOW]
        if len(arr) >= RATE_LIMIT * 2:
            warm_hits[ip] = arr
            return False
        arr.append(now)
        warm_hits[ip] = arr
        return True


def _warm_worker(url):
    if not analyze_slots.acquire(blocking=False):  # máy đang bận: bỏ qua, không xếp hàng
        return
    try:
        extract_cached(url, wait=False)
    except Exception:  # noqa: BLE001
        pass
    finally:
        analyze_slots.release()


@app.post("/api/warm")
def api_warm():
    """Làm nóng: đọc trước thông tin link ngay khi người dùng dán, để lúc bấm Tải xuống không phải chờ đọc link."""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()[:2000]
    platform = PLATFORMS.get(data.get("platform"), PLATFORMS["all"])
    if not url_allowed(url, platform["domains"]) or is_blocked(url) or not warm_ok(request.remote_addr or "unknown"):
        return jsonify(ok=False)
    threading.Thread(target=_warm_worker, args=(url,), daemon=True).start()
    return jsonify(ok=True)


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
    key = (norm_url(url), mode)
    with lock:
        old_id = result_cache.get(key)
        old = jobs.get(old_id) if old_id else None
        if old and (old["status"] in ("queued", "running")
                    or (old["status"] == "done" and Path(old["file"]).exists() and time.time() - old["created"] < TTL - 120)):
            return jsonify(job_id=old_id)  # cùng link, cùng kiểu: dùng lại tác vụ đang chạy hoặc file vừa tải xong
    job_id = uuid.uuid4().hex
    d = BASE / job_id
    d.mkdir(parents=True)
    jobs[job_id] = {"status": "queued", "stage": "queued", "dir": d, "created": time.time()}
    with lock:
        result_cache[key] = job_id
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

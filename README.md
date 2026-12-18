# DOWLOADFREE – bản hoàn thiện V5

## Thành phần
- Flask web app: `app.py`
- Giao diện: `base.html`, `downloader.html` và các template nội dung
- Banner desktop/mobile: `ad-vnauto.webp`, `ad-vnauto-m.webp`, `ad-vietgps.webp`, `ad-vietgps-m.webp`
- `requirements.txt`: thư viện Python, gồm curl-cffi để hỗ trợ browser impersonation cho Instagram
- `render.yaml`: cấu hình triển khai Render
- `.env.example`: biến môi trường mẫu

## Chạy local
```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python app.py
```
Mở `http://127.0.0.1:8000`.

Cần cài FFmpeg trên máy để chuẩn hóa video. Gallery-dl và yt-dlp được cài qua requirements.

## Triển khai Render
1. Đưa toàn bộ nội dung thư mục này lên GitHub.
2. Tạo Web Service trên Render từ repository (hoặc dùng Blueprint với `render.yaml`).
3. Kiểm tra các biến môi trường bí mật: `CONTACT_EMAIL`, `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET`.
4. Tạo cặp khóa Cloudflare Turnstile cho đúng hostname trước khi bật CAPTCHA.
5. Sau deploy, kiểm tra `/healthz`, `/robots.txt`, `/sitemap.xml`, các trang chính sách và luồng tải.

## Lưu ý vận hành quan trọng
- App lưu phiên và tác vụ trong RAM; chạy đúng **1 Gunicorn worker**. Không tăng `-w` nếu chưa chuyển state sang Redis/DB.
- Thư mục file tạm mặc định `/tmp/dl_jobs`; file tạm có thể mất khi Render khởi động lại hoặc deploy.
- `ADMIN_TOKEN` bảo vệ `/thong-ke-quang-cao?token=...`; không chia sẻ URL thống kê.
- Nên cấu hình Turnstile, email hỗ trợ thật và theo dõi Logs trước khi quảng bá rộng.
- Chỉ tải nội dung công khai mà người dùng có quyền sử dụng. Không dùng dịch vụ để vượt xác thực, paywall hoặc cơ chế kiểm soát truy cập.
- Chính sách pháp lý trong website là nội dung vận hành mẫu, cần rà soát theo mô hình kinh doanh và luật áp dụng trước khi công bố.

## Kiểm tra nhanh
```bash
python -m py_compile app.py
```


## Xử lý lỗi Instagram và giới hạn truy cập
Bản này bổ sung `curl-cffi` và cấu hình yt-dlp dùng `impersonate=chrome` theo mặc định để cải thiện khả năng truy xuất bài đăng công khai. Nếu Instagram yêu cầu đăng nhập, xác minh hoặc giới hạn IP máy chủ, công cụ vẫn có thể không tải được; không có cách bảo đảm tải mọi liên kết. Không dùng cookie cá nhân hoặc tìm cách vượt quyền riêng tư/đăng nhập.

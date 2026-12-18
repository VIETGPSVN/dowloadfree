# DOWLOADFREE – bản V9 khôi phục extractor dự phòng Instagram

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
Bản V9 giữ cấu hình `curl-cffi` và `impersonate=chrome`, đồng thời khôi phục một lần thử dự phòng bằng `gallery-dl` khi `yt-dlp` không đọc/tải được Instagram. Một số bài công khai có thể hoạt động lại nếu hai extractor có kết quả khác nhau. Nếu Instagram thực sự yêu cầu đăng nhập, xác minh hoặc giới hạn IP máy chủ, công cụ vẫn không thể tải; không dùng cookie cá nhân hoặc tìm cách vượt quyền riêng tư/đăng nhập.

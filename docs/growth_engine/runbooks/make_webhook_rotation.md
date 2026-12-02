# Đổi hoặc sửa webhook Make production

Ba biến `GE_MAKE_WEBHOOK_URL_PAGE_A`, `GE_MAKE_WEBHOOK_URL_PAGE_B` và `GE_MAKE_WEBHOOK_URL_IG_VENHO` trong `~/venho/secrets/growth-engine.env` phải cùng trỏ vào webhook **Growth Agent FB IG**. Webhook này gắn với scenario production 5868920, và scenario tự định tuyến theo `channel_key`.

Repo chỉ lưu sha256 của URL, trong `config/projects/venho_hotel/growth_engine/make_webhooks.json`:
- `production_sha256`: webhook production đã được duyệt.
- `test_sha256`: các webhook TEST, ví dụ `venho-growth-test` của scenario 6924867.

`venho-engine doctor` và `cutover-ops preflight` báo **FAIL** khi có một route trùng webhook TEST, không khớp `production_sha256`, hoặc khi `production_sha256` còn trống.

**Không** in URL ra log hay chat, **không** Run once, **không** bật scenario TEST.

## Các bước (ngoài 08:30–09:30 ICT)

1. Trên Make, mở Webhooks → **Growth Agent FB IG** → Copy address.
2. Ghi URL vào file env:
   ```bash
   ssh -t asus-server 'python3 ~/venho/growth-engine/current/ops/asus-server/growth-engine/set-production-make-webhook.py set'
   ```
   Script:
   - Nhận URL qua ô nhập ẩn.
   - Từ chối URL sai dạng `https://hook.us2.make.com/<id>`, hoặc URL trùng webhook TEST.
   - In 4 ký tự cuối và sha256 của URL, rồi chờ gõ `YES`.
   - Backup env (mode 600), ghi đúng 3 dòng, rồi restart API và 2 worker.
3. Chép sha256 vừa in vào `production_sha256`. Nếu webhook cũ bị bỏ, chuyển hash cũ sang `test_sha256`. Sau đó commit và deploy.
4. Kiểm tra đường đi mà không đăng bài:
   ```bash
   ssh asus-server 'python3 ~/venho/growth-engine/current/ops/asus-server/growth-engine/set-production-make-webhook.py probe'
   ```
   Kết quả đúng:
   - Lệnh trả `HTTP 200 'Accepted'`.
   - History của scenario 5868920 có đúng 1 lượt mới, dừng ở filter **v2 production common**.
   - Không có lượt gọi `authorize` và không có bài nào được đăng.
5. Sau khi deploy, chạy `venho-engine doctor`; mục **Make webhook production** phải PASS.

## Sự cố 02/12/2026

Từ ít nhất 11/11, cả 3 route production trỏ vào webhook TEST, và scenario TEST đang tắt.
- Make vẫn trả `Accepted` vì chỉ xếp lượt gửi vào hàng đợi của webhook TEST: 6 lượt trong khoảng 09:00–09:25.
- Không có lượt `authorize` nào tới server, nên bài 09:00 hết hạn lúc 09:30.

Bước kiểm tra trước cutover lúc đó chỉ so tên route (`make_route_ref`), không so giá trị URL. Bộ kiểm sha256 ở trên được thêm để vá lỗ hổng này.

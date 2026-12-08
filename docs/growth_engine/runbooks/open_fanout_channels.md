# Mở fb_venho + ig_venho bằng fan-out

Dùng khi fb_hanoi đang chạy một mình (`LIVE_MANUAL`, pause=0) và cần đăng cùng bài lên Page B + Instagram.
Wrapper `cutover-window.sh` cố định ngày 11/2026 nên không dùng được; quy trình này gọi trực tiếp các lệnh bên dưới.

## Quy tắc

- Không chạy gì trong khung 08:30–09:30 ICT. Lệnh `cutover-ops` có hành động tự chặn khung này.
- Chỉ bắt đầu sau khi slot gần nhất đã đăng xong và `status` của slot đó báo `PUBLISHED`. Phải xong trước 08:30 của slot kế tiếp.
- Không Run once/Replay trên Make, không retry kết quả `UNKNOWN`, không in secret/URL webhook.
- Mỗi bước phải PASS rồi mới làm bước sau. FAIL thì dừng và chạy phần Rollback.

```bash
root="$HOME/venho/growth-engine/current"
engine="$root/ops/asus-server/growth-engine/run-with-legacy-provider-env.sh"
channel() {
  systemd-run --user --pipe --wait --collect --quiet \
    --property="EnvironmentFile=$HOME/venho/secrets/growth-engine.env" \
    "$root/.venv/bin/python" "$root/ops/asus-server/growth-engine/manage-production-channels.py" \
    set-enabled --channel "$@"
}
NEXT=2026-12-11   # slot 09:00 kế tiếp
```

## Cách fan-out hoạt động

- Lượt tạo bài (thứ Hai + fast lane) chỉ tạo bài cho fb_hanoi. Job `fan-out` của jobs lane (2 phút/lần) chép bài fb_hanoi của mọi slot tương lai sang fb_venho và ig_venho.
  - Bản chép dùng cùng package và cùng caption (kể cả bản Harry đã sửa tay).
  - Facebook dùng chung ảnh. Instagram render `instagram_photo_v1` (4:5) từ cùng ảnh gốc.
  - Không gọi AI. QC ảnh IG được kế thừa từ QC của ảnh gốc.
- **Duyệt theo bundle.** Một lần duyệt trên VENHO OS gửi cả 3 delivery của slot.
  - Engine từ chối nếu thiếu fb_hanoi, nếu fb_hanoi đã đổi revision, hoặc nếu thiếu một bản chép đang chờ duyệt.
  - Mã lỗi tương ứng: `FANOUT_PARENT_NOT_APPROVED`, `FANOUT_PARENT_CHANGED`, `FANOUT_BUNDLE_INCOMPLETE`.
- **Sửa hoặc thu hồi fb_hanoi sau khi duyệt.**
  - Bản chép bị chặn đăng ngay, vì enqueue kiểm link tới revision đã duyệt hiện hành của fb_hanoi.
  - Tick fan-out kế tiếp tạo lại bản chép theo revision mới (`DERIVE`) hoặc thu hồi duyệt (`REVOKE_CHILD`). Cần duyệt lại cả bundle.
- **Sửa riêng một bản chép.**
  - Bản chép đó bị chặn (`BLOCKED_CHILD_EDITED`) và không bao giờ được ghi đè.
  - Muốn đăng thì sửa fb_hanoi.
- **Caption IG** vượt 2.200 ký tự hoặc 30 hashtag:
  - Không tạo bản IG. Nếu bản IG đã duyệt thì thu hồi duyệt.
  - Mở incident `FANOUT_IG_CAPTION_LIMIT`.
  - Không tự cắt caption: muốn đăng IG thì sửa caption fb_hanoi.
- **Bỏ qua:** slot đã qua giờ, và delivery đã `QUEUED`/`EXECUTING` hoặc đang có command/execution sống.

## Bước 0 — xem trước (không đổi gì, làm được trước ngày mở)

```bash
"$engine" fan-out --dry-run --include-disabled
```

Kỳ vọng:

- Mỗi slot tương lai có 2 dòng `WOULD_CREATE_WHEN_ENABLED`.
- Không có dòng `BLOCKED_IG_CAPTION`. Nếu có, sửa caption fb_hanoi của slot đó trước.

## Bước 1 — pause và bật 2 kênh

```bash
"$engine" cutover-ops pause --date "$NEXT" --operator-confirmed "pause:$NEXT"
channel fb_venho --enable
channel ig_venho --enable
"$engine" cutover-ops status --date "$NEXT"
```

PASS khi status cho thấy:

- `global_pause=1` và `LIVE_MANUAL`.
- Cả 3 kênh `enabled=1`, `paused=0`.

`set-enabled` tự chặn nếu chưa pause, sai ID hoặc sai thứ tự mở.

## Bước 2 — fan-out

Job `fan-out` tự chạy trong ≤ 2 phút; global pause không chặn job này. Chờ 2–3 phút rồi chạy:

```bash
"$engine" fan-out --dry-run
```

PASS khi:

- Mọi dòng là `UP_TO_DATE` (2 dòng cho mỗi slot tương lai).
- `failed` rỗng.
- Không có `BLOCKED_*`.

Nếu còn `CREATE`/`DERIVE`, chờ thêm một tick. Chỉ chạy `fan-out --apply` khi chắc chắn jobs worker đang dừng.

## Bước 3 — Harry duyệt

- Mở từng slot trên VENHO OS và kiểm tra 3 preview. Riêng IG phải là ảnh 4:5 từ cùng ảnh gốc.
- **Slot đã duyệt fb_hanoi trước khi có fan-out:** chỉ 2 bản chép ở `IN_REVIEW`. Một lần duyệt gửi 2 bản đó; fb_hanoi giữ nguyên `APPROVED`.
- **Slot mới:** duyệt cả 3 trong một lần.

## Bước 4 — kiểm tra gate 3 kênh cho slot kế tiếp

```bash
"$engine" cutover-ops approved --date "$NEXT" --channels fb_hanoi,fb_venho,ig_venho
"$engine" backup offsite-status
```

PASS khi:

- Gate báo `result=PASS`: 3 delivery `APPROVED`, mapping 3 kênh đúng, cùng một webhook production, không có webhook TEST, không có bài quá hạn.
- `offsite-status` PASS.

## Bước 5 — resume cả 3

```bash
"$engine" cutover-ops resume-all --date "$NEXT" --operator-confirmed "resume-all:$NEXT"
```

`resume-all` tự chạy lại backup và gate 3 kênh, kiểm offsite, rồi mới bỏ pause. Kỳ vọng `global_pause=0`.

Sau 09:30 của `$NEXT`, chạy `cutover-ops status --date "$NEXT"`. Kỳ vọng ở mỗi kênh:

- receipt `APPLIED`;
- verification `EXISTS/MATCH`;
- delivery `PUBLISHED`.

## Rollback (bất kỳ bước nào FAIL, trước 08:30 của `$NEXT`)

Hệ thống đang pause nên chưa có gì đăng. Quay về chỉ đăng fb_hanoi:

```bash
"$engine" cutover-ops pause --date "$NEXT" --operator-confirmed "pause:$NEXT"   # nếu chưa pause
channel ig_venho --disable
channel fb_venho --disable
"$engine" fan-out --withdraw --dry-run      # xem bản chép sẽ bị gỡ
"$engine" fan-out --withdraw --apply        # chuyển các bản chép tương lai sang SUPERSEDED
"$engine" cutover-ops approved --date "$NEXT"   # gate chỉ fb_hanoi
"$engine" cutover-ops resume-hanoi --date "$NEXT" --operator-confirmed "resume-hanoi:$NEXT"
```

Thứ tự này là bắt buộc:

- **Tắt kênh trước rồi mới withdraw.** Nếu kênh còn bật, tick fan-out sẽ tạo lại bản chép.
- **Phải withdraw trước `resume-hanoi`.** Bản chép còn active sẽ làm gate fb_hanoi FAIL `unexpected_slot_targets`.
- Withdraw không đụng bản đã `QUEUED`/`EXECUTING` (báo `SKIP_LIVE`). Nếu có, giữ pause và đối soát theo [UNKNOWN runbook](unknown_reconcile.md).

Mở lại sau này: chạy lại từ Bước 1. Fan-out sẽ tạo bản chép mới cho các target đã được giải phóng.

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
- **Đổi ảnh riêng cho từng Page** (từ bản sau `ea33fdeb`).
  - Bản chép đổi/xoay ảnh được: chọn ảnh khác của bài hoặc tải ảnh lên. Bản IG tự dựng lại 4:5 từ ảnh đã chọn.
  - Revision mới vẫn link tới đúng revision fb_hanoi cũ, nên duyệt riêng bản chép được và gate đăng vẫn kiểm như cũ. Cần duyệt lại bản chép vừa đổi.
  - Khi fb_hanoi đổi (`DERIVE`), bản chép giữ ảnh riêng, chỉ lấy caption mới. Ảnh tải lên luôn giữ được. Ảnh khác chỉ giữ khi đã có QC đạt cho caption mới; không có thì quay về ảnh fb_hanoi (log `fan-out own image dropped`), không gọi AI.
- **Sửa caption riêng một bản chép:** không làm được (`FANOUT_EDIT_FB_HANOI`). Bản chép nào bị sửa ngoài luồng này sẽ bị chặn (`BLOCKED_CHILD_EDITED`) và không bị ghi đè.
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

Trên VENHO OS → Lịch slot, bấm **"Mở duyệt nhóm"** ở đầu thẻ slot. Không dùng "Mở bản duyệt" của từng Page.

- ReviewSheet mở mọi delivery của slot.
  - Ô "Duyệt Page này" được tick sẵn cho bài duyệt được.
  - Một nút Duyệt gửi tất cả bài đang tick trong **một** `/approvals/batch`.
- Ảnh hiện nguyên khung (`object-contain`). Bản IG phải là ảnh 4:5 từ cùng ảnh gốc, có viền nếu ảnh gốc nằm ngang.
- **Slot mới:** để tick cả 3.
  - Bỏ tick một bản → engine từ chối cả lô với thông báo "Phải duyệt cùng lúc bài fb_hanoi và các bản chép…".
  - Không có bài nào bị duyệt dở.
- **Slot 11–21/12 (fb_hanoi đã `APPROVED`):**
  - fb_hanoi không còn ô tick (đã duyệt). "Mở duyệt nhóm" chỉ tick 2 bản chép.
  - Bấm Duyệt là đủ. Duyệt riêng từng bản chép cũng được, vì fb_hanoi đã duyệt đúng revision.
- **Bản chép không có nút sửa caption hay Từ chối** (`FANOUT_EDIT_FB_HANOI`); đổi ảnh thì được (xem trên).
  - Muốn đổi nội dung: sửa bài fb_hanoi. Tick fan-out kế tiếp tạo lại 2 bản chép (giữ ảnh riêng nếu có), rồi duyệt lại cả nhóm.
  - Muốn bỏ đăng một Page cho một slot: dùng Huỷ trên bản chép đó.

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

## Nâng schema 10 → 11 (B2, trước Bước 1)

Làm khi `current` đang ở `8acdfa27` (schema 10), doctor PASS và bài slot gần nhất đã `PUBLISHED`.
Không để service bản cũ nào chạy trên schema 11, dù chỉ một lúc. Vì vậy dừng **cả 3** unit (kể cả API) trước khi migrate.
Lúc API dừng, Make không gửi receipt về được. Chỉ làm khi không có slot nào trong khoảng này.

`deploy-release.sh` không chạy migration, và nó từ chối nếu `releases/<sha>` đã tồn tại.
Do đó migrate chạy từ một bản checkout tạm riêng (`staging/`), không phải từ `releases/`.

```bash
SHA=ea33fdeb35c457e2f830503c707be29c1bc0495d
STAGE="$HOME/venho/growth-engine/staging/$SHA"

# 1. Chuẩn bị bản checkout tạm (làm trước cũng được, không đụng runtime)
git clone --quiet --no-checkout "$(git -C "$root" remote get-url origin)" "$STAGE"
git -C "$STAGE" checkout --detach "$SHA"
(cd "$STAGE" && UV_PYTHON_PREFERENCE=only-managed "$HOME/.local/bin/uv" sync --frozen --python 3.11 --extra api --extra drive --extra gemini)
stage_cli() {
  systemd-run --user --pipe --wait --collect \
    --property="WorkingDirectory=$STAGE" \
    --setenv="VENHO_GC2_RUNTIME_BIN=$STAGE/.venv/bin/venho-engine" \
    "$root/ops/asus-server/growth-engine/run-with-legacy-provider-env.sh" "$@"
}

# 2. Pause toàn cục
"$engine" cutover-ops pause --date "$NEXT" --operator-confirmed "pause:$NEXT"

# 3. Dừng cả 3 unit
systemctl --user stop growth-engine-api.service growth-engine-worker@publish.service growth-engine-worker@jobs.service

# 4. Backup DB + media (vẫn là code 8acdfa27, schema 10). Ghi lại tên file mới nhất trong backup-staging
systemctl --user start growth-engine-backup.service
ls -t "$HOME/venho/state/growth-engine/backup-staging" | head -3

# 5. Migrate từ bản checkout tạm, rồi kiểm
stage_cli migrate
stage_cli migrate --check

# 6. Deploy (tạo releases/$SHA, migrate --check, doctor --pre-switch, đổi current, bật lại cả 3 unit, doctor)
(cd "$root" && ops/asus-server/growth-engine/deploy-release.sh "$SHA")
"$engine" doctor
```

Kỳ vọng: `migrate --check` báo schema 11; `deploy-release.sh` in `Growth Engine release ea33fdeb… is active.`; doctor PASS; pause vẫn = 1 (sang Bước 1).

FAIL:

- **Ở bước 4 hoặc trước đó** (chưa migrate): `systemctl --user start` lại 3 unit, `resume-hanoi`. Không có gì thay đổi.
- **Ở bước 5–6** (DB đã schema 11): KHÔNG start lại unit bản cũ. Sửa lỗi rồi chạy lại `deploy-release.sh`. Nếu `releases/$SHA` dở dang chặn lần chạy lại, báo Harry trước khi xoá. Nếu không sửa kịp, theo mục bên dưới.

Bản checkout `staging/$SHA` chỉ dùng một lần. Giữ lại cho tới khi Harry cho phép xoá.

## Rollback migration schema 11 (`fd84efff`, deploy bằng `ea33fdeb`)

`fd84efff` thêm migration `0011_fanout` (bảng `fanout_links`, chỉ thêm, không đổi bảng cũ). Đã thử trên Mac với DB schema 11:

- Code cũ (`8acdfa27`) báo `UnknownMigration: database contains migration 0011 absent from source` ở cả `migrate --check` lẫn `migrate`.
- Hệ quả:
  - `deploy-release.sh` của bản cũ dừng ngay ở `migrate --check`.
  - `doctor` FAIL "Schema version" và `/ready` báo not ready.
  - Worker vẫn chạy được, nhưng chạy như vậy là ngoài mọi kiểm soát. Không dùng cách này.
- Không có migration "down". Không sửa tay DB (không xoá `fanout_links` hay dòng 0011 trong `schema_migrations`).

**Mặc định là rollback tiến, không quay code.** Nếu B3 FAIL, giữ `ea33fdeb` và làm phần Rollback ở trên (tắt 2 kênh → `fan-out --withdraw` → `resume-hanoi`). Khi fb_venho/ig_venho tắt, `ea33fdeb` chạy fb_hanoi y như bản cũ:

- Job fan-out không có việc.
- Lane vẫn chỉ soạn fb_hanoi.
- Cổng enqueue và luật bundle chỉ áp cho bản chép.

Lỗi trong code fan-out thì sửa bằng commit mới trên schema 11 rồi deploy tiếp.

**Chỉ quay về code cũ khi `ea33fdeb` làm hỏng chính fb_hanoi** (doctor FAIL, worker lỗi liên tục):

```bash
"$engine" cutover-ops pause --date "$NEXT" --operator-confirmed "pause:$NEXT"
systemctl --user stop growth-engine-api.service growth-engine-worker@publish.service growth-engine-worker@jobs.service
# Restore bản backup chụp NGAY TRƯỚC `venho-engine migrate` của B2 vào thư mục mới (không đè DB đang chạy):
ops/asus-server/growth-engine/restore-rehearsal.sh <backup-truoc-B2.age> <age-identity> <thu-muc-moi>
# Trỏ GE_DB_PATH/GE_MEDIA_ROOT sang bản restore, deploy lại release cũ, rồi doctor:
ops/asus-server/growth-engine/deploy-release.sh 8acdfa2747e844f3e18d13ad7110c352a91d4296
```

Restore đặt runtime về `DISABLED`, bật pause và đổi `dispatch_epoch`. Sau đó phải làm theo [restore.md](restore.md) mục "Sau sự cố thật":

- đối soát command/execution;
- đi lại `dry-run` → `live-hanoi` → `resume-hanoi`;
- kiểm capability/Make với epoch mới.

Đây là thủ tục sự cố, mất vài giờ. Nếu không xong trước 08:30 của `$NEXT` thì slot đó không đăng.

**Mất gì khi restore về backup trước B2.** Mọi thứ ghi sau thời điểm backup:

- Bản chép fan-out, `fanout_links`, QC report dẫn xuất và variant IG.
  - File ảnh IG vẫn nằm trên đĩa, nhưng không còn dòng DB nào trỏ tới.
- Mọi approval/revoke/sửa caption Harry làm sau backup, kể cả sửa fb_hanoi. Phải duyệt hoặc sửa lại.
- Thay đổi channel enable/disable, pause/resume và audit của các thao tác đó.
- Incident, job (kể cả job verify), heartbeat sau backup.
- **Nguy hiểm nhất:** nếu có slot đã đăng sau backup, DB restore không còn biết bài đó đã lên. Khi đó delivery vẫn `APPROVED`, nên có thể đăng trùng.
  - Lịch 09/12: B2 sau 09:30 09/12, slot kế là 11/12 09:00, nên không có slot nào đăng trong khoảng này.
  - Restore sau 09:00 11/12 thì phải đối soát Make History và Meta trước, giữ pause, không đăng lại.

B1 (đưa bài 07/12 và 09/12 sang `PUBLISHED`) xảy ra trước backup B2 nên không mất.

# Liên Quân — Chia sẻ Minimap trực tiếp

Công cụ độc lập cho phép **trong một trận đấu tạo link chia sẻ minimap**, người nhận mở link là xem được minimap gần như trực tiếp (độ trễ ~0,2–0,5 giây), kèm mã QR để gửi nhanh.

> **Lưu ý quan trọng:** Liên Quân (Garena) không có API công khai hay chế độ spectate bằng link, và dự án này **không can thiệp, không sửa game, không đọc bộ nhớ game, không lấy dữ liệu từ server Garena**. Công cụ hoạt động như một "bạn cùng đội nhìn màn hình": nó chụp đúng vùng minimap đang hiển thị trên màn hình máy tính/giả lập của người chơi rồi phát qua máy chủ relay tới trang web. Vì vậy nó chỉ chia sẻ được những gì chính người chơi nhìn thấy (không có thông tin ẩn như vị trí địch trong bụi cỏ ngoài tầm nhìn).

## Kiến trúc

```
[Game / giả lập] --chụp vùng minimap--> broadcaster.py --WebSocket (JPEG)--> server.py (FastAPI) --WebSocket--> Trình duyệt người xem (/s/<token>)
```

- `server.py` — máy chủ relay: tạo phiên + link, phát/nhận khung hình qua WebSocket, trang xem `web/viewer.html`, hết hạn/thu hồi phiên.
- `broadcaster.py` — chạy trên máy người chơi: tạo phiên, in link + QR (`out/share_qr.png`), chụp minimap (màn hình thật hoặc chế độ `--demo`) và gửi khung JPEG.
- `pick_region.py` — công cụ chọn toạ độ vùng minimap trên màn hình.
- `web/viewer.html` — trang xem (tiếng Việt): trạng thái trực tiếp, số người xem, đếm ngược, toàn màn hình, tự kết nối lại.
- `e2e_test.py`, `smoke_test.py` — kiểm thử tự động.

## Cài đặt

Chuẩn bị: Windows + Python 3.10 trở lên.

```bat
setup.cmd
```

Hoặc thủ công:

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Chạy thử nhanh (chế độ demo, không cần mở game)

1. Cửa sổ 1: `run_server.cmd` (mặc định `http://127.0.0.1:8765`).
2. Cửa sổ 2: `run_demo.cmd` — tạo phiên demo, in link dạng `http://127.0.0.1:8765/s/<token>` và QR, phát minimap động 480px.
3. Mở link trên trình duyệt (cùng máy hoặc máy khác trong LAN nếu dùng `--lan`) để xem minimap.

## Chia sẻ minimap thật trong trận

1. Vào trận, mở minimap ở góc màn hình như bình thường.
2. Xác định vùng minimap:

```bat
.venv\Scripts\python.exe -X utf8 pick_region.py --list
.venv\Scripts\python.exe -X utf8 pick_region.py --shot out\screen.png
.venv\Scripts\python.exe -X utf8 pick_region.py --crop 20,560,260,180 --out out\crop.png
```

   Mở `out\crop.png` xem đã đúng vùng minimap chưa (công cụ sẽ cảnh báo nếu vùng gần như toàn màu đen).

3. Phát:

```bat
.venv\Scripts\python.exe -X utf8 broadcaster.py --region 20,560,260,180 --ttl 2400
```

4. Gửi link/QR cho bạn bè. Link hết hạn theo `--ttl` (giây) hoặc khi bấm `Ctrl+C` / thu hồi.

### Chia sẻ cho người ngoài LAN

- Trong LAN: thêm `--lan` để broadcaster tự dùng IP LAN của máy này trong link.
- Ra Internet: chạy tunnel (ví dụ `cloudflared tunnel --url http://127.0.0.1:8765`) rồi truyền `--public-url https://<tên-tunnel>` cho broadcaster để link/QR chứa địa chỉ công khai. Khi đó nên đặt khoá admin cho server (xem phần Bảo mật).

## Tham số chính

`broadcaster.py`

| Tham số | Ý nghĩa |
| --- | --- |
| `--server URL` | Địa chỉ server (mặc định `http://127.0.0.1:8765`) |
| `--key KEY` | Khoá admin (nếu server có đặt) |
| `--ttl GIÂY` | Thời hạn phiên, 10–10800 (mặc định 2700) |
| `--label TÊN` | Nhãn phiên |
| `--region X,Y,W,H` | Vùng minimap cần chụp |
| `--fps N` | Số khung/giây (mặc định 6) |
| `--max-width PX`, `--quality Q` | Kích thước tối đa và chất lượng JPEG (mặc định 420, 72) |
| `--demo` | Phát minimap mô phỏng thay vì chụp màn hình |
| `--lan` | Dùng IP LAN trong link |
| `--public-url URL` | Địa chỉ công khai thay cho địa chỉ server |
| `--qr ĐƯỜNG_DẪN`, `--no-qr` | Nơi lưu ảnh QR (mặc định `out/share_qr.png`) hoặc tắt QR |
| `--list-monitors` | Liệt kê màn hình |

`pick_region.py`: `--list`, `--shot OUT.png`, `--crop X,Y,W,H --out crop.png`.

## Bảo mật và giới hạn

- Tạo phiên, xem trạng thái, thu hồi và phát khung hình cần quyền admin. Khoá admin lấy từ biến môi trường ở đầu `server.py`; nếu không đặt khoá, server chỉ chấp nhận các thao tác này từ chính máy chủ (loopback).
- Token phiên sinh ngẫu nhiên 128-bit (`secrets.token_urlsafe(16)`), không đoán được.
- Khung phát bắt buộc là JPEG hợp lệ (`FF D8 FF`), tối đa 512 KB, tần suất tối đa ~25 khung/giây.
- Giới hạn: tối đa 32 người xem mỗi phiên (mã đóng 4429), 64 phiên đồng thời; phiên hết hạn bị xoá sau 600 giây lưu giữ.
- Thu hồi phiên: `DELETE /api/sessions/<token>` kèm khoá admin, hoặc dừng broadcaster.
- Mã đóng WebSocket: 4403 sai quyền, 4404 không có phiên, 4409 đã có người phát, 4410 phiên đã kết thúc, 4429 đầy, 4000 người phát chủ động dừng.

## HTTP API

| Phương thức | Đường dẫn | Mô tả |
| --- | --- | --- |
| `POST` | `/api/sessions` | Tạo phiên → `{token, path, expires_at}` |
| `GET` | `/api/sessions/<token>` | Trạng thái phiên (admin) |
| `DELETE` | `/api/sessions/<token>` | Thu hồi phiên (admin) |
| `GET` | `/s/<token>` | Trang xem minimap (404 nếu token sai/hết hạn) |
| `WS` | `/ws/pub/<token>?key=...` | Kênh người phát (admin) |
| `WS` | `/ws/view/<token>` | Kênh người xem |
| `GET` | `/healthz` | Kiểm tra sống |

## Kiểm thử

```bat
.venv\Scripts\python.exe -X utf8 e2e_test.py
.venv\Scripts\python.exe -X utf8 smoke_test.py
```

- `e2e_test.py`: 22 kiểm tra toàn luồng (tạo phiên, phân quyền, phát/nhận khung, giới hạn, thu hồi, hết hạn, trang xem) — đã chạy đạt 22/22.
- `smoke_test.py`: 7 kiểm tra với server + broadcaster demo + viewer + hết hạn TTL thật — đã chạy đạt 7/7.

## Câu hỏi thường gặp

- **Trang xem báo "Link không tồn tại hoặc đã hết hạn"?** Phiên đã hết TTL, bị thu hồi, hoặc broadcaster đã dừng. Tạo phiên mới.
- **Người xem thấy màn hình đen?** Vùng `--region` sai hoặc game đang thu nhỏ/che minimap. Chụp thử bằng `pick_region.py --crop` để kiểm tra; trên một số máy dùng card đồ họa rời, chế độ chụp màn hình có thể không lấy được khung hình game — khi đó chạy game ở chế độ cửa sổ hoặc dùng giả lập.
- **Độ trễ bao nhiêu?** Phụ thuộc mạng và `--fps`/`--quality`; trong LAN thường vài trăm mili giây.
- **Có xem được toàn bộ trận như spectate không?** Không. Chỉ đúng vùng minimap mà người phát đang thấy.
- **Người xem bị ngắt mạng?** Trang tự kết nối lại với độ trễ tăng dần (0,44 giây → tối đa 4 giây).

## Trạng thái kiểm chứng

Đã kiểm chứng bằng kiểm thử tự động: máy chủ, luồng phát/nhận, mã QR, chụp màn hình và cắt vùng bằng `pick_region.py`. Chưa kiểm chứng trên máy này: hiển thị thực tế của `web/viewer.html` trong trình duyệt, các file `.cmd`, và chụp vùng minimap thật bên trong game Liên Quân.

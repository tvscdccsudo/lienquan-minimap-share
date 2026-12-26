#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Liên Quân Minimap Share — công cụ phát minimap.

Khi đang trong trận đấu (trên PC/emulator), chạy công cụ này để:
  1. Tạo một phiên chia sẻ trên máy chủ relay và nhận link /s/<token>.
  2. Chụp vùng minimap trên màn hình theo chu kỳ (--region X,Y,W,H),
     hoặc dùng minimap giả lập khi chạy --demo.
  3. Nén thành JPEG, phát qua WebSocket tới máy chủ; ai mở link đều xem được.

Ví dụ:
  python broadcaster.py --demo
  python broadcaster.py --region 20,120,260,260 --ttl 2400
  python broadcaster.py --region 20,120,260,260 --public-url https://abc.trycloudflare.com
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import math
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional, Sequence

import websockets
from PIL import Image, ImageDraw

BASE_DIR = Path(__file__).resolve().parent
MAX_SERVER_FRAME_BYTES = 512 * 1024


def open_mss():
    """Mở mss tương thích cả bản mới (mss.MSS) lẫn bản cũ (mss.mss())."""
    import mss

    factory = getattr(mss, "MSS", None) or mss.mss
    return factory()


# ---------------------------------------------------------------------------
# Nguồn hình ảnh
# ---------------------------------------------------------------------------


class DemoSource:
    """Minimap MOBA giả lập (vẽ động) để chạy thử khi chưa mở game."""

    def __init__(self, size: int = 480):
        self.size = max(160, min(1024, int(size)))
        self.t0 = time.monotonic()
        s = float(self.size)
        # Ba đường: trên (men theo mép trái + mép trên), giữa (chéo), dưới (mép dưới + mép phải)
        self.lanes = [
            [(s * 0.08, s * 0.92), (s * 0.08, s * 0.08), (s * 0.92, s * 0.08)],
            [(s * 0.08, s * 0.92), (s * 0.92, s * 0.08)],
            [(s * 0.08, s * 0.92), (s * 0.92, s * 0.92), (s * 0.92, s * 0.08)],
        ]

    @staticmethod
    def _along(points, f):
        f = max(0.0, min(1.0, f))
        seg_lengths = [
            math.hypot(x2 - x1, y2 - y1) for (x1, y1), (x2, y2) in zip(points, points[1:])
        ]
        total = sum(seg_lengths) or 1.0
        target = f * total
        acc = 0.0
        for ((x1, y1), (x2, y2)), d in zip(zip(points, points[1:]), seg_lengths):
            if d == 0:
                continue
            if acc + d >= target:
                k = (target - acc) / d
                return (x1 + (x2 - x1) * k, y1 + (y2 - y1) * k)
            acc += d
        return points[-1]

    def grab(self) -> Image.Image:
        t = time.monotonic() - self.t0
        s = self.size
        img = Image.new("RGB", (s, s), (24, 38, 28))
        d = ImageDraw.Draw(img)

        step = max(1, s // 8)
        for i in range(0, s, step):
            d.line([(i, 0), (i, s)], fill=(30, 47, 34), width=1)
            d.line([(0, i), (s, i)], fill=(30, 47, 34), width=1)

        d.line([(int(s * 0.18), 0), (int(s * 0.72), s)], fill=(34, 78, 116), width=int(s * 0.07))

        w = max(2, int(s * 0.045))
        for lane in self.lanes:
            d.line(lane, fill=(94, 86, 60), width=w, joint="curve")

        r = int(s * 0.07)
        d.ellipse(
            [int(s * 0.02), int(s * 0.98) - 2 * r, int(s * 0.02) + 2 * r, int(s * 0.98)],
            fill=(52, 96, 160), outline=(150, 196, 255), width=2,
        )
        d.ellipse(
            [int(s * 0.98) - 2 * r, int(s * 0.02), int(s * 0.98), int(s * 0.02) + 2 * r],
            fill=(160, 56, 56), outline=(255, 156, 156), width=2,
        )

        rad = max(3, int(s * 0.02))
        for i in range(5):
            lane = self.lanes[i % 3]
            fx, fy = self._along(lane, (t * 0.06 + i * 0.19) % 1.0)
            d.ellipse([fx - rad - 2, fy - rad - 2, fx + rad + 2, fy + rad + 2], fill=(20, 44, 92))
            d.ellipse([fx - rad, fy - rad, fx + rad, fy + rad], fill=(74, 148, 255), outline=(220, 236, 255))

            gx, gy = self._along(lane, 1.0 - ((t * 0.06 + i * 0.23 + 0.08) % 1.0))
            d.ellipse([gx - rad - 2, gy - rad - 2, gx + rad + 2, gy + rad + 2], fill=(92, 26, 26))
            d.ellipse([gx - rad, gy - rad, gx + rad, gy + rad], fill=(255, 92, 92), outline=(255, 226, 226))

        bar_h = max(14, int(s * 0.075))
        d.rectangle([0, s - bar_h, s, s], fill=(10, 13, 18))
        d.text(
            (int(s * 0.02), s - bar_h + max(2, int(bar_h * 0.28))),
            "DEMO %02d:%02d" % ((int(t) // 60) % 100, int(t) % 60),
            fill=(210, 216, 230),
        )
        return img


class ScreenSource:
    """Chụp một vùng cố định trên màn hình (toạ độ màn hình ảo, đơn vị pixel)."""

    def __init__(self, region: Sequence[int]):
        x, y, w, h = (int(v) for v in region)
        if w <= 0 or h <= 0:
            raise SystemExit("Vùng chụp phải có width, height > 0.")
        self.sct = open_mss()
        self.region = {"left": x, "top": y, "width": w, "height": h}

    def grab(self) -> Image.Image:
        shot = self.sct.grab(self.region)
        return Image.frombytes("RGB", shot.size, shot.rgb)

    def close(self) -> None:
        try:
            self.sct.close()
        except Exception:
            pass


def parse_region(text: str):
    parts = [p.strip() for p in str(text).split(",")]
    if len(parts) != 4:
        raise SystemExit("--region phải có dạng X,Y,W,H (ví dụ 20,120,260,260).")
    try:
        x, y, w, h = (int(float(p)) for p in parts)
    except ValueError:
        raise SystemExit("--region phải gồm 4 số nguyên X,Y,W,H.")
    if w <= 0 or h <= 0:
        raise SystemExit("--region: W và H phải lớn hơn 0.")
    return x, y, w, h


def make_source(args):
    if args.demo:
        return DemoSource(size=args.demo_size)
    if not args.region:
        raise SystemExit(
            "Thiếu --region X,Y,W,H (hoặc dùng --demo để chạy thử).\n"
            "Dùng pick_region.py để xem toạ độ vùng minimap trên màn hình."
        )
    return ScreenSource(parse_region(args.region))


def list_monitors() -> None:
    with contextlib.closing(open_mss()) as sct:
        for i, m in enumerate(sct.monitors):
            name = "TẤT CẢ màn hình (màn hình ảo)" if i == 0 else f"Màn hình {i}"
            print(f"  [{i}] {name}: left={m['left']} top={m['top']} width={m['width']} height={m['height']}")


# ---------------------------------------------------------------------------
# Mã hoá & HTTP
# ---------------------------------------------------------------------------


def encode_jpeg(img: Image.Image, max_width: int, quality: int):
    w, h = img.size
    if w > max_width:
        nh = max(1, int(round(h * max_width / w)))
        img = img.resize((max_width, nh), Image.LANCZOS)
    q = max(20, min(95, int(quality)))
    data = b""
    for _ in range(5):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q)
        data = buf.getvalue()
        if len(data) <= MAX_SERVER_FRAME_BYTES:
            break
        q = max(20, q - 15)
    return data, img.size


def _request_json(method: str, url: str, payload=None, key: Optional[str] = None, timeout: float = 10.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-Admin-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(body or "{}")
            except Exception:
                return resp.status, {"raw": body}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"detail": body[:300]}
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"Không kết nối được máy chủ {url}: {exc.reason}\n"
            "Hãy chắc chắn server.py đang chạy (mở một cửa sổ terminal khác)."
        )


def lan_ip() -> Optional[str]:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return None


def show_qr(url: str, out_png: Path) -> None:
    try:
        import qrcode
    except Exception:
        print("  (Chưa cài thư viện qrcode — bỏ qua mã QR)")
        return
    try:
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        out_png.parent.mkdir(parents=True, exist_ok=True)
        qr.make_image(fill_color="black", back_color="white").save(str(out_png))
        print(f"  Ảnh QR: {out_png}")
        matrix = qr.get_matrix()
        width = len(matrix[0])
        print()
        for y in range(0, len(matrix), 2):
            row = []
            for x in range(width):
                top = matrix[y][x]
                bottom = matrix[y + 1][x] if y + 1 < len(matrix) else False
                row.append("█" if (top and bottom) else ("▀" if top else ("▄" if bottom else " ")))
            print("  " + "".join(row))
        print()
    except Exception as exc:
        print(f"  (Không in được mã QR: {exc})")


# ---------------------------------------------------------------------------
# Vòng lặp phát
# ---------------------------------------------------------------------------


async def run(args) -> int:
    server = args.server.rstrip("/")
    if not (server.startswith("http://") or server.startswith("https://")):
        print("--server phải bắt đầu bằng http:// hoặc https://")
        return 2

    key = (args.key or "").strip()

    # Chuẩn bị nguồn hình ảnh trước khi tạo phiên để lỗi tham số không để lại link rác.
    source = make_source(args)

    try:
        status, info = _request_json(
            "POST", server + "/api/sessions", {"ttl_seconds": args.ttl, "label": args.label}, key=key
        )
        if status != 200 or not isinstance(info, dict) or "token" not in info:
            detail = info.get("detail") if isinstance(info, dict) else info
            print(f"Không tạo được phiên chia sẻ (HTTP {status}): {detail}")
            if status == 403:
                print("Gợi ý: máy chủ đang đặt khoá quản trị — chạy kèm --key <khoá> hoặc đặt biến MINIMAP_ADMIN_KEY.")
            return 2

        token = info["token"]
        expires_at = float(info.get("expires_at", time.time() + args.ttl))

        base = (args.public_url.rstrip("/") if args.public_url else server)
        url = f"{base}/s/{token}"

        print("=" * 64)
        print("  LINK CHIA SẺ MINIMAP — gửi cho người xem:")
        print("  " + url)

        if args.lan and not args.public_url:
            ip = lan_ip()
            if ip:
                parts = urllib.parse.urlsplit(server)
                port = parts.port or (443 if parts.scheme == "https" else 80)
                print(f"  Trong LAN (cùng Wi-Fi): http://{ip}:{port}/s/{token}")
            else:
                print("  (Không xác định được IP LAN)")

        print(f"  Hết hạn lúc: {time.strftime('%H:%M:%S', time.localtime(expires_at))} (sau {args.ttl} giây)")
        print("=" * 64)

        if not args.no_qr:
            show_qr(url, Path(args.qr) if os.path.isabs(args.qr) else (BASE_DIR / args.qr))

        parts = urllib.parse.urlsplit(server)
        ws_scheme = "wss" if parts.scheme == "https" else "ws"
        query = ("?" + urllib.parse.urlencode({"key": key})) if key else ""
        ws_url = f"{ws_scheme}://{parts.netloc}{parts.path.rstrip('/')}/ws/pub/{token}{query}"
        headers = {"X-Admin-Key": key} if key else {}

        ended_reason: Optional[str] = None
        stop = asyncio.Event()
        rc = 0

        async with websockets.connect(
            ws_url, additional_headers=headers, max_size=1 << 20, open_timeout=10
        ) as ws:
            try:
                first_raw = await asyncio.wait_for(ws.recv(), timeout=10)
            except Exception as exc:
                print(f"Không nhận được phản hồi từ máy chủ: {exc}")
                return 2
            try:
                first = json.loads(first_raw)
            except Exception:
                first = {}
            if first.get("type") != "ready":
                print("Máy chủ từ chối phiên phát:", first.get("message") or first)
                return 2

            mode = "DEMO (minimap giả lập)" if args.demo else f"chụp màn hình ({args.region})"
            print(f"  Đang phát: {mode} • {args.fps} fps • rộng tối đa {args.max_width}px • chất lượng JPEG {args.quality}")
            print("  Nhấn Ctrl+C để dừng chia sẻ và thu hồi link.")
            print("=" * 64)

            async def reader():
                nonlocal ended_reason
                try:
                    async for raw in ws:
                        if isinstance(raw, (bytes, bytearray)):
                            continue
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        if msg.get("type") == "ended":
                            ended_reason = msg.get("reason")
                        stop.set()
                except websockets.ConnectionClosed:
                    pass
                except Exception:
                    pass
                finally:
                    stop.set()

            read_task = asyncio.create_task(reader())
            try:
                interval = 1.0 / max(1, args.fps)
                frames = 0
                total_bytes = 0
                started = last_log = time.monotonic()

                while not stop.is_set():
                    cycle = time.monotonic()
                    try:
                        img = source.grab()
                    except Exception as exc:
                        print(f"Lỗi chụp màn hình: {exc}")
                        rc = 3
                        break
                    data, _size = encode_jpeg(img, args.max_width, args.quality)
                    try:
                        await ws.send(data)
                    except websockets.ConnectionClosed:
                        break
                    frames += 1
                    total_bytes += len(data)
                    now = time.monotonic()
                    if now - last_log >= 5.0:
                        print(
                            f"  [phát] {frames} khung • {frames / max(now - started, 1e-6):.1f} fps"
                            f" • {len(data) / 1024:.1f} KB/khung • {total_bytes / 1024:.0f} KB tổng"
                        )
                        last_log = now
                    delay = cycle + interval - time.monotonic()
                    if delay > 0:
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass

                if frames:
                    print(f"  Tổng đã phát: {frames} khung, {total_bytes / 1024:.0f} KB.")
            finally:
                try:
                    source.close()
                except Exception:
                    pass
                if ended_reason is None:
                    try:
                        await ws.send(json.dumps({"type": "stop"}))
                    except Exception:
                        pass
                read_task.cancel()
                try:
                    await read_task
                except (asyncio.CancelledError, Exception):
                    pass

        if ended_reason:
            reason_text = {
                "expired": "Link đã hết hạn.",
                "stopped": "Đã dừng chia sẻ.",
                "publisher_closed": "Phiên phát đã đóng.",
                "server_shutdown": "Máy chủ đã dừng.",
            }.get(ended_reason, str(ended_reason))
            print("Phiên chia sẻ đã kết thúc:", reason_text)
        elif rc == 0:
            print("Đã dừng chia sẻ và thu hồi link.")
        return rc
    except websockets.exceptions.InvalidStatus as exc:
        print(f"Máy chủ từ chối kết nối WebSocket: {exc}")
        return 2
    except (OSError, websockets.exceptions.WebSocketException) as exc:
        print(f"Lỗi kết nối tới máy chủ: {exc}")
        return 2
    finally:
        try:
            source.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Tạo link chia sẻ minimap Liên Quân trong lúc đang ở trong trận đấu."
    )
    parser.add_argument("--server", default="http://127.0.0.1:8765", help="Địa chỉ máy chủ relay")
    parser.add_argument("--key", default=os.environ.get("MINIMAP_ADMIN_KEY", ""), help="Khoá quản trị (nếu máy chủ có đặt)")
    parser.add_argument("--ttl", type=int, default=45 * 60, help="Thời gian sống của link (giây), mặc định 2700")
    parser.add_argument("--label", default="Trận đấu", help="Nhãn hiển thị trên trang xem (tối đa 80 ký tự)")
    parser.add_argument("--region", default="", help="Vùng minimap trên màn hình: X,Y,W,H (toạ độ pixel màn hình ảo)")
    parser.add_argument("--fps", type=int, default=6, help="Số khung/giây (1–15), mặc định 6")
    parser.add_argument("--max-width", type=int, default=420, help="Chiều rộng tối đa của khung gửi đi (px)")
    parser.add_argument("--quality", type=int, default=72, help="Chất lượng JPEG (30–95)")
    parser.add_argument("--demo", action="store_true", help="Phát minimap giả lập để chạy thử, không cần game")
    parser.add_argument("--demo-size", type=int, default=480, help="Kích thước minimap demo (px)")
    parser.add_argument("--lan", action="store_true", help="In thêm link dạng IP LAN để người cùng mạng mở được")
    parser.add_argument("--public-url", default="", help="URL công khai (khi dùng cloudflared/ngrok) để đưa vào link")
    parser.add_argument("--qr", default="out/share_qr.png", help="Đường dẫn lưu ảnh QR (mặc định out/share_qr.png)")
    parser.add_argument("--no-qr", action="store_true", help="Không in mã QR")
    parser.add_argument("--list-monitors", action="store_true", help="Liệt kê các màn hình rồi thoát")
    args = parser.parse_args(argv)

    args.fps = max(1, min(15, args.fps))
    args.max_width = max(120, min(960, args.max_width))
    args.quality = max(30, min(95, args.quality))
    args.ttl = max(10, min(3 * 3600, args.ttl))
    args.label = (args.label or "Trận đấu").strip()[:80] or "Trận đấu"
    return args


def main(argv: Optional[list[str]] = None) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = parse_args(argv)
    if args.list_monitors:
        list_monitors()
        return
    try:
        rc = asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nĐã dừng.")
        rc = 0
    sys.exit(rc)


if __name__ == "__main__":
    main()

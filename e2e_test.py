#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kiểm thử end-to-end cho Liên Quân Minimap Share.

Tự khởi động server.py ở cổng ngẫu nhiên rồi kiểm tra:
  - tạo phiên cần quyền quản trị, link /s/<token> trả trang xem, token sai → 404
  - viewer nhận meta, publisher thiếu khoá bị từ chối, publisher hợp lệ nhận ready
  - khung JPEG được chuyển tiếp; dữ liệu không phải JPEG / quá lớn bị bỏ qua
  - người xem mới nhận ngay khung mới nhất; đếm số người xem đúng
  - publisher gửi stop → viewer nhận ended(stopped) và kết nối được đóng
  - phiên hết hạn TTL → viewer nhận ended(expired)
  - token không tồn tại → WebSocket báo not_found; hai publisher → already_publishing
  - DELETE thu hồi phiên; thiếu khoá → 403

Chạy:  .venv\\Scripts\\python.exe e2e_test.py
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import websockets
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent
SERVER = BASE_DIR / "server.py"
KEY = "test-admin-key"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_raw(method: str, url: str, payload=None, key=None, timeout=10.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-Admin-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def http_json(method: str, url: str, payload=None, key=None, timeout=10.0):
    status, body = http_raw(method, url, payload=payload, key=key, timeout=timeout)
    try:
        return status, json.loads(body)
    except Exception:
        return status, {"raw": body}


def jpeg_bytes(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 48), color).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


async def recv_json(ws, timeout=4.0):
    msg = await asyncio.wait_for(ws.recv(), timeout)
    if isinstance(msg, (bytes, bytearray)):
        raise AssertionError(f"mong đợi JSON text nhưng nhận {len(msg)} byte nhị phân")
    return json.loads(msg)


async def recv_binary(ws, timeout=4.0):
    msg = await asyncio.wait_for(ws.recv(), timeout)
    if isinstance(msg, str):
        raise AssertionError(f"mong đợi khung nhị phân nhưng nhận text: {msg[:120]}")
    return bytes(msg)


async def expect_no_message(ws, timeout=0.5) -> bool:
    try:
        msg = await asyncio.wait_for(ws.recv(), timeout)
    except asyncio.TimeoutError:
        return True
    raise AssertionError(f"không mong đợi thông điệp nhưng nhận: {type(msg)} {str(msg)[:80]}")


async def expect_closed(ws, timeout=4.0):
    try:
        msg = await asyncio.wait_for(ws.recv(), timeout)
    except websockets.exceptions.ConnectionClosed as exc:
        return exc.rcvd.code if exc.rcvd else None
    except asyncio.TimeoutError:
        raise AssertionError("kết nối không được đóng đúng hạn")
    raise AssertionError(f"mong đợi kết nối đóng nhưng vẫn nhận: {str(msg)[:80]}")


async def main() -> int:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    wsbase = f"ws://127.0.0.1:{port}"

    env = os.environ.copy()
    env.pop("MINIMAP_ADMIN_KEY", None)
    proc = subprocess.Popen(
        [sys.executable, str(SERVER), "--host", "127.0.0.1", "--port", str(port), "--admin-key", KEY, "--quiet"],
        cwd=str(BASE_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
    )

    results = []

    def check(name: str, cond: bool, extra: str = ""):
        ok = bool(cond)
        results.append((name, ok))
        print(("PASS  " if ok else "FAIL  ") + name + (f"  [{extra}]" if extra else ""))

    try:
        # Chờ máy chủ sẵn sàng
        ready = False
        deadline = time.time() + 20
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                st, body = http_json("GET", base + "/healthz", timeout=1.5)
                if st == 200 and body.get("ok"):
                    ready = True
                    break
            except Exception:
                await asyncio.sleep(0.15)
        check("máy chủ khởi động và /healthz OK", ready)
        if not ready:
            proc.terminate()
            out = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
            print("---- log máy chủ ----\n" + out[-3000:])
            return 1

        # 1. Tạo phiên thiếu khoá → 403
        st, _body = http_json("POST", base + "/api/sessions", {"ttl_seconds": 60})
        check("tạo phiên thiếu X-Admin-Key bị từ chối (403)", st == 403, f"HTTP {st}")

        # 2. Tạo phiên hợp lệ
        st, s1 = http_json("POST", base + "/api/sessions", {"ttl_seconds": 60, "label": "Trận test"}, key=KEY)
        check("tạo phiên có khoá (200, có token)", st == 200 and isinstance(s1.get("token"), str) and len(s1["token"]) >= 16, f"HTTP {st}")
        token = s1["token"]

        # 3. Trang xem + trang 404
        st, html = http_raw("GET", f"{base}/s/{token}")
        check(
            "GET /s/<token> trả trang viewer",
            st == 200 and "Minimap trực tiếp" in html and "/ws/view/" in html,
            f"HTTP {st}, {len(html)} ký tự",
        )
        st, html404 = http_raw("GET", f"{base}/s/token-khong-ton-tai")
        check("token sai trả 404", st == 404 and "không hợp lệ" in html404, f"HTTP {st}")

        # 4. Viewer kết nối, nhận meta
        v1 = await websockets.connect(f"{wsbase}/ws/view/{token}")
        meta = await recv_json(v1)
        check(
            "viewer nhận meta (label, viewers=1)",
            meta.get("type") == "meta" and meta.get("label") == "Trận test" and meta.get("viewers") == 1,
            json.dumps(meta, ensure_ascii=False),
        )

        # 5. Publisher thiếu khoá bị từ chối
        p_bad = await websockets.connect(f"{wsbase}/ws/pub/{token}")
        err = await recv_json(p_bad)
        code = await expect_closed(p_bad)
        check("publisher thiếu khoá bị từ chối (forbidden/4403)", err.get("code") == "forbidden" and code == 4403, f"code={code}")

        # 6. Publisher hợp lệ
        pub = await websockets.connect(f"{wsbase}/ws/pub/{token}?key={KEY}")
        ready_msg = await recv_json(pub)
        check("publisher hợp lệ nhận ready", ready_msg.get("type") == "ready")

        # 7. Trạng thái phiên
        st, sbody = http_json("GET", f"{base}/api/sessions/{token}", key=KEY)
        check(
            "status: 1 người xem, có publisher, chưa có khung",
            st == 200 and sbody.get("viewers") == 1 and sbody.get("has_publisher") is True and sbody.get("has_frame") is False,
            json.dumps({k: sbody.get(k) for k in ("viewers", "has_publisher", "has_frame")}),
        )

        # 8. Chuyển tiếp khung JPEG
        f1 = jpeg_bytes((30, 80, 200))
        f2 = jpeg_bytes((200, 60, 40))
        await pub.send(f1)
        got1 = await recv_binary(v1)
        await asyncio.sleep(0.08)  # vượt giới hạn tần suất phát của máy chủ (~25 fps)
        await pub.send(f2)
        got2 = await recv_binary(v1)
        check("khung JPEG được chuyển tiếp nguyên vẹn (f1, f2)", got1 == f1 and got2 == f2, f"{len(got1)}B, {len(got2)}B")

        # 9. Dữ liệu không phải JPEG bị bỏ qua
        await pub.send(b"khong-phai-jpeg")
        clean = await expect_no_message(v1, 0.5)
        st, sbody = http_json("GET", f"{base}/api/sessions/{token}", key=KEY)
        check(
            "dữ liệu không phải JPEG bị bỏ qua (rejected_frames=1)",
            clean and sbody.get("rejected_frames") == 1 and sbody.get("seq") == 2,
            f"rejected={sbody.get('rejected_frames')}, seq={sbody.get('seq')}",
        )

        # 10. Người xem mới nhận ngay khung mới nhất; viewer cũ nhận meta cập nhật viewers=2
        v2 = await websockets.connect(f"{wsbase}/ws/view/{token}")
        meta2 = await recv_json(v2)
        first2 = await recv_binary(v2)
        meta_update = await recv_json(v1)
        check(
            "viewer mới nhận meta viewers=2 + ngay khung mới nhất (f2); viewer cũ được cập nhật viewers=2",
            meta2.get("viewers") == 2 and first2 == f2 and meta_update.get("viewers") == 2,
            f"viewers mới={meta2.get('viewers')}, viewers cũ nhận={meta_update.get('viewers')}",
        )

        # 11. Khung quá lớn bị từ chối
        big = b"\xff\xd8\xff" + b"\x00" * (600 * 1024)
        await pub.send(big)
        clean = await expect_no_message(v1, 0.5)
        st, sbody = http_json("GET", f"{base}/api/sessions/{token}", key=KEY)
        check(
            "khung > 512KB bị từ chối (rejected_frames=2)",
            clean and sbody.get("rejected_frames") == 2 and sbody.get("seq") == 2,
            f"rejected={sbody.get('rejected_frames')}, seq={sbody.get('seq')}",
        )

        # 12. Stop → viewer nhận ended(stopped), kết nối đóng
        await pub.send(json.dumps({"type": "stop"}))
        end1 = await recv_json(v1)
        end2 = await recv_json(v2)
        code1 = await expect_closed(v1)
        code2 = await expect_closed(v2)
        check(
            "publisher stop → viewer nhận ended(stopped) và WS đóng (1000)",
            end1.get("type") == "ended" and end1.get("reason") == "stopped" and end2.get("reason") == "stopped" and code1 == 1000 and code2 == 1000,
            f"code1={code1}, code2={code2}",
        )
        st, sbody = http_json("GET", f"{base}/api/sessions/{token}", key=KEY)
        check("status sau stop: active=false, ended_reason=stopped", sbody.get("active") is False and sbody.get("ended_reason") == "stopped")

        # 13. Viewer mới mở link đã kết thúc → nhận ended ngay
        v3 = await websockets.connect(f"{wsbase}/ws/view/{token}")
        end3 = await recv_json(v3)
        code3 = await expect_closed(v3)
        check("mở link đã dừng → nhận ended(stopped), đóng 4410", end3.get("reason") == "stopped" and code3 == 4410, f"code={code3}")

        # 14. Hết hạn theo TTL
        st, s2 = http_json("POST", base + "/api/sessions", {"ttl_seconds": 2, "label": "Hết hạn"}, key=KEY)
        tok2 = s2["token"]
        v4 = await websockets.connect(f"{wsbase}/ws/view/{tok2}")
        meta4 = await recv_json(v4)
        end4 = await recv_json(v4, timeout=6.0)
        code4 = await expect_closed(v4)
        st, sbody = http_json("GET", f"{base}/api/sessions/{tok2}", key=KEY)
        check(
            "phiên hết hạn TTL → viewer nhận ended(expired) và đóng 1000",
            meta4.get("type") == "meta" and end4.get("reason") == "expired" and code4 == 1000 and sbody.get("ended_reason") == "expired",
            f"reason={end4.get('reason')}, code={code4}",
        )

        # 15. Token không tồn tại qua WebSocket
        v5 = await websockets.connect(f"{wsbase}/ws/view/khong-ton-tai")
        err5 = await recv_json(v5)
        code5 = await expect_closed(v5)
        check("WS viewer token sai → error not_found, đóng 4404", err5.get("code") == "not_found" and code5 == 4404, f"code={code5}")

        # 16. Hai publisher cùng lúc
        st, s3 = http_json("POST", base + "/api/sessions", {"ttl_seconds": 60, "label": "Trùng"}, key=KEY)
        tok3 = s3["token"]
        pub_a = await websockets.connect(f"{wsbase}/ws/pub/{tok3}?key={KEY}")
        await recv_json(pub_a)
        pub_b = await websockets.connect(f"{wsbase}/ws/pub/{tok3}?key={KEY}")
        err_b = await recv_json(pub_b)
        code_b = await expect_closed(pub_b)
        check("publisher thứ hai bị từ chối (already_publishing/4409)", err_b.get("code") == "already_publishing" and code_b == 4409, f"code={code_b}")
        await pub_a.close()
        await asyncio.sleep(0.4)
        st, sbody = http_json("GET", f"{base}/api/sessions/{tok3}", key=KEY)
        check("publisher đóng đột ngột → phiên kết thúc (publisher_closed)", sbody.get("ended_reason") == "publisher_closed", f"reason={sbody.get('ended_reason')}")

        # 17. DELETE thu hồi phiên
        st, s4 = http_json("POST", base + "/api/sessions", {"ttl_seconds": 60, "label": "Thu hồi"}, key=KEY)
        tok4 = s4["token"]
        st_no, _ = http_json("DELETE", f"{base}/api/sessions/{tok4}")
        st_ok, body_ok = http_json("DELETE", f"{base}/api/sessions/{tok4}", key=KEY)
        check("DELETE thu hồi phiên: thiếu khoá 403, có khoá 200", st_no == 403 and st_ok == 200 and body_ok.get("ended_reason") == "stopped", f"{st_no}/{st_ok}")

        # 18. Khoá sai ở API
        st, _ = http_json("POST", base + "/api/sessions", {"ttl_seconds": 60}, key="sai-khoa")
        check("tạo phiên với khoá sai bị từ chối (403)", st == 403, f"HTTP {st}")

    finally:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        except Exception:
            pass

    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print(f"\nKẾT QUẢ: {passed}/{total} kiểm tra đạt.")
    return 0 if passed == total else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(asyncio.run(main()))

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kiểm thử nhanh tích hợp server.py + broadcaster.py (chế độ --demo) + viewer.

  - Khởi động server.py ở cổng ngẫu nhiên.
  - Chạy broadcaster.py --demo --ttl 10 (in link + QR, phát minimap giả lập).
  - Đọc link trong stdout của broadcaster, kết nối như một người xem,
    nhận khung JPEG thật và giải mã bằng Pillow.
  - Chờ phiên hết hạn TTL, xác nhận viewer nhận ended(expired) và broadcaster tự thoát.

Chạy:  .venv\\Scripts\\python.exe smoke_test.py
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import websockets
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_healthz(base: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=1.5) as resp:
                if resp.status == 200 and json.loads(resp.read()).get("ok"):
                    return True
        except Exception:
            time.sleep(0.15)
    return False


async def run_check(port: int):
    base = f"http://127.0.0.1:{port}"
    wsbase = f"ws://127.0.0.1:{port}"
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    server = subprocess.Popen(
        [sys.executable, "-u", str(BASE_DIR / "server.py"), "--port", str(port), "--quiet"],
        cwd=str(BASE_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
    )
    bc = None
    results = []

    def check(name, cond, extra=""):
        ok = bool(cond)
        results.append((name, ok))
        print(("PASS  " if ok else "FAIL  ") + name + (f"  [{extra}]" if extra else ""))

    try:
        check("server.py chạy và /healthz OK", wait_healthz(base))
        if not results[-1][1]:
            return results

        bc = subprocess.Popen(
            [sys.executable, "-u", str(BASE_DIR / "broadcaster.py"), "--server", base,
             "--demo", "--ttl", "10", "--fps", "8", "--label", "Smoke Demo"],
            cwd=str(BASE_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
        )
        lines = []
        link_re = re.compile(r"(http://\S+/s/([A-Za-z0-9_\-]+))")

        def reader():
            for raw in bc.stdout:
                lines.append(raw.decode("utf-8", "replace").rstrip("\n"))

        th = threading.Thread(target=reader, daemon=True)
        th.start()

        link = None
        token = None
        deadline = time.time() + 25
        while time.time() < deadline and link is None:
            for line in list(lines):
                m = link_re.search(line)
                if m:
                    link, token = m.group(1), m.group(2)
                    break
            if link is None:
                await asyncio.sleep(0.1)
        check("broadcaster tạo link chia sẻ và in ra", bool(link), link or "không thấy link")

        out_dir = BASE_DIR / "out"
        qr_path = out_dir / "share_qr.png"
        check("broadcaster lưu ảnh QR", qr_path.exists() and qr_path.stat().st_size > 500, f"{qr_path.name}: {qr_path.stat().st_size if qr_path.exists() else 0} B")

        if link is not None:
            v = await websockets.connect(f"{wsbase}/ws/view/{token}")
            meta = json.loads(await asyncio.wait_for(v.recv(), 5))
            check("viewer nhận meta (nhãn 'Smoke Demo')", meta.get("type") == "meta" and meta.get("label") == "Smoke Demo", str(meta.get("label")))

            sizes = []
            frame = None
            t_end = time.time() + 3.0
            while time.time() < t_end:
                try:
                    msg = await asyncio.wait_for(v.recv(), 2.0)
                except asyncio.TimeoutError:
                    break
                if isinstance(msg, (bytes, bytearray)):
                    frame = bytes(msg)
                    sizes.append(len(frame))
            decoded = None
            if frame is not None:
                try:
                    img = Image.open(io.BytesIO(frame))
                    img.load()
                    decoded = img.size
                    if not frame.startswith(b"\xff\xd8\xff"):
                        decoded = None
                except Exception:
                    decoded = None
            check(
                "viewer nhận >= 5 khung JPEG hợp lệ trong 3 giây",
                len(sizes) >= 5 and decoded is not None,
                f"{len(sizes)} khung, ~{sum(sizes) // max(len(sizes), 1) / 1024:.1f} KB/khung, kích thước {decoded}",
            )
            if frame is not None:
                out_dir.mkdir(exist_ok=True)
                (out_dir / "smoke_frame.jpg").write_bytes(frame)
                print(f"       khung mẫu đã lưu: {out_dir / 'smoke_frame.jpg'}")

            ended_reason = None
            deadline = time.time() + 14
            while time.time() < deadline:
                try:
                    msg = await asyncio.wait_for(v.recv(), 10.0)
                except websockets.exceptions.ConnectionClosed:
                    break
                except asyncio.TimeoutError:
                    break
                if isinstance(msg, str):
                    data = json.loads(msg)
                    if data.get("type") == "ended":
                        ended_reason = data.get("reason")
                        break
            check("hết hạn TTL → viewer nhận ended(expired)", ended_reason == "expired", f"reason={ended_reason}")
            try:
                await v.close()
            except Exception:
                pass

        try:
            rc = bc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            bc.terminate()
            rc = -1
        text = "\n".join(lines)
        check(
            "broadcaster tự thoát sau khi hết hạn (mã 0, có thông báo)",
            rc == 0 and "hết hạn" in text.lower() and "LINK CHIA SẺ MINIMAP" in text and "Tổng đã phát" in text,
            f"exit={rc}",
        )
    finally:
        for p in (bc, server):
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass

    return results


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    port = free_port()
    results = asyncio.run(run_check(port))
    passed = sum(1 for _, ok in results if ok)
    print(f"\nKẾT QUẢ SMOKE: {passed}/{len(results)} kiểm tra đạt.")
    return 0 if passed == len(results) and results else 1


if __name__ == "__main__":
    sys.exit(main())

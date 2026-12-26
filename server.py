#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Liên Quân Minimap Share — máy chủ relay.

Luồng hoạt động:
  1. Người phát (broadcaster.py) gọi POST /api/sessions để tạo một phiên,
     nhận về token ngẫu nhiên và link dạng /s/<token>.
  2. Người phát mở WebSocket /ws/pub/<token> và đẩy từng khung JPEG của minimap.
  3. Ai mở link /s/<token> sẽ nhận trang viewer, kết nối /ws/view/<token>
     và thấy minimap trực tiếp (khung mới nhất được giữ trong bộ nhớ đệm).

Đặc điểm an toàn:
  - Token 128-bit ngẫu nhiên (bearer link), không đoán được.
  - Link tự hết hạn sau TTL (mặc định 45 phút, tối đa 3 giờ) và có thể thu hồi.
  - Không ghi khung hình xuống đĩa; chỉ giữ khung mới nhất trong RAM.
  - Giới hạn kích thước khung (512 KB), tần suất phát (~25 fps), số người xem.
  - Tạo/thu hồi phiên chỉ dành cho máy cục bộ (hoặc cần X-Admin-Key).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
VIEWER_FILE = WEB_DIR / "viewer.html"

# ---------------------------------------------------------------------------
# Cấu hình (có thể ghi đè bằng biến môi trường / tham số dòng lệnh)
# ---------------------------------------------------------------------------
ADMIN_KEY = os.environ.get("MINIMAP_ADMIN_KEY", "").strip()

MAX_FRAME_BYTES = 512 * 1024          # kích thước tối đa một khung JPEG
MIN_FRAME_INTERVAL = 0.04             # ~25 fps tối đa được chấp nhận
MAX_VIEWERS_PER_SESSION = int(os.environ.get("MINIMAP_MAX_VIEWERS", "32"))
MAX_SESSIONS = int(os.environ.get("MINIMAP_MAX_SESSIONS", "64"))
SESSION_RETENTION_SECONDS = 600.0     # giữ "bia mộ" phiên đã kết thúc 10 phút
DEFAULT_TTL_SECONDS = 45 * 60
MAX_TTL_SECONDS = 3 * 3600
JPEG_MAGIC = b"\xff\xd8\xff"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost", "testclient"}

# ---------------------------------------------------------------------------
# Trạng thái trong bộ nhớ
# ---------------------------------------------------------------------------


@dataclass
class Viewer:
    ws: WebSocket
    queue: "asyncio.Queue[Any]" = field(default_factory=lambda: asyncio.Queue(maxsize=2))
    sent: int = 0
    dropped: int = 0


@dataclass
class Session:
    token: str
    label: str
    created_at: float
    expires_at: float
    publisher: Optional[WebSocket] = None
    viewers: dict[int, Viewer] = field(default_factory=dict)
    next_viewer_id: int = 0
    last_frame: Optional[bytes] = None
    seq: int = 0
    frames: int = 0
    bytes_in: int = 0
    rejected_frames: int = 0
    throttled_frames: int = 0
    last_publish: float = 0.0
    ended_reason: Optional[str] = None
    ended_at: Optional[float] = None


SESSIONS: dict[str, Session] = {}


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def load_viewer_html() -> str:
    try:
        return VIEWER_FILE.read_text(encoding="utf-8")
    except OSError:
        return (
            "<!doctype html><html lang='vi'><meta charset='utf-8'>"
            "<title>Thiếu giao diện</title><body style='background:#0b0d12;color:#eee;"
            "font-family:sans-serif;padding:40px'><h2>Thiếu tệp web/viewer.html</h2>"
            "<p>Hãy chép đầy đủ thư mục dự án rồi chạy lại máy chủ.</p></body></html>"
        )


def _is_admin_key_ok(candidate: Optional[str]) -> bool:
    if not ADMIN_KEY:
        return False
    if not candidate:
        return False
    return secrets.compare_digest(candidate.encode("utf-8"), ADMIN_KEY.encode("utf-8"))


def is_admin_request(request: Request) -> bool:
    """Có quyền quản trị nếu gửi đúng X-Admin-Key, hoặc (khi không đặt khoá) gọi từ máy cục bộ."""
    header_key = request.headers.get("x-admin-key")
    if ADMIN_KEY:
        return _is_admin_key_ok(header_key)
    host = request.client.host if request.client else ""
    return host in LOOPBACK_HOSTS


def is_admin_ws(ws: WebSocket) -> bool:
    candidate = ws.query_params.get("key") or ws.headers.get("x-admin-key")
    if ADMIN_KEY:
        return _is_admin_key_ok(candidate)
    host = ws.client.host if ws.client else ""
    return host in LOOPBACK_HOSTS


def _queue_force(queue: "asyncio.Queue[Any]", item: Any) -> None:
    """Đẩy phần tử vào hàng đợi; nếu đầy thì bỏ phần tử cũ nhất."""
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass


def _viewer_meta(session: Session) -> str:
    return json.dumps(
        {
            "type": "meta",
            "label": session.label,
            "seq": session.seq,
            "expires_at": session.expires_at,
            "server_time": time.time(),
            "viewers": len(session.viewers),
            "has_frame": session.last_frame is not None,
        }
    )


def notify_viewers(session: Session, exclude: Optional[int] = None) -> None:
    if session.ended_reason:
        return
    meta = _viewer_meta(session)
    for viewer_id, viewer in list(session.viewers.items()):
        if viewer_id == exclude:
            continue
        _queue_force(viewer.queue, meta)


def fan_out_frame(session: Session, frame: bytes) -> None:
    for viewer in list(session.viewers.values()):
        try:
            viewer.queue.put_nowait(frame)
        except asyncio.QueueFull:
            # Người xem chậm: bỏ khung cũ để luôn hiển thị khung mới nhất.
            try:
                viewer.queue.get_nowait()
                viewer.dropped += 1
            except asyncio.QueueEmpty:
                pass
            try:
                viewer.queue.put_nowait(frame)
            except asyncio.QueueFull:
                viewer.dropped += 1


async def end_session(session: Session, reason: str) -> None:
    """Kết thúc phiên: báo cho mọi người xem và người phát, đóng kết nối."""
    if session.ended_reason:
        return
    session.ended_reason = reason
    session.ended_at = time.time()
    payload = json.dumps({"type": "ended", "reason": reason})

    for viewer in list(session.viewers.values()):
        _queue_force(viewer.queue, payload)
        _queue_force(viewer.queue, None)  # tín hiệu đóng sau khi gửi xong

    pub = session.publisher
    if pub is not None:
        try:
            await pub.send_text(json.dumps({"type": "ended", "reason": reason}))
            await pub.close(code=4000)
        except Exception:
            pass


async def _cleanup_loop() -> None:
    while True:
        try:
            now = time.time()
            for session in list(SESSIONS.values()):
                if session.ended_reason is None and now >= session.expires_at:
                    await end_session(session, "expired")
                elif (
                    session.ended_reason is not None
                    and session.ended_at is not None
                    and now - session.ended_at > SESSION_RETENTION_SECONDS
                ):
                    SESSIONS.pop(session.token, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(0.5)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


app = FastAPI(title="Liên Quân Minimap Share", docs_url=None, redoc_url=None, lifespan=lifespan)


# ---------------------------------------------------------------------------
# Trang HTML
# ---------------------------------------------------------------------------

LANDING_HTML = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Liên Quân Minimap Share</title>
<style>
 body{margin:0;min-height:100vh;display:grid;place-items:center;background:#080a0f;color:#e8eaf0;
      font-family:"Segoe UI",system-ui,Arial,sans-serif}
 .card{max-width:560px;padding:28px 30px;border:1px solid #232838;border-radius:14px;background:#11141c}
 h1{font-size:20px;margin:0 0 10px;color:#e9b949;letter-spacing:.04em}
 p{color:#aab0c0;line-height:1.6;font-size:14px;margin:8px 0}
 code{background:#0b0e15;border:1px solid #232838;border-radius:6px;padding:1px 6px;font-size:13px;color:#dfe3ee}
</style></head><body><div class="card">
<h1>LIÊN QUÂN · MINIMAP SHARE</h1>
<p>Máy chủ đang chạy. Link xem minimap được tạo từ công cụ phát
(<code>broadcaster.py</code>) trong lúc đang ở trong trận đấu.</p>
<p>Mỗi link có dạng <code>/s/&lt;token&gt;</code>, tự hết hạn theo thời gian trận đấu và
chỉ hiển thị đúng những gì người chơi nhìn thấy trên màn hình.</p>
</div></body></html>"""

NOT_FOUND_HTML = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Link không hợp lệ • Liên Quân Minimap</title>
<style>
 body{margin:0;min-height:100vh;display:grid;place-items:center;background:#080a0f;color:#e8eaf0;
      font-family:"Segoe UI",system-ui,Arial,sans-serif;text-align:center;padding:20px}
 h1{font-size:22px;margin:0 0 8px;color:#e9b949}
 p{color:#aab0c0;font-size:14px;max-width:420px;line-height:1.6}
</style></head><body><div>
<h1>Link không hợp lệ hoặc đã hết hạn</h1>
<p>Link chia sẻ minimap không tồn tại, đã bị thu hồi hoặc đã quá hạn lưu giữ.
Hãy xin người phát một link mới trong trận đấu.</p>
</div></body></html>"""


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(LANDING_HTML)


@app.get("/favicon.ico")
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    return JSONResponse({"ok": True, "sessions": len(SESSIONS), "time": time.time()})


# ---------------------------------------------------------------------------
# API quản lý phiên (chỉ máy cục bộ / admin key)
# ---------------------------------------------------------------------------


@app.post("/api/sessions")
async def create_session(request: Request) -> JSONResponse:
    if not is_admin_request(request):
        raise HTTPException(status_code=403, detail="Chỉ máy đang phát mới được tạo phiên chia sẻ.")

    body: dict = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        pass

    try:
        ttl = int(body.get("ttl_seconds", DEFAULT_TTL_SECONDS))
    except (TypeError, ValueError):
        ttl = DEFAULT_TTL_SECONDS
    ttl = max(2, min(MAX_TTL_SECONDS, ttl))

    label = str(body.get("label", "Trận đấu")).strip()[:80] or "Trận đấu"

    # Dọn phiên đã kết thúc quá hạn lưu giữ, rồi kiểm tra giới hạn.
    now = time.time()
    for s in list(SESSIONS.values()):
        if s.ended_reason and s.ended_at and now - s.ended_at > SESSION_RETENTION_SECONDS:
            SESSIONS.pop(s.token, None)
    if len(SESSIONS) >= MAX_SESSIONS:
        raise HTTPException(status_code=429, detail="Quá nhiều phiên đang tồn tại, thử lại sau.")

    token = secrets.token_urlsafe(16)
    while token in SESSIONS:
        token = secrets.token_urlsafe(16)

    SESSIONS[token] = Session(token=token, label=label, created_at=now, expires_at=now + ttl)
    return JSONResponse(
        {
            "token": token,
            "path": f"/s/{token}",
            "label": label,
            "ttl_seconds": ttl,
            "expires_at": now + ttl,
            "server_time": now,
        }
    )


@app.get("/api/sessions/{token}")
async def session_status(token: str, request: Request) -> JSONResponse:
    if not is_admin_request(request):
        raise HTTPException(status_code=403, detail="Thiếu quyền quản trị.")
    session = SESSIONS.get(token)
    if session is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiên.")
    return JSONResponse(
        {
            "token": session.token,
            "label": session.label,
            "active": session.ended_reason is None,
            "created_at": session.created_at,
            "expires_at": session.expires_at,
            "server_time": time.time(),
            "viewers": len(session.viewers),
            "has_publisher": session.publisher is not None,
            "has_frame": session.last_frame is not None,
            "seq": session.seq,
            "frames": session.frames,
            "bytes_in": session.bytes_in,
            "rejected_frames": session.rejected_frames,
            "throttled_frames": session.throttled_frames,
            "ended_reason": session.ended_reason,
        }
    )


@app.delete("/api/sessions/{token}")
async def stop_session(token: str, request: Request) -> JSONResponse:
    if not is_admin_request(request):
        raise HTTPException(status_code=403, detail="Thiếu quyền quản trị.")
    session = SESSIONS.get(token)
    if session is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiên.")
    await end_session(session, "stopped")
    return JSONResponse({"ok": True, "ended_reason": session.ended_reason})


# ---------------------------------------------------------------------------
# Trang xem minimap
# ---------------------------------------------------------------------------


@app.get("/s/{token}", response_class=HTMLResponse)
async def share_page(token: str) -> HTMLResponse:
    session = SESSIONS.get(token)
    if session is None:
        return HTMLResponse(NOT_FOUND_HTML, status_code=404)
    return HTMLResponse(load_viewer_html())


# ---------------------------------------------------------------------------
# WebSocket: người xem
# ---------------------------------------------------------------------------


async def _viewer_sender(viewer: Viewer) -> None:
    ws = viewer.ws
    try:
        while True:
            item = await viewer.queue.get()
            if item is None:  # tín hiệu đóng
                break
            if isinstance(item, (bytes, bytearray)):
                await ws.send_bytes(item)
                viewer.sent += 1
            else:
                await ws.send_text(item)
    except asyncio.CancelledError:
        raise
    except Exception:
        return


async def _viewer_receiver(ws: WebSocket) -> None:
    try:
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                return
            # Người xem không gửi dữ liệu; bỏ qua mọi thứ khác.
    except (WebSocketDisconnect, RuntimeError, Exception):
        return


@app.websocket("/ws/view/{token}")
async def ws_view(ws: WebSocket, token: str) -> None:
    await ws.accept()
    session = SESSIONS.get(token)
    if session is None:
        await ws.send_text(json.dumps({"type": "error", "code": "not_found", "message": "Link không hợp lệ hoặc đã hết hạn."}))
        await ws.close(code=4404)
        return
    if session.ended_reason:
        await ws.send_text(json.dumps({"type": "ended", "reason": session.ended_reason}))
        await ws.close(code=4410)
        return
    if len(session.viewers) >= MAX_VIEWERS_PER_SESSION:
        await ws.send_text(json.dumps({"type": "error", "code": "full", "message": "Phòng xem đã đủ người."}))
        await ws.close(code=4429)
        return

    viewer_id = session.next_viewer_id
    session.next_viewer_id += 1
    viewer = Viewer(ws=ws)
    session.viewers[viewer_id] = viewer
    try:
        await ws.send_text(_viewer_meta(session))
    except Exception:
        session.viewers.pop(viewer_id, None)
        return
    if session.last_frame is not None:
        _queue_force(viewer.queue, session.last_frame)
    notify_viewers(session, exclude=viewer_id)

    sender = asyncio.create_task(_viewer_sender(viewer))
    receiver = asyncio.create_task(_viewer_receiver(ws))
    try:
        done, pending = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        session.viewers.pop(viewer_id, None)
        notify_viewers(session)
        try:
            await ws.close(code=1000)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# WebSocket: người phát (broadcaster)
# ---------------------------------------------------------------------------


@app.websocket("/ws/pub/{token}")
async def ws_pub(ws: WebSocket, token: str) -> None:
    await ws.accept()
    if not is_admin_ws(ws):
        await ws.send_text(json.dumps({"type": "error", "code": "forbidden", "message": "Sai hoặc thiếu khoá quản trị."}))
        await ws.close(code=4403)
        return
    session = SESSIONS.get(token)
    if session is None:
        await ws.send_text(json.dumps({"type": "error", "code": "not_found", "message": "Phiên không tồn tại."}))
        await ws.close(code=4404)
        return
    if session.ended_reason:
        await ws.send_text(json.dumps({"type": "error", "code": "ended", "message": "Phiên đã kết thúc."}))
        await ws.close(code=4410)
        return
    if session.publisher is not None:
        await ws.send_text(json.dumps({"type": "error", "code": "already_publishing", "message": "Phiên đang có người phát."}))
        await ws.close(code=4409)
        return

    session.publisher = ws
    stop_reason: Optional[str] = None
    try:
        await ws.send_text(
            json.dumps(
                {
                    "type": "ready",
                    "token": token,
                    "expires_at": session.expires_at,
                    "server_time": time.time(),
                    "max_frame_bytes": MAX_FRAME_BYTES,
                }
            )
        )
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                break
            data = message.get("bytes")
            if data is not None:
                if len(data) > MAX_FRAME_BYTES:
                    session.rejected_frames += 1
                    continue
                if not data.startswith(JPEG_MAGIC):
                    session.rejected_frames += 1
                    continue
                now = time.monotonic()
                if now - session.last_publish < MIN_FRAME_INTERVAL:
                    session.throttled_frames += 1
                    continue
                session.last_publish = now
                session.last_frame = data
                session.seq += 1
                session.frames += 1
                session.bytes_in += len(data)
                fan_out_frame(session, data)
                continue

            text = message.get("text")
            if text:
                try:
                    obj = json.loads(text)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                mtype = obj.get("type")
                if mtype == "stop":
                    stop_reason = "stopped"
                    break
                if mtype == "label":
                    new_label = str(obj.get("label", "")).strip()[:80]
                    if new_label:
                        session.label = new_label
                        notify_viewers(session)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if session.publisher is ws:
            session.publisher = None
        if not session.ended_reason:
            await end_session(session, stop_reason or "publisher_closed")


# ---------------------------------------------------------------------------
# Điểm khởi chạy
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Máy chủ relay chia sẻ minimap Liên Quân")
    parser.add_argument("--host", default="127.0.0.1", help="Địa chỉ lắng nghe (mặc định 127.0.0.1; dùng 0.0.0.0 để chia sẻ trong LAN)")
    parser.add_argument("--port", type=int, default=8765, help="Cổng lắng nghe (mặc định 8765)")
    parser.add_argument("--admin-key", default=os.environ.get("MINIMAP_ADMIN_KEY", ""), help="Khoá quản trị cho API tạo phiên và kênh phát")
    parser.add_argument("--quiet", action="store_true", help="Ẩn bớt log truy cập")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    global ADMIN_KEY
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = parse_args(argv)
    ADMIN_KEY = (args.admin_key or "").strip()
    print("=" * 64)
    print("  Liên Quân Minimap Share — máy chủ relay")
    print(f"  Địa chỉ      : http://{args.host}:{args.port}")
    print(f"  Khoá quản trị: {'đã đặt' if ADMIN_KEY else 'không đặt (chỉ máy cục bộ được tạo phiên)'}")
    print("  Tạo link bằng: broadcaster.py (xem README.md)")
    print("=" * 64)
    log_level = "warning" if args.quiet else "info"
    uvicorn.run(app, host=args.host, port=args.port, log_level=log_level, access_log=not args.quiet)


if __name__ == "__main__":
    main()

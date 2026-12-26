#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Liên Quân Minimap Share — chọn vùng minimap trên màn hình.

Cách dùng nhanh:
  1) python pick_region.py --list                 # xem kích thước/tọa độ các màn hình
  2) python pick_region.py --shot screen.png      # chụp toàn màn hình
     Mở screen.png bằng Paint, rê chuột tới 2 góc đối diện của minimap,
     đọc toạ độ (x, y) ở thanh trạng thái → suy ra X,Y,W,H.
  3) python pick_region.py --crop 20,120,260,260 --out crop.png
     Xem trước đúng vùng sẽ phát (crop.png) để chắc chắn không cắt nhầm.
"""
from __future__ import annotations

import argparse
import contextlib
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def open_mss():
    """Mở mss tương thích cả bản mới (mss.MSS) lẫn bản cũ (mss.mss())."""
    import mss

    factory = getattr(mss, "MSS", None) or mss.mss
    return factory()


def main(argv=None) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Xem/chọn vùng minimap trên màn hình")
    parser.add_argument("--list", action="store_true", help="Liệt kê các màn hình")
    parser.add_argument("--monitor", type=int, default=1, help="Chỉ số màn hình cho --shot (1 = màn hình chính)")
    parser.add_argument("--shot", metavar="OUT.png", help="Chụp màn hình ra tệp PNG")
    parser.add_argument("--crop", metavar="X,Y,W,H", help="Chụp thử đúng vùng minimap")
    parser.add_argument("--out", default="crop.png", help="Tệp đầu ra cho --crop (mặc định crop.png)")
    args = parser.parse_args(argv)

    from PIL import Image, ImageStat

    if not (args.list or args.shot or args.crop):
        parser.print_help()
        return

    with contextlib.closing(open_mss()) as sct:
        if args.list:
            for i, m in enumerate(sct.monitors):
                name = "TẤT CẢ màn hình (màn hình ảo)" if i == 0 else f"Màn hình {i}"
                print(f"[{i}] {name}: left={m['left']} top={m['top']} width={m['width']} height={m['height']}")

        if args.shot:
            if args.monitor < 0 or args.monitor >= len(sct.monitors):
                raise SystemExit(f"--monitor phải nằm trong khoảng 0..{len(sct.monitors) - 1}")
            mon = sct.monitors[args.monitor]
            shot = sct.grab(mon)
            out = Path(args.shot)
            out.parent.mkdir(parents=True, exist_ok=True)
            Image.frombytes("RGB", shot.size, shot.rgb).save(out)
            print(f"Đã chụp màn hình [{args.monitor}] → {out.resolve()} ({mon['width']}x{mon['height']})")
            if mon["left"] or mon["top"]:
                print(
                    f"Lưu ý: màn hình này bắt đầu tại left={mon['left']}, top={mon['top']}; "
                    "nếu đọc toạ độ trong ảnh Paint thì cộng thêm offset này để có toạ độ màn hình ảo."
                )
            print("Mẹo: mở ảnh trong Paint, rê chuột tới góc trên-trái và góc dưới-phải của minimap,")
            print("     đọc (x, y) ở thanh trạng thái → W = x2 - x1, H = y2 - y1.")

        if args.crop:
            parts = [p.strip() for p in args.crop.split(",")]
            if len(parts) != 4:
                raise SystemExit("--crop phải có dạng X,Y,W,H")
            try:
                x, y, w, h = (int(float(p)) for p in parts)
            except ValueError:
                raise SystemExit("--crop phải gồm 4 số: X,Y,W,H")
            if w <= 0 or h <= 0:
                raise SystemExit("--crop: W và H phải > 0")
            shot = sct.grab({"left": x, "top": y, "width": w, "height": h})
            img = Image.frombytes("RGB", shot.size, shot.rgb)
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            img.save(out)
            mean_luma = ImageStat.Stat(img.convert("L")).mean[0]
            print(f"Đã chụp vùng ({x},{y},{w},{h}) → {out.resolve()} ({w}x{h}), độ sáng trung bình: {mean_luma:.1f}/255")
            if mean_luma < 3:
                print("CẢNH BÁO: ảnh gần như toàn màu đen. Có thể toạ độ sai, cửa sổ bị che,")
                print("         hoặc game/emulator đang bảo vệ nội dung (thử chế độ cửa sổ thay vì toàn màn hình).")


if __name__ == "__main__":
    main()

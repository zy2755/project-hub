#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把项目管家打包成单文件 exe。

    python build_exe.py              打一个 dist/ProjectHub.exe
    python build_exe.py --icon-only  只重新生成 assets/app.ico

为什么自己画图标：
    这台机器没装 Pillow，而 PyInstaller 需要一个 .ico。与其为了一个图标去装
    一整套图像库，不如直接用 zlib 手写 PNG / ICO —— 形状简单（圆角方块 + 文件夹），
    几十行就够，还省掉了构建时的额外依赖。

打包后的目录关系（这点很关键）：
    web/    → 被塞进 exe 内部的临时解压目录，每次启动路径都变（server.py 里的 RES_DIR）
    data/   → 落在 exe 旁边，跟着程序走（APP_DIR）
    所以换台机器只要拷 exe，第一次运行会在旁边自建 data/。
"""

from __future__ import annotations

import math
import struct
import subprocess
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
ICO = ASSETS / "app.ico"
WEB = ROOT / "web"
EXE_NAME = "ProjectHub"

# 图标配色：跟界面主色一致（靛蓝），文件夹用白
BG_TOP = (99, 91, 240)
BG_BOTTOM = (67, 56, 202)
FG = (255, 255, 255)


# ─────────────────────────── 画图标 ───────────────────────────

def _round_rect(x: float, y: float, x0: float, y0: float,
                x1: float, y1: float, r: float) -> bool:
    """点 (x,y) 是否落在圆角矩形里。"""
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _shade(s: int) -> list[bytes]:
    """
    生成 size×size 的 RGBA 像素行。

    每个像素取 3×3 个采样点，按「预乘 alpha」累加再还原 —— 这样圆角和外轮廓
    是平滑过渡的，不会出现锯齿。直接拿中心点判断颜色、只对 alpha 做平均，
    边缘会出现「半透明但颜色是纯内部色」的硬边。
    """
    out: list[bytes] = []
    for py in range(s):
        row = bytearray()
        for px in range(s):
            sr = sg = sb = sa = 0.0
            for sy in range(3):
                for sx in range(3):
                    x = (px + (sx + 0.5) / 3) / s
                    y = (py + (sy + 0.5) / 3) / s
                    if _is_folder(x, y):
                        col, a = FG, 255.0
                    elif _is_bg(x, y):
                        col, a = _bg_at(y), 255.0
                    else:
                        continue
                    sr += col[0] * a
                    sg += col[1] * a
                    sb += col[2] * a
                    sa += a
            if sa <= 0:
                row += b"\x00\x00\x00\x00"
                continue
            row += bytes((
                round(sr / sa), round(sg / sa), round(sb / sa),
                round(sa / 9),                     # 9 个采样，覆盖率即 alpha
            ))
        out.append(bytes(row))
    return out


def _bg_at(y: float) -> tuple[int, int, int]:
    """底板颜色竖向渐变。"""
    t = min(1.0, max(0.0, y))
    return tuple(round(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3))


def _is_bg(x: float, y: float) -> bool:
    """底板：0.06~0.94 的圆角方块。"""
    return _round_rect(x, y, 0.06, 0.06, 0.94, 0.94, 0.20)


def _is_folder(x: float, y: float) -> bool:
    """白色文件夹：上面一个小标签，下面一个主体。"""
    tab = _round_rect(x, y, 0.26, 0.30, 0.50, 0.42, 0.035)
    body = _round_rect(x, y, 0.26, 0.375, 0.74, 0.70, 0.045)
    return tab or body


def _png(rows: list[bytes], s: int) -> bytes:
    raw = b"".join(b"\x00" + r for r in rows)
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", s, s, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def _ico(rows: list[bytes], s: int) -> bytes:
    """
    32 位 BMP 版 ICO。

    没用更省体积的「PNG 压缩 ICO」—— 那个格式要求 Vista 以上，而 PyInstaller
    往 exe 里塞图标走的是老 win32 API，对 PNG 压缩的条目支持不稳。BMP 版笨重些，
    但一定能用。
    """
    xor = bytearray()
    for y in range(s - 1, -1, -1):          # BMP 是自下而上存的
        row = rows[y]
        for x in range(s):
            r, g, b, a = row[x * 4:x * 4 + 4]
            xor += bytes((b, g, r, a))
    mask_stride = ((s + 31) // 32) * 4
    mask = bytes(mask_stride * s)           # 全 0：没有"透明"位，alpha 说了算
    head = struct.pack("<IiiHHIIiiII", 40, s, s * 2, 1, 32, 0, len(xor) + len(mask), 0, 0, 0, 0)
    img = head + bytes(xor) + mask
    return (struct.pack("<HHH", 0, 1, 1)
            + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(img), 22)
            + img)


def make_icon(size: int = 256) -> Path:
    ASSETS.mkdir(parents=True, exist_ok=True)
    rows = _shade(size)
    (ASSETS / "app.png").write_bytes(_png(rows, size))
    ICO.write_bytes(_ico(rows, size))
    print(f"图标已生成：{ICO.relative_to(ROOT)}（{ICO.stat().st_size // 1024} KB）")
    return ICO


# ─────────────────────────── 打包 ───────────────────────────

def build() -> int:
    if not (WEB / "index.html").is_file():
        print(f"[x] 找不到 {WEB / 'index.html'}，是不是不在项目根目录跑？")
        return 1
    if not ICO.is_file():
        make_icon()

    # 先确认这个解释器里真有 PyInstaller。直接调的话，一台机器装了不止一个
    # Python 时很容易撞上「No module named PyInstaller」，而真正的原因是这个
    # `python` 不是装了依赖的那个 —— 光看报错会以为是 PyInstaller 坏了。
    probe = subprocess.run([sys.executable, "-c", "import PyInstaller"],
                           capture_output=True)
    if probe.returncode != 0:
        print(f"[x] 这个 Python 里没有 PyInstaller：{sys.executable}")
        print("    装一下：  python -m pip install pyinstaller")
        print("    或者用装了它的解释器跑：  C:\\Python314\\python.exe build_exe.py")
        return 1

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--noconsole",
        "--name", EXE_NAME,
        "--add-data", f"{WEB};web",
        "--icon", str(ICO),
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
        str(ROOT / "server.py"),
    ]
    print("正在打包，第一次要一两分钟…\n")
    code = subprocess.call(cmd, cwd=str(ROOT))
    if code != 0:
        print("\n[x] 打包失败，看上面 PyInstaller 的报错。")
        return code
    exe = ROOT / "dist" / f"{EXE_NAME}.exe"
    if exe.is_file():
        print(f"\n[ok] {exe}  （{exe.stat().st_size / 1024 / 1024:.1f} MB）")
        print("     双击就能用；数据目录 data/ 会自动建在 exe 旁边。")
    return 0


if __name__ == "__main__":
    if "--icon-only" in sys.argv:
        make_icon()
        raise SystemExit(0)
    raise SystemExit(build())

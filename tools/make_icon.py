#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
图标流水线：assets/icon.svg（矢量母版）→ 各尺寸透明 PNG → 多尺寸 app.ico

为什么不让 build_exe.py 继续「用代码画」图标：
    手写几何能画出来的只有圆角方块和文件夹，而图标需要在 16 像素的任务栏上
    仍然看得出「这是管 Git 项目的」。矢量母版用浏览器光栅化，缩放、渐变、
    投影都按目标尺寸重新计算，比先画大再缩小锐利得多。

用法：
    python tools/make_icon.py            # 生成全部尺寸 + app.ico
    python tools/make_icon.py --preview  # 顺带出一张对比预览图

依赖：
    - Microsoft Edge（负责把 SVG 光栅化，Windows 自带）
    - Pillow（只用来读回校验，生成 ICO 走的是自己写的 BMP 封装）
"""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
WEB = ROOT / "web"
SVG = ASSETS / "icon.svg"
ICO = ASSETS / "app.ico"

# Windows 实际会用到的尺寸：任务栏 16/24/32，资源管理器大图标 48/64/128/256
SIZES = [16, 24, 32, 48, 64, 128, 256]

# 网页拿来做 favicon 的尺寸。任务栏图标是 Edge --app 窗口从 favicon 取的：
# 高 DPI 下（125% / 150% / 200%）需要的像素是 40 / 48 / 64，只给 16 和 32
# 的话 Chromium 只能拿 32 那张硬放大 —— 这就是任务栏图标发糊的根源。
WEB_ICON_SIZES = [16, 24, 32, 48, 64, 128, 256]

# 只光栅化这一张母版，其余尺寸由它缩小而来（Edge 视口有最小尺寸，小图截不出来）
MASTER = 1024

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_edge() -> str:
    env = os.environ.get("EDGE_PATH")
    if env and Path(env).is_file():
        return env
    for p in EDGE_CANDIDATES:
        if Path(p).is_file():
            return p
    found = shutil.which("msedge")
    if found:
        return found
    raise SystemExit("[x] 找不到 Edge，可用环境变量 EDGE_PATH 指定 msedge.exe 的完整路径")


def render(edge: str, size: int, out: Path) -> None:
    """
    用无头 Edge 把 SVG 渲染成 size×size 的透明底 PNG。

    两个坑：
      1. 用 <img src=svg> 引用外部文件时，截图会抢在图片加载完成前拍下 —— 出来的是
         一张全透明的空图，而且不报错。所以把 SVG 直接内联进页面。
      2. 渲染完必须校验「真的有内容」，空图要重试，不能悄悄写进 app.ico。

    注意：只有大尺寸才渲染得出来。Edge 的视口有最小尺寸，16/24/32 这种窗口
    截出来一律是空图（实测连续三次全透明），所以只渲染 1024 这一张母版，
    其余尺寸走 downscale()。
    """
    svg = SVG.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="ph-icon-") as tmp:
        tmpdir = Path(tmp)
        wrapper = tmpdir / "wrap.html"
        wrapper.write_text(
            "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
            "html,body{margin:0;width:100vw;height:100vh;overflow:hidden;background:transparent}"
            "svg{display:block;width:100vw;height:100vh}"
            f"</style></head><body>{svg}</body></html>",
            encoding="utf-8",
        )
        cmd = [
            edge, "--headless=new", "--disable-gpu", "--no-first-run",
            f"--user-data-dir={tmpdir / 'profile'}",
            "--default-background-color=00000000",
            "--virtual-time-budget=3000",
            f"--window-size={size},{size}",
            f"--screenshot={out}",
            wrapper.as_uri(),
        ]
        for _ in range(3):
            if out.exists():
                out.unlink()
            subprocess.run(cmd, capture_output=True, timeout=180)
            if out.is_file() and has_content(out):
                return
        raise SystemExit(f"[x] 渲染 {size}px 失败（连续三次都是空图）：{out}")


def has_content(png: Path) -> bool:
    """这张图里有没有不透明像素。全透明就是没渲染出来。"""
    from PIL import Image

    lo, hi = Image.open(png).convert("RGBA").getchannel("A").getextrema()
    return hi > 0


def downscale(src: Path, size: int, out: Path) -> None:
    """
    缩到指定尺寸并落盘。

    必须在「预乘 alpha」状态下缩放：直接缩 RGBA，边缘半透明像素的颜色通道会
    和透明像素一起被平均，图标边缘会出现一圈脏边。RGBa 是 Pillow 的预乘模式，
    缩完再转回 RGBA。
    """
    from PIL import Image

    im = Image.open(src).convert("RGBA")
    if im.width < size:
        raise SystemExit(f"[x] 母版只有 {im.width}px，缩不出 {size}px")
    im.convert("RGBa").resize((size, size), Image.LANCZOS).convert("RGBA").save(out)


def read_rgba(path: Path) -> tuple[int, bytes]:
    """读 PNG，返回 (边长, 自上而下的 RGBA 字节)。只用 Pillow 做解码。"""
    from PIL import Image

    im = Image.open(path).convert("RGBA")
    if im.width != im.height:
        raise SystemExit(f"[x] {path.name} 不是正方形：{im.size}")
    return im.width, im.tobytes()


def dib_entry(size: int, rgba: bytes) -> bytes:
    """
    一张 32 位 BMP 形式的图标位图。

    不用「PNG 压缩 ICO」：PyInstaller 往 exe 里塞图标走的是老 win32 API，
    对 PNG 压缩条目支持不稳；BMP 笨重点但一定能用。
    """
    xor = bytearray()
    for y in range(size - 1, -1, -1):            # BMP 自下而上
        row = rgba[y * size * 4:(y + 1) * size * 4]
        for x in range(size):
            r, g, b, a = row[x * 4:x * 4 + 4]
            xor += bytes((b, g, r, a))
    mask_stride = ((size + 31) // 32) * 4
    mask = bytes(mask_stride * size)             # 全 0：透明交给 alpha 通道
    head = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0,
                       len(xor) + len(mask), 0, 0, 0, 0)
    return head + bytes(xor) + mask


def build_ico(entries: list[tuple[int, bytes]]) -> bytes:
    """entries: [(size, rgba)]，按尺寸从小到大。"""
    out = bytearray(struct.pack("<HHH", 0, 1, len(entries)))
    offset = 6 + 16 * len(entries)
    bodies = []
    for size, rgba in entries:
        img = dib_entry(size, rgba)
        w = 0 if size >= 256 else size           # 256 在目录项里写成 0
        out += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(img), offset)
        offset += len(img)
        bodies.append(img)
    for img in bodies:
        out += img
    return bytes(out)


def sync_web_icons() -> None:
    """把各尺寸 PNG 和矢量母版同步到 web/，供 index.html 的 favicon 引用。"""
    WEB.mkdir(parents=True, exist_ok=True)
    for size in WEB_ICON_SIZES:
        src = ASSETS / f"icon-{size}.png"
        if not src.is_file():
            raise SystemExit(f"[x] 缺 {src.name}，先跑一遍完整生成")
        shutil.copyfile(src, WEB / f"icon-{size}.png")
    if SVG.is_file():
        shutil.copyfile(SVG, WEB / "icon.svg")
    print(f"[ok] web/ 图标已同步：{len(WEB_ICON_SIZES)} 个尺寸 + icon.svg")


def main() -> int:
    if "--sync-only" in sys.argv:
        sync_web_icons()
        return 0
    if not SVG.is_file():
        print(f"[x] 找不到矢量母版：{SVG}")
        return 1
    edge = find_edge()
    ASSETS.mkdir(parents=True, exist_ok=True)

    master = ASSETS / f"icon-{MASTER}.png"
    render(edge, MASTER, master)
    print(f"  [ok] {master.name}  母版（矢量光栅化）")

    entries = []
    for size in SIZES:
        png = ASSETS / f"icon-{size}.png"
        downscale(master, size, png)
        w, rgba = read_rgba(png)
        entries.append((w, rgba))
        print(f"  [ok] {png.name}  {w}px")

    ICO.write_bytes(build_ico(entries))
    print(f"[ok] {ICO.relative_to(ROOT)}  {ICO.stat().st_size // 1024} KB"
          f"（{len(entries)} 个尺寸）")

    # 256 那张同时当 app.png，README / 社交预览图用
    shutil.copyfile(ASSETS / "icon-256.png", ASSETS / "app.png")

    sync_web_icons()

    if "--preview" in sys.argv:
        make_preview()
    return 0


def make_preview() -> None:
    """出一张「各尺寸实际大小 + 放大」对比图，方便肉眼判断小尺寸还认不认得出。"""
    from PIL import Image, ImageDraw, ImageFont

    W, H = 1180, 520
    half = W // 2
    sheet = Image.new("RGBA", (W, H), (245, 246, 250, 255))
    d = ImageDraw.Draw(sheet)
    d.rectangle([half, 0, W, H], fill=(28, 30, 38, 255))   # 右半深色，模拟深色任务栏

    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 15)
    except Exception:  # noqa: BLE001
        font = ImageFont.load_default()

    def put(size: int, x: int, y: int, color: tuple) -> int:
        im = Image.open(ASSETS / f"icon-{size}.png").convert("RGBA")
        sheet.alpha_composite(im, (x, y))
        d.text((x, y + size + 6), f"{size}px", fill=color, font=font)
        return x + size + 26

    def put_zoom(size: int, x: int, y: int, color: tuple, k: int = 4) -> int:
        im = Image.open(ASSETS / f"icon-{size}.png").convert("RGBA")
        big = im.resize((size * k, size * k), Image.NEAREST)
        sheet.alpha_composite(big, (x, y))
        d.text((x, y + size * k + 6), f"{size}px 放大 {k} 倍", fill=color, font=font)
        return x + size * k + 26

    ink = (70, 74, 96, 255)
    dim = (120, 124, 146, 255)
    light_ink = (210, 214, 228, 255)

    d.text((28, 18), "浅色背景 · 实际大小", fill=ink, font=font)
    x = 28
    for s in (128, 64, 48, 32, 24, 16):
        x = put(s, x, 56, dim)

    d.text((28, 228), "浅色背景 · 小尺寸放大看细节", fill=ink, font=font)
    x = 28
    for s in (32, 24, 16):
        x = put_zoom(s, x, 258, dim)

    d.text((half + 28, 18), "深色背景（任务栏多半是这样）", fill=light_ink, font=font)
    put(256, half + 28, 56, light_ink)
    x = half + 28 + 256 + 40
    for s in (64, 32, 16):
        x = put(s, x, 56, light_ink)
    x = half + 28
    for s in (32, 24, 16):
        x = put_zoom(s, x, 380, light_ink, k=2)

    out = ROOT / "assets" / "icon-preview.png"
    sheet.convert("RGB").save(out, quality=95)
    print(f"[ok] 预览图：{out.relative_to(ROOT)}")


if __name__ == "__main__":
    sys.exit(main())

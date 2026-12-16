#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把项目管家打包成单文件 exe。

    python build_exe.py              打一个 dist/ProjectHub.exe
    python build_exe.py --icon-only  只重新生成 assets/app.ico

图标从哪来：
    母版是 assets/icon.svg（矢量），生成流水线在 tools/make_icon.py ——
    浏览器光栅化成 1024 母版 → 预乘 alpha 缩出各尺寸 → 打包成多尺寸 app.ico。
    以前这里是「用代码画一个圆角方块 + 文件夹」，因为当时机器上没装图像库；
    现在图标要有渐变、投影和分支标记，手写像素已经不划算了。

打包后的目录关系（这点很关键）：
    web/    → 被塞进 exe 内部的临时解压目录，每次启动路径都变（server.py 里的 RES_DIR）
    data/   → 落在 exe 旁边，跟着程序走（APP_DIR）
    所以换台机器只要拷 exe，第一次运行会在旁边自建 data/。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
ICO = ASSETS / "app.ico"
WEB = ROOT / "web"
EXE_NAME = "ProjectHub"
ICON_TOOL = ROOT / "tools" / "make_icon.py"


# ─────────────────────────── 图标 ───────────────────────────

def make_icon() -> Path:
    """调 tools/make_icon.py 重新生成 assets/app.ico（顺带刷新各尺寸 PNG）。"""
    if not ICON_TOOL.is_file():
        print(f"[x] 找不到图标流水线：{ICON_TOOL}")
        raise SystemExit(1)
    code = subprocess.call([sys.executable, str(ICON_TOOL)], cwd=str(ROOT))
    if code != 0 or not ICO.is_file():
        print("[x] 图标生成失败，看上面的报错")
        raise SystemExit(1)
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

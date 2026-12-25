#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
项目管家 · Project Hub
─────────────────────────────────────────────
用途：管理「本地项目目录」和「对应 GitHub 仓库」的对应关系。

设计要点（都是为了让它在 Windows 上跑得稳）：
1. 纯 Python 标准库，零第三方依赖 —— 拷到任何装了 Python 的机器上都能跑。
2. 只用 http.server 起一个本地服务，绑定 127.0.0.1，外部访问不到。
3. 端口从 18800 起试。**为什么不用 8000/3000？**
   因为这台机器的 Windows 动态端口范围被改成了 1024-15000，
   落在里面的端口随时可能被系统当成"出站临时源端口"占走，
   之后再 bind 就会报 WinError 10013。18800 在这个范围之外，安全。
4. 所有 git 子进程都加了 CREATE_NO_WINDOW，否则每次探测都会闪黑框。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
import zipfile
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# ─────────────────────────── 路径与常量 ───────────────────────────

# 两种运行形态要区分开：
#   源码跑   → 一切都在 server.py 所在目录
#   打包 exe → web/ 被塞进 PyInstaller 的临时解压目录（sys._MEIPASS），
#              **每次启动都会换路径**；而 data/ 必须留在 exe 旁边，
#              否则一关程序，登记的项目清单就跟着临时目录一起没了。
FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    RES_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    APP_DIR = Path(sys.executable).resolve().parent
else:
    RES_DIR = APP_DIR = Path(__file__).resolve().parent

DATA_DIR = APP_DIR / "data"
WEB_DIR = RES_DIR / "web"
STORE_FILE = DATA_DIR / "projects.json"
RUNTIME_FILE = DATA_DIR / "runtime.json"

HOST = "127.0.0.1"
PORT_CANDIDATES = list(range(18800, 18840))
APP_NAME = "项目管家"
AUTO_OPEN = "--no-open" not in sys.argv  # 调试时加 --no-open 就不弹窗口

IS_WIN = os.name == "nt"
# Windows 上隐藏子进程控制台窗口（0x08000000 = CREATE_NO_WINDOW）
NO_WINDOW = {"creationflags": 0x08000000} if IS_WIN else {}

# 用 pythonw.exe 静默启动时 sys.stdout 是 None，print 会直接抛异常 —— 兜一下
if sys.stdout is None or sys.stderr is None:
    class _Sink:
        def write(self, *_a):
            return 0

        def flush(self):
            pass

        def isatty(self):
            return False

    if sys.stdout is None:
        sys.stdout = _Sink()
    if sys.stderr is None:
        sys.stderr = _Sink()

_LOCK = threading.RLock()
_PROBE_CACHE: dict[str, dict] = {}
_STORE: dict = {"version": 1, "projects": [], "scan_roots": [], "settings": {}}


# ─────────────────────────── 通用小工具 ───────────────────────────

def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# ─────────────────────────── 运行日志 ───────────────────────────
#
# 黑窗口一关，出过什么错就彻底没了 —— 而「点了没反应」这种问题，
# 现场信息比什么都值钱。所以落一份轮转日志到 data/app.log：
# 失败原因、启动参数、未捕获的异常，都在这一个文件里。

LOG_FILE = DATA_DIR / "app.log"
_LOG_READY = False


def _setup_log() -> None:
    global _LOG_READY
    if _LOG_READY:
        return
    _LOG_READY = True
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lg = logging.getLogger("hub")
    lg.setLevel(logging.INFO)
    lg.propagate = False            # 别冒泡到 root，免得被别处重复输出
    if not lg.handlers:
        handler = RotatingFileHandler(
            LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-5s %(message)s", "%m-%d %H:%M:%S"))
        lg.addHandler(handler)


def log(msg: str, level: int = logging.INFO) -> None:
    """
    记一行日志。

    整个函数包在 try 里 —— 日志是辅助设施，它自己出问题绝不能连累主流程
    （磁盘满、文件被占用、编码异常，都得当没发生过）。
    """
    try:
        _setup_log()
        logging.getLogger("hub").log(level, msg)
        if level >= logging.WARNING:
            print(f"[{'warn' if level < logging.ERROR else 'err'}] {msg}")
    except Exception:  # noqa: BLE001
        pass


def read_log_tail(lines: int = 300) -> dict:
    """
    读日志尾部。

    从文件末尾往回读 256KB 再切行 —— 日志轮转到 1MB 时，没必要整个读进内存。
    """
    info: dict = {"path": str(LOG_FILE), "lines": [], "size": 0, "exists": LOG_FILE.exists()}
    if not info["exists"]:
        return info
    try:
        info["size"] = LOG_FILE.stat().st_size
        with open(LOG_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            total = f.tell()
            back = min(total, 256 * 1024)
            f.seek(total - back)
            raw = f.read()
        rows = raw.decode("utf-8", "replace").splitlines()
        if back < total and rows:
            rows = rows[1:]            # 首行大概率被截断，丢掉
        info["lines"] = rows[-max(1, min(lines, 2000)):]
    except OSError as exc:
        info["error"] = str(exc)
    return info


def load_store() -> dict:
    """从磁盘读项目清单；文件不存在或损坏时返回空结构，不让程序崩。"""
    global _STORE
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if STORE_FILE.exists():
        try:
            raw = json.loads(STORE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("projects"), list):
                raw.setdefault("scan_roots", [])
                raw.setdefault("settings", {})
                _STORE = raw
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 清单文件读取失败，已从空白开始：{exc}")
    return _STORE


BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP = 30          # 留最近 30 份。再多也没人翻，只是占地方


def _backup_now() -> str:
    """
    把磁盘上那一版清单复制进 backups/，返回文件名（没得备份返回空串）。

    注意失败一律静默：备份是顺手做的事，不能因为它没写成而拦住真正要保存的数据。
    """
    if not STORE_FILE.exists():
        return ""
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        n = 0
        while True:                  # 同一秒里连存两次就有两份，序号补零保证字典序
            dst = BACKUP_DIR / f"projects-{stamp}-{n:02d}.json"
            if not dst.exists():
                break
            n += 1
        shutil.copy2(STORE_FILE, dst)
    except OSError:
        return ""

    # 只留最近 N 份。按文件名排（名字里就有时间），比 mtime 稳：
    # 同一秒内的几份 mtime 可能完全一样，按 mtime 排等于随机删。
    try:
        olds = sorted((f.name for f in BACKUP_DIR.glob("projects-*.json")), reverse=True)
        for name in olds[BACKUP_KEEP:]:
            (BACKUP_DIR / name).unlink(missing_ok=True)
    except OSError:
        pass
    return dst.name


def save_store(backup: bool = True) -> None:
    """
    先写临时文件再替换，避免写一半断电把清单写坏。

    backup=True 时覆盖前会留一份在 backups/。
    但「只更新 last_opened」这种高频写盘要传 backup=False —— 打开一次就一份备份，
    三十份里全是同一份清单，真出事想找也翻不出来。
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if backup:
        _backup_now()
    tmp = STORE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(_STORE, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STORE_FILE)


def _git(repo: str, *args: str, timeout: int = 12) -> str | None:
    """在指定仓库里执行 git 命令，失败一律返回 None（调用方据此降级）。"""
    if not repo or not os.path.isdir(repo):
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, timeout=timeout, **NO_WINDOW,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001  超时 / git 不存在 / 权限
        return None


_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")


def _norm_host(host: str) -> str:
    """ssh.github.com / www.github.com 都是同一个 GitHub，去掉这层前缀再比。"""
    h = host.lower()
    for pre in ("ssh.", "git.", "www."):
        if h.startswith(pre):
            return h[len(pre):]
    return h


def split_remote(url: str | None) -> tuple[str, str, str] | None:
    """
    把各种写法的 Git 远程地址拆成 (host, owner, repo)，认不出来返回 None。

    要兼容的写法比想象中多，少认一种就会误报「远程不一致」：
        https://github.com/owner/repo.git
        git@github.com:owner/repo.git          ← scp 风格
        ssh://git@github.com/owner/repo.git
        ssh://git@ssh.github.com:443/owner/repo.git   ← SSH over 443，端口会挤进 owner
        https://user:token@github.com/owner/repo
        https://gitee.com/owner/repo
    本地路径（D:\\xxx、file:///...）不算远程地址，直接返回 None。
    """
    if not url:
        return None
    u = _SCHEME_RE.sub("", url.strip())
    # [user[:pass]@]host[:port][/:]owner/repo
    m = re.match(r"^(?:[^@/\s]+@)?([^/:\s]+)(?::(\d+))?[/:](.+?)/?$", u)
    if not m:
        return None
    host = m.group(1).lower()
    # 域名一定带点；这样能挡住 D:\xxx 这种被误认成 host 的盘符
    if "." not in host:
        return None
    segs = [s for s in m.group(3).split("/") if s]
    if len(segs) < 2:
        return None
    owner, repo = segs[-2], segs[-1]
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None
    return _norm_host(host), owner, repo


def normalize_github(url: str | None) -> str | None:
    """
    把各种写法的 GitHub 地址统一成 https://github.com/owner/repo。
    不是 GitHub 的（Gitee / 自建 GitLab / 本地路径）原样保留，别乱改。
    """
    if not url or not url.strip():
        return None
    parts = split_remote(url)
    if parts:
        host, owner, repo = parts
        if host == "github.com" or host.endswith(".github.com"):
            return f"https://github.com/{owner}/{repo}"
    return url.strip().rstrip("/") or None


def repo_slug(url: str | None) -> str:
    """归一成 'host/owner/repo'，用于判断两个地址是不是同一个仓库。"""
    parts = split_remote(url)
    return "/".join(parts).lower() if parts else ""


def read_remote_from_config(repo: str) -> str | None:
    """
    直接读 .git/config 解析 origin 地址 —— 比跑 git 命令快 10 倍以上。
    扫描 400 个仓库时，这个差别是「4 秒」和「40 秒」。
    """
    git_dir = os.path.join(repo, ".git")
    if os.path.isfile(git_dir):  # worktree / submodule：.git 是个文本文件
        try:
            text = Path(git_dir).read_text(encoding="utf-8", errors="replace")
            m = re.search(r"gitdir:\s*(.+)", text)
            if m:
                git_dir = m.group(1).strip()
                if not os.path.isabs(git_dir):
                    git_dir = os.path.join(repo, git_dir)
        except Exception:  # noqa: BLE001
            return None
    cfg = os.path.join(git_dir, "config")
    if not os.path.isfile(cfg):
        return None
    try:
        text = Path(cfg).read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None

    current_remote = None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r'\[remote\s+"([^"]+)"\]', line)
        if m:
            current_remote = m.group(1)
            continue
        if line.startswith("[") and not line.startswith('[remote'):
            current_remote = None
            continue
        m = re.match(r"url\s*=\s*(.+)", line)
        if m and current_remote in ("origin", None):
            return m.group(1).strip()
    return None


def infer_language(repo: str) -> str:
    """按标志性文件猜项目主语言，猜不准也没关系，用户可以手改。"""
    try:
        names = {n.lower() for n in os.listdir(repo)}
    except Exception:  # noqa: BLE001
        return ""
    table = [
        ({"package.json"}, "JavaScript"),
        ({"tsconfig.json"}, "TypeScript"),
        ({"pyproject.toml", "requirements.txt", "setup.py", "manage.py"}, "Python"),
        ({"cargo.toml"}, "Rust"),
        ({"go.mod"}, "Go"),
        ({"pom.xml", "build.gradle"}, "Java"),
        ({"composer.json"}, "PHP"),
        ({"gemfile"}, "Ruby"),
        ({"pubspec.yaml"}, "Dart"),
        ({"cmakelists.txt"}, "C++"),
        ({"index.html"}, "HTML"),
    ]
    for keys, lang in table:
        if names & keys:
            return lang
    return ""


# ─────────────────────────── 单仓库状态探测 ───────────────────────────

def probe_project(record: dict) -> dict:
    """
    探测一个项目的真实状态。返回的字典会被前端直接用来渲染徽章。
    任何一步失败都只是让对应字段变成 None，不抛异常。
    """
    path = (record.get("path") or "").strip()
    st: dict = {
        "exists": False,
        "is_git": False,
        "branch": None,
        "dirty": None,          # True=有未提交改动，False=干净，None=未知
        "changed": 0,           # 改动文件数
        "untracked": 0,         # 未跟踪文件数
        "ahead": 0,             # 领先远程多少提交（待推送）
        "behind": 0,            # 落后远程多少提交（待拉取）
        "has_upstream": False,
        "last_commit_at": None,
        "last_commit_msg": None,
        "remote": None,
        "match": None,          # 本地 remote 与登记的 GitHub 是否是同一个仓库
        "checked_at": time.time(),
        "error": None,
    }

    if not path:
        st["error"] = "未填写路径"
        return st
    if not os.path.isdir(path):
        st["error"] = "路径不存在"
        return st
    st["exists"] = True

    if not os.path.exists(os.path.join(path, ".git")):
        st["error"] = "不是 Git 仓库"
        return st
    st["is_git"] = True

    st["branch"] = _git(path, "rev-parse", "--abbrev-ref", "HEAD", timeout=8)

    # 提交信息用 \x1f 分隔，一次拿到时间+标题
    log = _git(path, "log", "-1", "--format=%cI%x1f%s", timeout=8)
    if log and "\x1f" in log:
        st["last_commit_at"], st["last_commit_msg"] = log.split("\x1f", 1)

    # 工作区状态：porcelain 每行一个改动，?? 开头是未跟踪文件
    porcelain = _git(path, "status", "--porcelain", timeout=15)
    if porcelain is not None:
        lines = [ln for ln in porcelain.splitlines() if ln.strip()]
        st["untracked"] = sum(1 for ln in lines if ln.startswith("??"))
        st["changed"] = len(lines)
        st["dirty"] = bool(lines)

    # 与上游的差异：输出 "behind<TAB>ahead"
    counts = _git(path, "rev-list", "--left-right", "--count", "@{u}...HEAD", timeout=10)
    if counts:
        parts = counts.split()
        if len(parts) == 2:
            st["behind"], st["ahead"] = int(parts[0]), int(parts[1])
            st["has_upstream"] = True

    remote = _git(path, "config", "--get", "remote.origin.url", timeout=6) or read_remote_from_config(path)
    st["remote"] = remote
    if remote and record.get("github"):
        st["match"] = repo_slug(remote) == repo_slug(record.get("github"))

    return st


def probe_many(records: list[dict], workers: int = 8) -> dict[str, dict]:
    """
    并发探测。git status 在大仓库上可能要几秒，
    串行探 20 个项目就是一分多钟 —— 所以必须开线程池。
    """
    from concurrent.futures import ThreadPoolExecutor

    out: dict[str, dict] = {}
    if not records:
        return out
    with ThreadPoolExecutor(max_workers=min(workers, max(1, len(records)))) as pool:
        futures = {pool.submit(probe_project, r): r["id"] for r in records}
        for fut, pid in futures.items():
            try:
                out[pid] = fut.result()
            except Exception as exc:  # noqa: BLE001
                out[pid] = {"error": str(exc), "checked_at": time.time()}
    return out


# ─────────────────────── Git 写操作：提交 / 推送 / 拉取 ───────────────────────
#
# 这一段的每处「多此一举」都是有原因的，改之前先看注释：
#
# 1. 所有联网命令都设了 GIT_TERMINAL_PROMPT=0。git 需要账号密码时会去读终端，
#    而我们的进程根本没有终端 —— 它会一直等下去，接口就永远不返回。
#    设成 0 后它立刻失败返回，我们就能把「需要凭据」翻译成人话告诉用户。
# 2. 提交/推送必须拿到 stderr 才能说清失败原因（_git() 只回 stdout，不够用）。
# 3. 文件列表不信任前端传来的内容，一律先用 git status 重新读一遍再求交集，
#    否则一个构造出来的 "../../.ssh" 就能让 git add 到仓库外面去。

# porcelain 状态字符 → 中文说明
_ST_KIND = {
    "M": "修改",
    "A": "新增",
    "D": "删除",
    "R": "重命名",
    "C": "复制",
    "T": "类型变更",
    "U": "冲突",
    "?": "未跟踪",
}


_PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                   "http_proxy", "https_proxy", "all_proxy")


def _git_has_proxy_config() -> bool:
    """~/.gitconfig 里有没有配 http(s).proxy。"""
    for key in ("http.proxy", "https.proxy"):
        try:
            proc = subprocess.run(["git", "config", "--get", key],
                                  capture_output=True, timeout=5, **NO_WINDOW)
        except Exception:  # noqa: BLE001
            return False
        if proc.returncode == 0 and proc.stdout.strip():
            return True
    return False


def _git_env() -> dict:
    """
    给 git 子进程准备环境：禁用一切交互式等待。

    另外：如果 git 自己已经配了代理（正常情况，用户装 Clash 那次就配好了），
    就把从父进程继承来的 HTTP_PROXY/HTTPS_PROXY 等删掉。实测这两个环境变量
    会盖过 gitconfig 里的 http.proxy —— 要是本项目恰好是从带了别的代理
    （比如某个工具自己的临时端口）的终端里启动的，git 就会去走那个不该走的
    代理，报 schannel: failed to receive handshake。让 gitconfig 当唯一口径。
    """
    env = dict(os.environ)
    if _git_has_proxy_config():
        for key in _PROXY_ENV_KEYS:
            env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"   # 不要问凭据，直接失败
    env["GIT_EDITOR"] = "true"         # 万不得已要拉编辑器时直接放行，别卡住
    env["GIT_SEQUENCE_EDITOR"] = "true"
    env["GIT_PAGER"] = "cat"
    env.pop("GIT_ASKPASS", None)
    return env


def _git_run(repo: str, *args: str, timeout: int = 60) -> tuple[int, str, str]:
    """执行 git，返回 (返回码, stdout, stderr)。超时返回 124。"""
    if not repo or not os.path.isdir(repo):
        return 127, "", "路径不存在"
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, timeout=timeout, env=_git_env(), **NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"命令超过 {timeout} 秒没返回"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace"),
        proc.stderr.decode("utf-8", "replace"),
    )


_GH_HELPER: list[str] | None = None
_GH_CHECKED = False


def _gh_helper_args() -> list[str]:
    """
    借用 gh CLI 里已经存好的 token 当凭据，**只对这一次命令生效**。

    为什么不干脆帮用户跑 `gh auth setup-git`：那会写进他的全局 ~/.gitconfig，
    而我们只是他机器上的一个工具，没理由替他改全局配置。
    找不到 gh 或没登录时返回空列表，git 就退回默认行为。
    """
    global _GH_HELPER, _GH_CHECKED
    if _GH_CHECKED:
        return _GH_HELPER or []
    _GH_CHECKED = True

    gh = shutil.which("gh")
    if not gh:
        for cand in (
            r"C:\Program Files\GitHub CLI\gh.exe",
            r"C:\Program Files (x86)\GitHub CLI\gh.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\GitHub CLI\gh.exe"),
        ):
            if os.path.isfile(cand):
                gh = cand
                break
    if not gh:
        return []

    # 路径里有空格，必须用单引号裹住 —— 这段字符串会被 git 交给 sh 执行
    posix = gh.replace("\\", "/")
    _GH_HELPER = [
        "-c", "credential.helper=",
        "-c", f"credential.https://github.com.helper=!'{posix}' auth git-credential",
    ]
    return _GH_HELPER


def _tail(text: str, lines: int = 2) -> str:
    """
    取错误信息最后几行 —— git 的真正原因通常在末尾。

    用空格而不是换行拼：这段话最终会进 toast，而 toast 是单行的，
    换行符在那里会变成一块糊在一起的文字。
    """
    body = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return " ".join(body[-lines:]) if body else ""


def _friendly_git_error(text: str) -> str:
    """把 git 的英文报错翻成能照着做的中文。"""
    raw = _tail(text)
    low = (text or "").lower()
    if any(k in low for k in ("could not read username", "terminal prompts disabled",
                              "authentication failed", "invalid username or password")):
        return "需要 GitHub 凭据。在终端执行一次 gh auth setup-git，或配置 credential.helper 后再试。"
    # TLS 握手失败：走代理时最常见的一种「网络看起来在、但连不上」。
    # 原文是 schannel: failed to receive handshake, SSL/TLS connection failed，
    # 直接甩给用户只会让人以为仓库坏了。放在通用连不上之前匹配。
    if any(k in low for k in ("schannel", "failed to receive handshake", "ssl/tls connection failed",
                              "ssl_connect", "gnutls_handshake", "handshake", "empty reply from server")):
        return "连不上 GitHub：代理握手没成功（多半是节点抖了一下或刚断线）。在代理软件里换个节点或重启一下，再重试。"
    if any(k in low for k in ("could not resolve host", "connection timed out", "failed to connect",
                              "network is unreachable", "connection reset", "operation timed out")):
        return "连不上 GitHub。检查网络，或确认代理可用（git config --global http.proxy）。"
    if "repository not found" in low or "does not appear to be a git repository" in low:
        return "GitHub 上找不到这个仓库。确认登记地址有没有写错、仓库是否已删除，或当前账号有没有访问权限。"
    if "nothing to commit" in low or "no changes added" in low:
        return "选中的文件没有可提交的改动"
    if "please tell me who you are" in low or "unable to auto-detect email" in low:
        return "还没配置 Git 用户名/邮箱：git config --global user.name \"你的名字\""
    if "unmerged" in low or "needs merge" in low:
        return "有文件处于冲突未解决状态，先在编辑器里解决冲突再提交"
    if any(k in low for k in ("rejected", "non-fast-forward", "fetch first", "updates were rejected")):
        return "远程有你本地没有的提交，先点「拉取」再推送"
    if "permission denied" in low or "403" in low:
        return "没有推送权限，确认这个仓库属于当前 GitHub 账号"
    if "not a git repository" in low:
        return "这个目录不是 Git 仓库"
    return (raw[:200] + "…") if len(raw) > 200 else (raw or "未知错误")


def _parse_status_z(raw: str) -> list[tuple[str, str, bool]]:
    """
    解析 `git status --porcelain -z` 的输出，返回 [(状态字符, 路径, 是否已暂存)]。

    为什么用 -z：默认输出会把中文路径转义成 "\\344\\270\\255" 这种八进制，
    既难显示也没法直接拿去 git add。-z 用 \\0 分隔，原样给 UTF-8，一步到位。

    状态码是两列：第一列=暂存区相对上次提交，第二列=工作区相对暂存区。
    ` M` 是"改了没 stage"，`M ` 是"stage 了没 commit" —— 别混。
    """
    out: list[tuple[str, str, bool]] = []
    parts = raw.split("\0")
    i = 0
    while i < len(parts):
        ent = parts[i]
        i += 1
        if not ent or len(ent) < 4:
            continue
        xy, fp = ent[:2], ent[3:]
        # 重命名/复制会多跟一个原始路径，跳过它（我们加了 --no-renames，正常不会出现）
        if xy[0] in "RC" or xy[1] in "RC":
            i += 1
        if xy == "??":
            out.append(("?", fp, False))
        elif "U" in xy or xy in ("AA", "DD"):
            out.append(("U", fp, True))
        else:
            ch = xy[0] if xy[0] != " " else xy[1]
            out.append((ch if ch in _ST_KIND else "M", fp, xy[0] != " "))
    return out


def _numstat(repo: str, *args: str) -> dict[str, tuple[int, int]]:
    """取每个文件的新增/删除行数。--no-renames 让 -z 的格式变简单，重命名按删+增算。"""
    code, out, _ = _git_run(repo, "diff", "--numstat", "-z", "--no-renames", *args, timeout=25)
    res: dict[str, tuple[int, int]] = {}
    if code != 0:
        return res
    for rec in out.split("\0"):
        if not rec:
            continue
        seg = rec.split("\t")
        if len(seg) < 3:
            continue
        add, dele, fp = seg[0], seg[1], seg[2]
        # 二进制文件的增删是 "-"，按 0 算
        res[fp] = (int(add) if add.isdigit() else 0, int(dele) if dele.isdigit() else 0)
    return res


def _count_new_lines(path: str, limit: int = 512 * 1024) -> int:
    """
    数一个未跟踪文件有多少行，用于显示 "+N"。

    git diff 看不到未跟踪文件，所以这部分得自己数。超过 512KB 或看着像二进制
    就返回 0 —— 面板是用来扫一眼的，不值得为一个 20MB 的日志卡住三秒。
    """
    try:
        if os.path.getsize(path) > limit:
            return 0
        with open(path, "rb") as f:
            head = f.read(8192)
            if b"\0" in head:
                return 0
            f.seek(0)
            return sum(1 for _ in f)
    except OSError:
        return 0


def git_detail(record: dict) -> dict:
    """
    打开提交面板时要的全部信息：改动文件、行数、分支、领先/落后、最近提交。
    一次请求凑齐，避免前端连打好几个接口。
    """
    path = (record.get("path") or "").strip()
    info: dict = {
        "is_git": False,
        "branch": None,
        "detached": False,
        "has_upstream": False,
        "upstream": None,
        "ahead": 0,
        "behind": 0,
        "remote": None,
        "files": [],
        "stat": {"files": 0, "add": 0, "del": 0},
        "recent": [],
        "identity": {"name": "", "email": ""},
        # 多账号提示：只用本地信息（谁的仓库 / 我登录的是谁），不打网络。
        # foreign=True 时前端给一句提醒，真正拦不拦是推送那一刻才查的。
        "access": {"login": "", "owner": "", "foreign": False},
        "error": None,
    }

    if not path or not os.path.isdir(path):
        info["error"] = "本地路径不存在"
        return info
    if not os.path.exists(os.path.join(path, ".git")):
        info["error"] = "这个目录还不是 Git 仓库"
        return info
    info["is_git"] = True

    branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD", timeout=8) or ""
    info["branch"] = branch or None
    info["detached"] = branch == "HEAD"

    info["upstream"] = _git(path, "rev-parse", "--abbrev-ref", "@{u}", timeout=8) or None
    info["has_upstream"] = bool(info["upstream"])
    counts = _git(path, "rev-list", "--left-right", "--count", "@{u}...HEAD", timeout=10)
    if counts:
        parts = counts.split()
        if len(parts) == 2:
            info["behind"], info["ahead"] = int(parts[0]), int(parts[1])

    info["remote"] = _git(path, "config", "--get", "remote.origin.url", timeout=6) \
        or read_remote_from_config(path)

    # 仓库归谁、我登录的是谁 —— 全是本地信息，打开弹窗不会为它多等一秒
    _parts = split_remote(info["remote"])
    if _parts and (_parts[0] == "github.com" or _parts[0].endswith(".github.com")):
        _login = _gh_account()
        _owner = _parts[1]
        info["access"] = {
            "login": _login,
            "owner": _owner,
            "foreign": bool(_login) and _login.lower() != _owner.lower(),
        }

    info["identity"] = {
        "name": _git(path, "config", "user.name", timeout=6) or "",
        "email": _git(path, "config", "user.email", timeout=6) or "",
    }

    # ── 改动文件 ──
    code, out, err = _git_run(
        path, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", timeout=25)
    if code != 0:
        info["error"] = _friendly_git_error(err or out)
        return info

    pairs = _parse_status_z(out)
    work = _numstat(path)              # 工作区 vs 暂存区
    staged = _numstat(path, "--cached")  # 暂存区 vs 上次提交

    files = []
    total_add = total_del = 0
    for kind, fp, is_staged in pairs:
        if kind == "?":
            # 未跟踪文件不在 diff 里，行数自己数
            add, dele = _count_new_lines(os.path.join(path, fp)), 0
        else:
            a1, d1 = work.get(fp, (0, 0))
            a2, d2 = staged.get(fp, (0, 0))
            add, dele = a1 + a2, d1 + d2
        total_add += add
        total_del += dele
        files.append({
            "path": fp,
            "kind": kind,
            "label": _ST_KIND.get(kind, "改动"),
            "add": add,
            "del": dele,
            "untracked": kind == "?",
            "staged": is_staged,
        })
    # 有冲突的排最前，其余按路径，扫一眼就知道哪些要先处理
    files.sort(key=lambda f: (0 if f["kind"] == "U" else 1, f["path"].lower()))
    info["files"] = files
    info["stat"] = {"files": len(files), "add": total_add, "del": total_del}

    # ── 最近提交，写提交信息时可以照着风格来 ──
    code, out, _ = _git_run(path, "log", "-6", "--format=%h%x1f%cI%x1f%an%x1f%s", timeout=10)
    if code == 0 and out:
        recent = []
        for line in out.splitlines():
            seg = line.split("\x1f")
            if len(seg) >= 4:
                recent.append({"hash": seg[0], "at": seg[1], "author": seg[2], "msg": seg[3]})
        info["recent"] = recent

    return info


def git_outgoing(record: dict) -> dict:
    """
    推送前先看一眼：把「本地领先远程」的那些提交列出来。

    全部走本地 git，不联网、也不查写权限 —— 所以点开是秒开的，
    真正该拦人的多账号预检留到 git_push() 那一刻再做。
    """
    path = (record.get("path") or "").strip()
    out = {
        "ok": False,
        "error": None,
        "branch": None,
        "upstream": None,
        "remote": record.get("github") or "",
        "slug": record.get("github") or "",
        "count": 0,
        "behind": 0,
        "commits": [],
        "stat": {"files": 0, "add": 0, "del": 0},
        "no_upstream": False,
        "truncated": False,
        "access": {"login": "", "owner": "", "foreign": False},
    }
    if not path or not os.path.isdir(path):
        out["error"] = "本地路径不存在"
        return out
    if not os.path.exists(os.path.join(path, ".git")):
        out["error"] = "这个目录还不是 Git 仓库"
        return out

    branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD", timeout=8) or ""
    out["branch"] = branch or None
    if not branch:
        out["error"] = "读不到当前分支"
        return out
    if branch == "HEAD":
        out["error"] = "当前处于游离 HEAD 状态，没有可推送的分支"
        return out

    up = _git(path, "rev-parse", "--abbrev-ref", "@{u}", timeout=8) or None
    out["upstream"] = up
    out["remote"] = _git(path, "config", "--get", "remote.origin.url", timeout=6) \
        or out["remote"]

    stat_rng = None            # 只有能跟某个远程状态比较时才算行数
    if up:
        rng = f"{up}..HEAD"
        stat_rng = rng
    else:
        # 还没有上游：推送会 -u origin <branch>，等于把这条分支整个传上去。
        # 如果远程已经存在同名分支，就还是按「落后多少」来算，别吓人。
        out["no_upstream"] = True
        if _git(path, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}",
                timeout=8):
            rng = f"origin/{branch}..HEAD"
            stat_rng = rng
        else:
            rng = "HEAD"       # 首次推送：列整条分支

    try:
        out["count"] = int((_git(path, "rev-list", "--count", rng, timeout=10) or "0").strip() or 0)
    except ValueError:
        out["count"] = 0

    # 远程有没有本地还没拉的提交。有的话 git push 必然被拒（fetch first）——
    # 提前算出来，预览里就能直接提醒「先拉取」，别让人点了推送才吃一个红字。
    # 用的只是本地上游引用，可能略旧，真判断仍以 git push 为准。
    behind_ref = up or (f"origin/{branch}" if out["no_upstream"] else None)
    if behind_ref:
        try:
            out["behind"] = int((_git(path, "rev-list", "--count", f"HEAD..{behind_ref}",
                                     timeout=10) or "0").strip() or 0)
        except ValueError:
            out["behind"] = 0

    # 列表给够但别无限给：一千个提交铺出来，前端渲染和眼睛都受不了
    LIMIT = 80
    # 时间给 ISO 原文，让前端用自己的 relTime 统一成中文（「3 分钟前」），
    # 直接取 %ar 会拿到 git 的英文 "3 minutes ago"，两种说法并排很出戏
    code, log_out, _ = _git_run(
        path, "log", f"-{LIMIT}", "--format=%h%x1f%s%x1f%an%x1f%cI", rng, timeout=15)
    if code == 0 and log_out:
        for line in log_out.splitlines():
            seg = line.split("\x1f")
            if len(seg) >= 4:
                out["commits"].append({
                    "hash": seg[0],
                    "subject": seg[1],
                    "author": seg[2],
                    "when": seg[3],
                })
    out["truncated"] = out["count"] > len(out["commits"])

    if stat_rng:
        num = _git(path, "diff", "--numstat", stat_rng, timeout=20)
        if num:
            files = add = dele = 0
            for line in num.splitlines():
                seg = line.split("\t")
                if len(seg) < 3:
                    continue
                files += 1
                # 二进制文件是 "-"，减不了也不该当 0 加进去
                if seg[0].isdigit():
                    add += int(seg[0])
                if seg[1].isdigit():
                    dele += int(seg[1])
            out["stat"] = {"files": files, "add": add, "del": dele}

    # 仓库归谁、我登录的是谁 —— 只用本地信息，打开预览不会为它等网络
    parts = split_remote(out["remote"])
    if parts and (parts[0] == "github.com" or parts[0].endswith(".github.com")):
        login = _gh_account()
        owner = parts[1]
        out["slug"] = f"{owner}/{parts[2]}" if parts[2] else owner
        out["access"] = {
            "login": login,
            "owner": owner,
            "foreign": bool(login) and login.lower() != owner.lower(),
        }

    out["ok"] = True
    return out


DIFF_MAX_LINES = 1200      # 再多前端也看不过来，而且大 diff 会把页面拖卡
DIFF_MAX_CHARS = 260_000


def _safe_rel(rel: str) -> str | None:
    """
    把前端传来的「仓库内相对路径」收进笼子里。

    这个路径最终会拼成磁盘路径去读文件，所以必须挡掉 `..` 和绝对路径，
    否则 `?file=../../../Windows/win.ini` 之类就能读到仓库外的东西。
    """
    rel = (rel or "").replace("\\", "/").strip()
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def git_file_diff(record: dict, rel: str) -> dict:
    """
    单个文件的 diff，给提交面板里「点文件名展开」用。

    工作区和暂存区可能同时有改动（改一版 stage 了，又接着改一版），
    两段都取出来分开标 —— 只给一段的话，用户会以为漏了内容。
    """
    out: dict = {"path": rel, "chunks": [], "is_new": False,
                 "truncated": False, "error": ""}
    path = (record.get("path") or "").strip()
    if not path or not os.path.isdir(path):
        out["error"] = "本地路径不存在"
        return out
    safe = _safe_rel(rel)
    if not safe:
        out["error"] = "文件路径不合法"
        return out
    out["path"] = safe

    # 未跟踪文件没有 diff 可言，直接把内容开头给它看
    tracked = _git(path, "ls-files", "--error-unmatch", "--", safe, timeout=8) is not None
    if not tracked:
        out["is_new"] = True
        try:
            size = os.path.getsize(os.path.join(path, safe))
            with open(os.path.join(path, safe), "r", encoding="utf-8", errors="replace") as f:
                body = f.read(DIFF_MAX_CHARS)
        except OSError as exc:
            out["error"] = f"读不到这个文件：{exc}"
            return out
        lines = body.splitlines()
        if len(lines) > DIFF_MAX_LINES:
            lines = lines[:DIFF_MAX_LINES]
            out["truncated"] = True
        out["chunks"].append({"stage": "new", "lines": lines, "size": size})
        return out

    for stage, extra in (("work", []), ("index", ["--cached"])):
        code, text, err = _git_run(
            path, "diff", "--no-color", "--no-ext-diff", "-U3", *extra, "--", safe, timeout=25)
        if code != 0:
            out["error"] = _friendly_git_error(err or text)
            continue
        if not text.strip():
            continue
        lines = text[:DIFF_MAX_CHARS].splitlines()
        if len(lines) > DIFF_MAX_LINES:
            lines = lines[:DIFF_MAX_LINES]
            out["truncated"] = True
        out["chunks"].append({"stage": stage, "lines": lines})
    return out


def git_commit(record: dict, message: str, files=None, push: bool = False) -> dict:
    """
    提交（可选顺带推送）。

    勾选语义：勾了哪些文件，这次就只提交哪些。
    为此在「只勾了一部分」时会先 `git reset` 清空暂存区 —— 否则你手动 stage 过的
    其他文件会被一起带进这次提交。reset 只动暂存区不动工作区，文件内容不会丢。
    """
    path = (record.get("path") or "").strip()
    msg = (message or "").strip()
    if not msg:
        return {"ok": False, "error": "先写一句提交信息"}
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "本地路径不存在"}

    detail = git_detail(record)
    if not detail["is_git"]:
        return {"ok": False, "error": detail["error"] or "不是 Git 仓库"}

    existing = {f["path"] for f in detail["files"]}
    if isinstance(files, list) and files:
        picked = {str(f) for f in files} & existing   # 只认仓库里真实存在的改动
    else:
        picked = set(existing)
    if not picked:
        return {"ok": False, "error": "没有可提交的改动"}

    if len(picked) < len(existing):
        # 部分提交：清空暂存区，保证「勾了什么就提交什么」。首次提交时没有 HEAD，
        # reset 会报错，忽略即可（那时暂存区本来就是空的）。
        _git_run(path, "reset", "-q", "--mixed", timeout=25)

    if len(picked) == len(existing):
        code, out, err = _git_run(path, "add", "-A", timeout=90)
    else:
        # `--` 明确告诉 git 后面都是路径，防止文件名被当成选项
        code, out, err = _git_run(path, "add", "--", *sorted(picked), timeout=90)
    if code != 0:
        return {"ok": False, "error": "暂存失败：" + _friendly_git_error(err or out)}

    code, out, err = _git_run(path, "commit", "-m", msg, timeout=180)
    if code != 0:
        return {"ok": False, "error": _friendly_git_error(err or out)}

    # 提交成功。如果还要推送，就接着推 —— 推失败时提交是留着的，要如实告诉用户
    result = {"ok": True, "msg": f"已提交 {len(picked)} 个文件", "error": "", "pushed": False}
    log(f"提交成功 {os.path.basename(path)}：{msg}（{len(picked)} 个文件）")
    if push:
        pr = git_push(record)
        result["pushed"] = pr["ok"]
        if pr["ok"]:
            result["msg"] = f"已提交并推送 {len(picked)} 个文件"
        else:
            result["error"] = "提交成功，但推送失败：" + pr["error"]
    result["detail"] = git_detail(record)
    return result


def git_push(record: dict) -> dict:
    """推送到远程。没有 upstream 时自动 -u origin <当前分支>。"""
    path = (record.get("path") or "").strip()
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "本地路径不存在"}

    # 多账号预检：仓库属于别人、而当前 gh 账号没有写权限时，提前说清楚，
    # 好过推到一半蹦出一个 403 让人猜。查不到权限时这里会放行。
    access = check_write_access(_slug_of_repo(path))
    if access["block"]:
        log(f"推送被拦下 {os.path.basename(path)}：{access['error']}", logging.WARNING)
        return {"ok": False, "error": access["error"]}

    branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD", timeout=8) or ""
    if not branch:
        return {"ok": False, "error": "读不到当前分支"}
    if branch == "HEAD":
        return {"ok": False, "error": "当前处于游离 HEAD 状态，没有可推送的分支"}

    has_up = bool(_git(path, "rev-parse", "--abbrev-ref", "@{u}", timeout=8))
    args = ["push"] if has_up else ["push", "-u", "origin", branch]

    # 180 秒：走代理的大仓库首次推送可能要一会儿，但也不能无限等
    code, out, err = _git_run(path, *_gh_helper_args(), *args, timeout=180)
    if code == 0:
        up_to_date = any(
            k in (out + err) for k in ("Everything up-to-date", "Everything up to date"))
        if up_to_date:
            result = {"ok": True, "msg": "没有需要推送的提交", "error": ""}
        else:
            result = {
                "ok": True,
                "msg": f"已推送到 {branch}" + ("" if has_up else "（已设为上游）"),
                "error": "",
            }
    else:
        result = {"ok": False, "error": _friendly_git_error(err or out)}
    if result.get("ok"):
        log(f"推送 {os.path.basename(path)}：{result['msg']}")
    result["detail"] = git_detail(record)
    return result


def git_pull(record: dict) -> dict:
    """
    拉取远程更新。只做快进（--ff-only）：
    真需要合并时交给用户在编辑器里处理，这里要是自动 merge，出了冲突
    就会留下一堆 <<<<<<< 在文件里，界面又帮不上忙，反而更糟。
    """
    path = (record.get("path") or "").strip()
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "本地路径不存在"}
    if not _git(path, "rev-parse", "--abbrev-ref", "@{u}", timeout=8):
        return {"ok": False, "error": "这个分支还没有上游，先推送一次建立跟踪关系"}

    code, out, err = _git_run(path, *_gh_helper_args(), "pull", "--ff-only", timeout=180)
    if code != 0:
        raw = err or out
        if "not possible to fast-forward" in raw.lower() or "diverging" in raw.lower():
            why = "本地和远程各有新提交，不能自动快进，需要在终端手动合并"
        else:
            why = _friendly_git_error(raw)
        result = {"ok": False, "error": why}
    else:
        changed = "已经是最新的" if "Already up to date" in (out + err) or "Already up-to-date" in (out + err) \
            else "已拉取更新"
        result = {"ok": True, "msg": changed, "error": ""}
    if result.get("ok"):
        log(f"拉取 {os.path.basename(path)}：{result['msg']}")
    result["detail"] = git_detail(record)
    return result


# ─────────────────────────── Release 资产发布 ───────────────────────────
#
# 这一块和上面所有功能有个本质区别：它是**第一个要联网的写操作**。
# 走的是 gh CLI（用户机器上基本都有，且已登录的话凭据现成），
# 而不是自己拼 GitHub REST —— 上传、分片、断点这些细节 gh 都处理好了。

def _gh_bin() -> str:
    """定位 gh.exe。找不到返回空串。"""
    gh = shutil.which("gh")
    if gh:
        return gh
    for cand in (
        r"C:\Program Files\GitHub CLI\gh.exe",
        r"C:\Program Files (x86)\GitHub CLI\gh.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\GitHub CLI\gh.exe"),
    ):
        if os.path.isfile(cand):
            return cand
    return ""


def _gh_env() -> dict:
    """gh 子进程环境：禁掉一切会卡住或污染输出的行为。"""
    env = _git_env()
    env["GH_PROMPT_DISABLED"] = "1"     # 需要交互时直接失败，别挂住
    env["GH_NO_UPDATE_NOTIFIER"] = "1"  # 别顺便去查新版本
    env["GH_PAGER"] = "cat"
    env["NO_COLOR"] = "1"               # 去掉颜色控制符，免得混进报错文本
    return env


def _gh_run(repo: str, *args: str, timeout: int = 90) -> tuple[int, str, str]:
    """
    执行 gh，返回 (返回码, stdout, stderr)。

    注意 decode("utf-8")：Windows 上如果把 text=True 交给 subprocess，
    它会按系统代码页（cp936）解码，gh 输出里的中文会直接变乱码。
    """
    gh = _gh_bin()
    if not gh:
        return 127, "", "没找到 gh 命令行工具"
    try:
        proc = subprocess.run(
            [gh, *args], cwd=repo if repo and os.path.isdir(repo) else None,
            capture_output=True, timeout=timeout, env=_gh_env(), **NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"命令超过 {timeout} 秒没返回"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace"),
        proc.stderr.decode("utf-8", "replace"),
    )


def _gh_error(text: str) -> str:
    """把 gh 的报错翻成能照着做的中文。"""
    low = (text or "").lower()
    if "not logged in" in low or "authentication" in low or "gh auth login" in low \
            or "http 401" in low or "bad credentials" in low:
        return "gh 还没登录 GitHub。在终端执行一次 gh auth login 再回来。"
    if "could not resolve host" in low or "dial tcp" in low or "timeout" in low \
            or "connection refused" in low or "proxyconnect" in low:
        return "连不上 GitHub。检查网络；如果你平时靠代理上网，需要先让 gh 走代理" \
               "（设置环境变量 HTTPS_PROXY=http://127.0.0.1:7890）。"
    # 必须排在 404 前面：gh 对找不着的 release 只回一句 "release not found"，
    # 那句里也含 not found，排在后面就会被误翻译成「仓库不存在」，驴唇不对马嘴
    if "release not found" in low or "no release" in low:
        return "GitHub 上找不到这个版本号的 release，可能它已经被删了，刷新面板再看"
    if "http 404" in low or "not found" in low:
        return "GitHub 上找不到这个仓库，或者当前账号没有权限访问"
    if "http 403" in low:
        return "没有权限操作这个仓库的 release，确认它属于当前登录的账号"
    if "already exists" in low:
        return "这个版本号已经有 release 了，换一个，或去 GitHub 上删掉旧的"
    if "tag" in low and ("exist" in low or "invalid" in low):
        return "版本号（tag）不合法或已存在"
    if "too large" in low or "payload too large" in low:
        return "资产文件超过 GitHub 单文件 2GB 上限"
    body = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return (body[-1] if body else "")[:220] or "发布失败，原因未知"


# ───────────────────── 多账号：推送 / 发布前的权限预检 ─────────────────────
#
# 凭据助手是按**主机**配的（credential.https://github.com.helper），所以不管你推
# 哪个仓库，用的都是 gh 当前登录那个账号的 token。仓库属于别的账号时，结果只有两种：
# 推到一半报 403，或者「推上去了但作者身份是错的」——后者连报错都没有，最坑。
# 与其让人对着 403 猜，不如动手之前先问一句 GitHub：这个仓我到底能不能写。

_PERM_CACHE: dict[str, tuple[float, dict]] = {}
_PERM_TTL = 300          # 权限不会在五分钟内变来变去，缓存省掉重复的 API 往返


def _slug_of_repo(path: str) -> str:
    """从仓库自己的 origin 推出 `owner/repo`；不是 GitHub 的返回空串。"""
    url = (_git(path, "config", "--get", "remote.origin.url", timeout=6)
           or read_remote_from_config(path))
    parts = split_remote(url)
    if not parts:
        return ""
    host, owner, repo = parts
    if host != "github.com" and not host.endswith(".github.com"):
        return ""                     # Gitee / 自建 GitLab，gh 管不着，别拦
    return f"{owner}/{repo}"


def check_write_access(slug: str) -> dict:
    """
    问 GitHub：当前登录的账号对 slug 有没有写权限。

    返回 {"block": bool, "known": bool, "error": str, "login": str, "owner": str}

    三条原则：
      · 查不出来（没网 / 没 gh / API 抽风）绝不拦 —— 预检是为了「提前说清楚」，
        不是给正常操作多砌一道墙。真有问题让 git push 自己报错，别误伤。
      · 自己名下的仓库直接放行，连 API 都不打（19 个里 18 个都是这种，零开销）。
      · 只有明确读到「没有写权限」才拦。
    """
    blank = {"block": False, "known": False, "error": "", "login": "", "owner": ""}
    if not slug or "/" not in slug:
        return blank

    owner = slug.split("/")[0]
    login = _gh_account()

    # 自己名下的仓库，闭着眼睛也能写，别浪费一次 API 往返
    if login and owner.lower() == login.lower():
        return {"block": False, "known": True, "error": "", "login": login, "owner": owner}

    now = time.time()
    hit = _PERM_CACHE.get(slug)
    if hit and now - hit[0] < _PERM_TTL:
        return hit[1]

    if not _gh_bin():
        return blank

    # 一次请求同时拿「能不能写」和「仓库真正归谁」。
    # 超时给 8 秒而不是 15：这一步挡在推送动作前面，等太久比失败还难受。
    code, out, err = _gh_run(
        "", "api", f"repos/{slug}",
        "--jq", "[.permissions.push, .owner.login] | @tsv", timeout=8)
    if code != 0:
        low = (err or "").lower()
        # 404 = 私有仓库没被授权，或者地址压根不对。这种要说清楚；
        # 网络类错误一律放行，别因为连不上网就把人拦在门外。
        if "http 404" in low or "not found" in low:
            return {
                "block": True, "known": True, "login": login, "owner": owner,
                "error": f"GitHub 上找不到 {slug}，或者当前账号 {login} 没有访问权限。"
                         f"如果是私有仓库，需要仓库主人先把你加进协作者。",
            }
        return blank

    cols = (out or "").strip().split("\t")
    can_push = bool(cols) and cols[0].strip().lower() == "true"
    real_owner = cols[1].strip() if len(cols) > 1 and cols[1].strip() else owner

    if can_push:
        res = {"block": False, "known": True, "error": "", "login": login, "owner": real_owner}
    else:
        res = {
            "block": True, "known": True, "login": login, "owner": real_owner,
            "error": f"{slug} 属于 {real_owner}，当前登录的 {login} 只有只读权限，推不上去。"
                     f"用 gh auth switch 换成有权限的账号，或确认仓库地址填对了。",
        }
    _PERM_CACHE[slug] = (now, res)
    return res


# ──────────────────── 仓库可见性（公开 / 私有） ────────────────────
#
# 私有不体现在 remote 地址里：git@github.com:a/b.git 和公开库长得一模一样，
# 本地无论怎么读配置都分不出来，只能问 GitHub。
# 所以单独走一条批量查询，不塞进 probe —— 那个是纯本地扫描，一次几十个仓库
# 也只需要几十毫秒，掺进网络请求会把首屏拖垮。

_VIS_CACHE: dict[str, tuple[float, dict]] = {}
_VIS_TTL = 600            # 公开/私有极少变，十分钟缓存足够，也免得每次刷新都打 API


def _github_parts(url: str) -> tuple[str, str, str] | None:
    """从各种写法的地址里拆 (host, owner, repo)；只认 github.com，其余返回 None。"""
    parts = split_remote(url)
    if not parts:
        return None
    host, owner, repo = parts
    if host != "github.com" and not host.endswith(".github.com"):
        return None               # Gitee / 自建 GitLab 不归 gh 管
    for seg in (owner, repo):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", seg or ""):
            return None           # 挡住奇怪字符，别让它们直接拼进 GraphQL 语句
    return host, owner, repo


def repo_visibility(urls: list[str], force: bool = False) -> dict:
    """
    批量问 GitHub：这些仓库是公开还是私有。

    返回 {"github.com/owner/repo": {"private": bool}}（key 全小写）。
    查不出来的一律不出现在结果里 —— 界面上就是不显示标记。
    宁可少标一个，也不能把私有库标成公开（反过来更吓人）。
    """
    want: dict[str, str] = {}         # 归一化 slug -> "owner/repo"
    for url in urls:
        parts = _github_parts(url)
        if not parts:
            continue
        host, owner, repo = parts
        want[f"{host}/{owner}/{repo}".lower()] = f"{owner}/{repo}"

    out: dict[str, dict] = {}
    now = time.time()
    pending: list[str] = []
    for key in want:
        hit = _VIS_CACHE.get(key)
        if hit and not force and now - hit[0] < _VIS_TTL:
            if hit[1]:
                out[key] = hit[1]
        else:
            pending.append(key)

    if not pending or not _gh_bin():
        return out

    # 一条 GraphQL 把所有仓库一次问完：19 个库一个网络往返，
    # 比每个库发一次 REST 快一个数量级，也不会把 API 配额吃得难看。
    for i in range(0, len(pending), 40):
        batch = pending[i:i + 40]
        fields = []
        for idx, key in enumerate(batch):
            owner, repo = want[key].split("/", 1)
            fields.append(
                f'r{idx}: repository(owner: "{owner}", name: "{repo}") {{ isPrivate }}')
        code, stdout, _err = _gh_run(
            "", "api", "graphql", "-f", f"query={{ {' '.join(fields)} }}", timeout=15)
        if code != 0:
            continue
        try:
            data = (json.loads(stdout or "{}") or {}).get("data") or {}
        except ValueError:
            continue
        for idx, key in enumerate(batch):
            node = data.get(f"r{idx}")
            # null = 仓库不存在，或者当前账号看不到（私有库没被授权）
            val = ({"private": bool(node.get("isPrivate"))}
                   if isinstance(node, dict) and node.get("isPrivate") is not None else {})
            _VIS_CACHE[key] = (now, val)
            if val:
                out[key] = val
    return out


# ─────────────────────────── 环境自检 ───────────────────────────
#
# 换一台新机器，这三件事没一样是「装好软件就自动有」的：
# git 决定能不能读状态、提交、推送；gh 决定发布 Release 和推送时的凭据。
# 缺了不是报错，而是各种功能静默降级（卡片上没分支、按钮点了没反应），
# 所以要在界面上直说缺什么，而不是让人对着一堆空字段猜。

_ENV_CACHE: dict = {"at": 0.0, "data": None}


def _simple_run(argv: list[str], timeout: int = 10) -> tuple[int, str]:
    """跑个不联网的小命令，只要返回码和合并后的输出。"""
    try:
        proc = subprocess.run(
            argv, capture_output=True, timeout=timeout, env=_gh_env(), **NO_WINDOW,
        )
        out = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()
        return proc.returncode, out
    except Exception:  # noqa: BLE001  命令不存在 / 超时 / 权限
        return 1, ""


def _gh_account() -> str:
    """
    从 gh 的本地配置里读当前账号。

    为什么不跑 `gh auth status`：那个会去 GitHub 校验一次 token，网络稍慢就是
    一两秒，而这里只是想显示个用户名，不值当。hosts.yml 是 gh 登录时写下的，
    里面就有 user 字段，读文件几十毫秒。
    """
    cands = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        cands.append(os.path.join(appdata, "GitHub CLI", "hosts.yml"))
    cands.append(os.path.expanduser("~/.config/gh/hosts.yml"))
    for p in cands:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        m = re.search(r"^\s*user:\s*(\S+)\s*$", text, re.M)
        if m:
            return m.group(1)
    return ""


def env_check(force: bool = False) -> dict:
    """
    检查 git / gh / gh 登录状态。

    缓存 60 秒：这些不会在两次点击之间变化，而 git --version 在冷启动的
    机器上能占几百毫秒，没必要每次刷页面都跑一遍。
    """
    now = time.time()
    if not force and _ENV_CACHE["data"] and now - _ENV_CACHE["at"] < 60:
        return _ENV_CACHE["data"]

    info = {
        "platform": "windows" if os.name == "nt" else "other",
        "git": {"ok": False, "version": ""},
        "gh": {"ok": False, "version": "", "authed": False, "account": ""},
    }

    code, out = _simple_run(["git", "--version"])
    if code == 0 and out:
        m = re.search(r"(\d+\.\d+(?:\.\d+)*)", out)
        info["git"] = {"ok": True, "version": m.group(1) if m else out[:40]}

    gh = _gh_bin()
    if gh:
        code, out = _simple_run([gh, "--version"])
        m = re.search(r"(\d+\.\d+(?:\.\d+)*)", out)
        info["gh"]["ok"] = code == 0
        info["gh"]["version"] = (m.group(1) if m else "") if code == 0 else ""

        # 用 `gh auth token` 判断有没有凭据：它只读本地配置，不联网。
        # （`gh auth status` 会去打 API 校验 token，网络不通时会被误判成「没登录」）
        code, out = _simple_run([gh, "auth", "token"], timeout=8)
        if code == 0 and out:
            info["gh"]["authed"] = True
            info["gh"]["account"] = _gh_account()

    _ENV_CACHE["at"] = now
    _ENV_CACHE["data"] = info
    return info


# 打包时永远跳过的目录 —— 这些是缓存/构建产物，进源码包纯属添乱
PACK_SKIP = {
    ".git", "__pycache__", "node_modules", ".venv", "venv", ".idea", ".vscode",
    ".pytest_cache", ".mypy_cache", "dist", "build", ".next", ".nuxt", ".cache",
}

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def safe_asset_name(name: str, index: int = 1, fallback: str = "") -> str:
    """
    把文件名压成 GitHub 认的 ASCII 名字。

    ── 为什么必须做这一步？
       GitHub 的 release 上传接口会把非 ASCII 字符**直接删掉**：
         "预览.png"           → "default.png"（整个名字没了）
         "release-中文.zip"   → "release-.zip"
         "中文 space 混合.png" → "space.png"
       我用 Python 直接打 REST 接口验证过，不是 gh 的问题，是服务端行为。
       所以上传前把名字转好 —— 复制到临时目录用新名字传，资产名才是对的。

    转完主体为空（纯中文名）时：优先用调用方给的 fallback（发布时传的是
    「仓库名-tag」，比如 chouzhen-v1.1.4），这样资产名一眼知道是什么；
    没给 fallback 才退到 asset-N 兜底。用户在前端也能自己改最终名字。
    """
    base, ext = os.path.splitext(name or "")
    ext = _UNSAFE_NAME.sub("", ext)
    stem = _UNSAFE_NAME.sub("-", base).strip("-._")
    stem = re.sub(r"-{2,}", "-", stem)
    if not stem:
        hint = _UNSAFE_NAME.sub("-", fallback or "").strip("-._")
        hint = re.sub(r"-{2,}", "-", hint)
        stem = hint or f"asset-{index}"
    return f"{stem}{ext}"


def _pack_files(path: str) -> list[str]:
    """
    取出「该进源码包的文件」清单（相对路径）。

    优先问 git：`ls-files --cached --others --exclude-standard` 给的正好是
    已跟踪 + 未被忽略的未跟踪文件 —— 也就是 .gitignore 认可的那批。
    这样打包内容天然和 GitHub 上的源码包一致，也会自动排除 data/ 这类私人目录。
    不是仓库（或 git 出错）时才退回遍历目录。
    """
    code, out, err = _git_run(
        path, "ls-files", "-z", "--cached", "--others", "--exclude-standard", timeout=60,
    )
    if code == 0 and out:
        files = [f for f in out.split("\0") if f]
        if files:
            return files

    found: list[str] = []
    for root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if d.lower() not in PACK_SKIP]
        for n in names:
            full = os.path.join(root, n)
            found.append(os.path.relpath(full, path).replace("\\", "/"))
            if len(found) >= 20000:
                return found
    return found


def pack_project(path: str, tag: str, name_hint: str = "") -> tuple[str, str, int]:
    """
    把项目打成 zip。返回 (zip 路径, 错误信息, 文件数)。

    目录结构是 `项目名/文件...`，和 GitHub 页面上下载的源码包一致，
    解压出来不会散成一地。
    """
    if not os.path.isdir(path):
        return "", "本地路径不存在", 0

    files = _pack_files(path)
    if not files:
        return "", "没有找到可打包的文件", 0

    # zip 内的目录名保留原文（解压出来还是看得懂的中文）
    # 但 zip 文件名必须是 ASCII，否则传上去会被 GitHub 剥成 ".zip"
    dir_name = os.path.basename(path.rstrip("\\/")) or "project"
    file_base = safe_asset_name(dir_name, 1, name_hint)
    safe_tag = _UNSAFE_NAME.sub("-", tag).strip("-") or "release"
    out_dir = DATA_DIR / "_release"
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{file_base}-{safe_tag}.zip"
    if zip_path.exists():
        try:
            zip_path.unlink()
        except OSError:
            pass

    count = 0
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for rel in files:
                full = os.path.join(path, rel.replace("/", os.sep))
                if not os.path.isfile(full):
                    continue          # 已跟踪但本地被删了，跳过
                try:
                    zf.write(full, f"{dir_name}/{rel}")
                    count += 1
                except OSError:
                    continue          # 单个文件被占用/无权限，不该让整包失败
    except Exception as exc:  # noqa: BLE001
        return "", f"打包失败：{exc}", 0

    if not count:
        return "", "没有打包进任何文件", 0
    return str(zip_path), "", count


def suggest_tag(tags: list[str]) -> str:
    """按现有 tag 猜下一个版本号：v1.2.3 → v1.2.4；一个都没有就给 v1.0.0。"""
    best = None
    for t in tags:
        m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", t)
        if m:
            cur = tuple(int(x) for x in m.groups())
            if best is None or cur > best:
                best = cur
    if best is None:
        return "v1.0.0"
    return f"v{best[0]}.{best[1]}.{best[2] + 1}"


def _gh_slug(record: dict) -> str:
    """
    取出 gh --repo 要的 `owner/repo`。

    repo_slug() 给的是带域名的 `host/owner/repo`（比对远程是否同一个仓库时
    需要域名），但 gh 的 --repo 只认最后两段。少剥一层就会把
    "github.com/zy2755" 当成 owner，最后报个看不懂的错。
    """
    parts = repo_slug(record.get("github") or "").split("/")
    if len(parts) < 2:
        return ""
    return f"{parts[-2]}/{parts[-1]}"


def release_state(record: dict) -> dict:
    """发布面板要显示的一切：仓库标识、已有 release、tag、当前提交状态。"""
    path = (record.get("path") or "").strip()
    github = record.get("github") or ""
    slug = _gh_slug(record)

    info = {
        "is_git": False,
        "has_github": bool(slug),
        "slug": slug,
        "gh_ready": bool(_gh_bin()),
        "gh_error": "",
        "branch": "",
        "head": {},
        "dirty": False,
        "ahead": 0,
        "behind": 0,
        "tags": [],
        "releases": [],
        "suggest_tag": "v1.0.0",
    }
    if not path or not os.path.isdir(path) or not os.path.isdir(os.path.join(path, ".git")):
        return info
    info["is_git"] = True

    info["branch"] = _git(path, "rev-parse", "--abbrev-ref", "HEAD", timeout=8) or ""
    hh = _git(path, "log", "-1", "--format=%h%x00%an%x00%ct%x00%s", timeout=8)
    if hh:
        parts = hh.split("\0")
        info["head"] = {
            "hash": parts[0],
            "author": parts[1] if len(parts) > 1 else "",
            "at": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0,
            "msg": parts[3] if len(parts) > 3 else "",
        }

    porcelain = _git(path, "status", "--porcelain", timeout=10) or ""
    info["dirty"] = bool(porcelain.strip())

    ab = _git(path, "rev-list", "--left-right", "--count", "@{u}...HEAD", timeout=10)
    if ab and "\t" in ab:
        left, right = ab.split("\t")[:2]
        info["behind"] = int(left) if left.strip().isdigit() else 0
        info["ahead"] = int(right) if right.strip().isdigit() else 0

    # 本地 tag：倒序，最近的排前面
    raw = _git(path, "tag", "--sort=-creatordate", timeout=10) or ""
    info["tags"] = [t for t in raw.splitlines() if t.strip()][:30]
    info["suggest_tag"] = suggest_tag(info["tags"])

    if not slug:
        return info
    if not info["gh_ready"]:
        info["gh_error"] = "没检测到 gh 命令行工具，装一个才能发布：https://cli.github.com"
        return info

    code, out, err = _gh_run(
        path, "release", "list", "--repo", slug, "--limit", "15",
        # 注意：url 不在 gh release list 支持的字段里，传了会报 Unknown JSON field
        "--json", "tagName,name,isDraft,isPrerelease,publishedAt", timeout=45,
    )
    if code == 0:
        try:
            rels = json.loads(out or "[]")
        except ValueError:
            rels = []
        info["releases"] = [
            {
                "tag": r.get("tagName") or "",
                "name": r.get("name") or "",
                "draft": bool(r.get("isDraft")),
                "pre": bool(r.get("isPrerelease")),
                "at": r.get("publishedAt") or "",
                # 草稿的 tag 还没真正创建，tag 页面会 404，所以指到 release 列表
                "url": (f"https://github.com/{slug}/releases" if r.get("isDraft")
                        else f"https://github.com/{slug}/releases/tag/{r.get('tagName') or ''}"),
            }
            for r in rels if isinstance(r, dict)
        ]
    else:
        info["gh_error"] = _gh_error(err or out)
    return info


def release_publish(record: dict, payload: dict) -> dict:
    """
    创建 GitHub release 并上传资产。

    顺序上把「能不能发」的检查全做在前面 —— 一旦文件开始上传，
    中途失败会在 GitHub 上留下一个草稿，反复几次会有垃圾。
    """
    path = (record.get("path") or "").strip()
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "本地路径不存在"}
    slug = _gh_slug(record)
    if not slug:
        return {"ok": False, "error": "这个项目还没关联 GitHub 仓库，先在编辑里填上地址"}
    if not os.path.isdir(os.path.join(path, ".git")):
        return {"ok": False, "error": "这个目录不是 Git 仓库"}
    if not _gh_bin():
        return {"ok": False, "error": "没检测到 gh 命令行工具，装一个才能发布：https://cli.github.com"}

    # 和推送同一套预检：仓库不属于当前账号、又没有写权限时，早点说，
    # 别等资产传了一半才 403（那会在 GitHub 上留一个没用的草稿）。
    access = check_write_access(slug)
    if access["block"]:
        return {"ok": False, "error": access["error"]}

    tag = (payload.get("tag") or "").strip()
    if not tag:
        return {"ok": False, "error": "版本号（tag）不能为空"}
    if tag.startswith("-") or ".." in tag or not re.fullmatch(r"[A-Za-z0-9._\-/]+", tag):
        return {"ok": False, "error": "版本号只能用字母、数字和 . - _ /，且不能以 - 开头"}

    title = (payload.get("title") or "").strip() or tag
    notes = (payload.get("notes") or "").strip()
    draft = bool(payload.get("draft", True))
    pre = bool(payload.get("prerelease", False))

    # 未推送的提交必须拦住：release 的 tag 是打在**远端** commit 上的，
    # 本地没推的话，发出去的包和仓库里的代码会差一截，而且用户不会发现。
    ab = _git(path, "rev-list", "--left-right", "--count", "@{u}...HEAD", timeout=10)
    ahead = 0
    if ab and "\t" in ab:
        right = ab.split("\t")[1] if len(ab.split("\t")) > 1 else "0"
        ahead = int(right.strip()) if right.strip().isdigit() else 0
    if ahead > 0:
        return {
            "ok": False,
            "error": f"本地有 {ahead} 个提交还没推送。release 的 tag 会打在远程的旧提交上，"
                     f"先推送再发布。",
        }

    # 收资产：自动打包 + 用户挑的文件
    # 纯中文文件名的资产要换成 ASCII；默认换成「仓库名-tag」（如 chouzhen-v1.1.4.exe），
    # 一眼能认出来是什么，而不是没头没脑的 asset-1.exe。用户在前端也可以自己改名字。
    repo_name = slug.split("/")[-1]
    base_hint = f"{repo_name}-{tag}"
    assets: list[str] = []
    staged: list[str] = []      # 为了改名而临时复制的副本，传完就删
    renamed: list[dict] = []    # 名字被改过的，要如实告诉用户
    packed = 0
    if payload.get("auto_zip", True):
        zp, err, packed = pack_project(path, tag, base_hint)
        if err:
            return {"ok": False, "error": err}
        assets.append(zp)

    used = {os.path.basename(a).lower() for a in assets}
    picked = [x.strip() for x in (payload.get("files") or [])
              if isinstance(x, str) and x.strip()]
    custom_names = payload.get("names") if isinstance(payload.get("names"), list) else []
    for idx, fp in enumerate(picked, 1):
        if not os.path.isfile(fp):
            continue
        try:
            if os.path.getsize(fp) > 2 * 1024 ** 3:
                return {"ok": False, "error": f"{os.path.basename(fp)} 超过 GitHub 单文件 2GB 上限"}
        except OSError:
            pass

        orig = os.path.basename(fp)
        ext_orig = os.path.splitext(orig)[1]
        custom = custom_names[idx - 1] if idx - 1 < len(custom_names) else ""
        custom = custom.strip() if isinstance(custom, str) else ""
        if custom:
            # 用户自己填了名字（只填写了主体没写扩展名时，沿用原文件扩展名）
            if not os.path.splitext(custom)[1]:
                custom += ext_orig
            safe = safe_asset_name(custom, idx, base_hint)
        else:
            safe = safe_asset_name(orig, idx, base_hint)
        # 同一次上传里两个资产同名会被 GitHub 拒掉，加序号岔开
        stem, ext = os.path.splitext(safe)
        n = 2
        while safe.lower() in used:
            safe = f"{stem}-{n}{ext}"
            n += 1
        used.add(safe.lower())

        if safe == orig:
            assets.append(fp)            # 原名本来就干净，不用复制
            continue

        up_dir = DATA_DIR / "_release" / "_up"
        up_dir.mkdir(parents=True, exist_ok=True)
        dst = up_dir / safe
        try:
            shutil.copyfile(fp, dst)
        except OSError as exc:
            return {"ok": False, "error": f"准备资产 {orig} 失败：{exc}"}
        staged.append(str(dst))
        assets.append(str(dst))
        renamed.append({"from": orig, "to": safe})

    if not assets:
        return {"ok": False, "error": "没有可上传的资产，勾一个来源再发布"}

    # 说明写进临时文件 —— 比塞进命令行参数稳，多行文本不会被 shell 或长度限制折腾
    notes_file = DATA_DIR / "_release" / "_notes.md"
    notes_file.parent.mkdir(parents=True, exist_ok=True)
    notes_file.write_text(notes or f"{title}", encoding="utf-8")

    args = [
        "release", "create", tag, *assets,
        "--repo", slug,
        "--title", title,
        "--notes-file", str(notes_file),
    ]
    if draft:
        args.append("--draft")
    if pre:
        args.append("--prerelease")

    # 600 秒：真有大文件要传时不能太早掐，但也不能无限等
    code, out, err = _gh_run(path, *args, timeout=600)

    # 临时文件不管成败都清掉，别留在 data 里
    for a in assets:
        if a.startswith(str(DATA_DIR / "_release")):
            try:
                os.remove(a)
            except OSError:
                pass
    try:
        os.remove(notes_file)
    except OSError:
        pass
    up_dir = DATA_DIR / "_release" / "_up"
    if up_dir.is_dir():
        try:
            shutil.rmtree(up_dir, ignore_errors=True)
        except OSError:
            pass

    if code != 0:
        return {"ok": False, "error": _gh_error(err or out), "state": release_state(record)}

    # 草稿状态下 GitHub 不给 tag 页面（下载地址是 untagged-xxxx 这种临时路径），
    # 所以草稿就指到 release 列表页，别给一个点进去 404 的链接
    if draft:
        url = f"https://github.com/{slug}/releases"
    else:
        url = f"https://github.com/{slug}/releases/tag/{tag}"
    # 顺手把远端 tag 拉回本地，让 git tag 也能看到 —— 失败无所谓，不影响发布结果
    _git_run(path, *_gh_helper_args(), "fetch", "--tags", "--quiet", timeout=60)

    tail = []
    if packed:
        tail.append(f"源码包 {packed} 个文件")
    if len(assets) > (1 if payload.get("auto_zip", True) else 0):
        tail.append(f"共 {len(assets)} 个资产")
    msg = f"{'已存为草稿' if draft else '已发布'} {tag}"
    if tail:
        msg += "（" + "、".join(tail) + "）"
    # 名字被 GitHub 规则改过的，明说 —— 否则用户去页面找不到自己那个文件
    if renamed:
        msg += "；" + "、".join(f"{r['from']} 改名为 {r['to']}" for r in renamed)

    log(f"Release {slug} {msg}")
    return {
        "ok": True,
        "msg": msg,
        "url": url,
        "draft": draft,
        "renamed": renamed,
        "state": release_state(record),
    }


def release_edit(record: dict, payload: dict) -> dict:
    """
    对已有的 release 做事：草稿转正式、删掉草稿。

    草稿只是个未公开的壳子，正式发布还得再走一步 —— 本来要跑去 GitHub
    网页点 Publish，这里直接用 gh 补上，省一次跳转。
    """
    path = (record.get("path") or "").strip()
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "本地路径不存在"}
    slug = _gh_slug(record)
    if not slug:
        return {"ok": False, "error": "这个项目还没关联 GitHub 仓库，先在编辑里填上地址"}
    if not _gh_bin():
        return {"ok": False, "error": "没检测到 gh 命令行工具，装一个才能操作：https://cli.github.com"}

    tag = (payload.get("tag") or "").strip()
    if not tag:
        return {"ok": False, "error": "没指定版本号"}
    action = (payload.get("action") or "").strip()

    if action == "publish_draft":
        # 必须写成 --draft=false：这个开关不给值时默认 true，
        # 光写 --draft 会把已经是草稿的东西再存一次草稿，看着像没反应
        code, out, err = _gh_run(
            path, "release", "edit", tag, "--repo", slug, "--draft=false", timeout=90)
        done = f"已发布 {tag}"
    elif action == "delete_draft":
        code, out, err = _gh_run(
            path, "release", "delete", tag, "--repo", slug, "--yes", timeout=90)
        done = f"已删除草稿 {tag}"
    else:
        return {"ok": False, "error": f"未知操作：{action}"}

    if code != 0:
        return {"ok": False, "error": _gh_error(err or out), "state": release_state(record)}

    # 草稿发布后远端才有真 tag，拉回本地让 git tag 也能看到
    _git_run(path, *_gh_helper_args(), "fetch", "--tags", "--quiet", timeout=60)
    log(f"Release {slug} {done}")
    return {"ok": True, "msg": done, "state": release_state(record)}


# ─────────────────────────── 目录扫描 ───────────────────────────

SKIP_DIRS = {
    "node_modules", "__pycache__", ".venv", "venv", "env", "site-packages",
    "windows", "program files", "program files (x86)", "programdata",
    "appdata", "$recycle.bin", "system volume information", "recovery",
    ".cache", ".git", ".idea", ".vscode", ".conda", "dist", "build", ".next",
    ".nuxt", "vendor", "target", "bin", "obj", "packages",
}


def scan_for_repos(root: str, max_depth: int = 3, limit: int = 500) -> list[dict]:
    """
    从 root 往下广度优先找「含 .git 的目录」。
    找到就记录并**不再往里钻**（仓库内部不会再有独立仓库，除非 submodule，通常也不需要）。
    """
    root = os.path.abspath(root)
    found: list[dict] = []
    queue: list[tuple[str, int]] = [(root, 0)]
    seen: set[str] = set()

    while queue and len(found) < limit:
        cur, depth = queue.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except (PermissionError, OSError):
            continue

        if any(e.name == ".git" for e in entries):
            remote = read_remote_from_config(cur)
            found.append({
                "path": cur,
                "name": os.path.basename(cur) or cur,
                "remote": remote,
                "github": normalize_github(remote),
                "language": infer_language(cur),
            })
            continue

        if depth >= max_depth:
            continue
        for e in entries:
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            low = e.name.lower()
            if low in SKIP_DIRS or low.startswith("."):
                continue
            queue.append((e.path, depth + 1))

    found.sort(key=lambda x: x["path"].lower())
    return found


# ─────────────────────────── 按链接反查本地 ───────────────────────────
#
# 平时是「本地项目 → 看它的远程」，这里反过来：给一个仓库地址，
# 问本机哪里有它的克隆。
#
# Git 没有全盘索引这种东西，只能自己去翻 .git/config 比对 origin。
# 所以分两轮：
#   1) 已登记的十几个项目 —— 几十毫秒，覆盖绝大多数情况
#   2) scan_roots 扫一遍 —— 能捞到「克隆了但没登记」的漏网仓库，慢一些
# 不扫整个磁盘是故意的：一个 D 盘扫下来动辄几十秒，还容易卡在系统目录上。


def find_local_clones(url: str, deep: bool = True, extra_roots=None) -> dict:
    """给一个仓库地址，反查本机哪里有它的克隆。"""
    parts = split_remote(url)
    if not parts:
        return {
            "ok": False,
            "error": "这不像一个仓库地址。要能看出「谁/仓库名」两段，"
                     "比如 https://github.com/zy2755/project-hub 或 git@github.com:zy2755/project-hub.git",
            "slug": "",
        }
    host, owner, repo = parts
    slug = "/".join(parts).lower()

    seen: set[str] = set()
    hits: list[dict] = []

    def push(path: str, name: str = "", pid: str = "", registered: bool = False, why: str = "") -> None:
        key = _norm_cmp(path)
        if not path or key in seen:
            return
        seen.add(key)
        hits.append({
            "path": path,
            "name": name or os.path.basename(path.rstrip("\\/")) or path,
            "id": pid,
            "registered": registered,
            "exists": os.path.isdir(path),
            "why": why,
        })

    # 第一轮：登记过的
    # 不能只比 github 字段 —— 那个可能空着、填错、或者填了别名。
    # .git/config 里的 origin 才是事实，顺手读一下成本极低（纯文本解析，不跑 git）。
    for rec in (_STORE.get("projects") or []):
        path = rec.get("path") or ""
        if not path:
            continue
        by_field = repo_slug(rec.get("github")) == slug
        by_config = False
        if not by_field and os.path.isdir(path):
            by_config = repo_slug(read_remote_from_config(path)) == slug
        if by_field or by_config:
            # 命中 github 字段是常态，不用再说一遍（标签上已经写了「已登记」）；
            # 靠 .git/config 才认出来的要说，因为这说明记录里的仓库地址是空或错的
            push(path, rec.get("name"), rec.get("id") or "", True,
                 "" if by_field else "记录里的仓库地址没填对，靠 .git/config 认出来的")

    # 第二轮：扫扫描根，捞没登记的
    scanned = 0
    roots: list[str] = []
    if deep:
        for r in list(extra_roots or []) + list(_STORE.get("scan_roots") or []):
            if r and r not in roots and os.path.isdir(r):
                roots.append(r)
        for root in roots:
            for item in scan_for_repos(root):
                scanned += 1
                if repo_slug(item.get("remote")) == slug:
                    push(item["path"], item.get("name"), "", False, "磁盘上有，但没登记")

    # 登记过的排前面，都好过「只是个文件夹」
    hits.sort(key=lambda h: (not h["registered"], not h["exists"], h["path"].lower()))

    return {
        "ok": True,
        "slug": slug,
        "host": host,
        "owner": owner,
        "repo": repo,
        "pretty": f"{owner}/{repo}",
        "hits": hits[:20],
        "scanned": scanned,
        "deep": deep,
        "roots": roots,
    }


# ─────────────────────────── 批量修路径 ───────────────────────────
#
# 场景：`D:\git克隆` 改名了、或者换机器后盘符从 D 变成 E。
# 几十条记录的路径全部失效，一条条点「编辑」改到崩溃。
#
# 做法：找出所有「文件夹已经不在了」的项目，求它们的共同父目录当旧根，
# 用户只填新根，剩下按前缀替换重算 —— 再逐个校验新路径是否真的存在。
# 校验这一步不能省：算出来看着对、实际不存在的情况很常见（比如只搬了一半）。


def _norm_cmp(path: str) -> str:
    """Windows 路径大小写不敏感，比较前统一口径。"""
    return os.path.normcase(os.path.normpath(path))


def _under(path: str, root: str) -> bool:
    """path 是不是在 root 里面（含相等）。Windows 大小写不敏感。"""
    p, r = _norm_cmp(path), _norm_cmp(root).rstrip("\\/")
    return bool(r) and (p == r or p.startswith(r + os.sep))


def _common_root(paths: list[str]) -> str:
    """
    猜一组路径的「共同旧根」。

    不能用「取所有路径的公共前缀」那种写法 —— 项目散在 C: 和 D: 时公共前缀是空的，
    可实际上其中一大半都在 D:\\git克隆 下面。所以改成投票：
    把所有可能的上级目录当候选，谁能覆盖最多的失效项目就选谁，
    覆盖数一样时选层级更深的（更精确，但也只到父目录，不会把项目自己也当成根）。
    """
    paths = [os.path.normpath(p) for p in paths if p]
    if not paths:
        return ""
    cands: set[str] = set()
    for p in paths:
        parts = Path(p).parts
        for i in range(1, len(parts)):          # 只到父级，不含路径本身
            cands.add(os.path.join(*parts[:i]))

    best, best_key = "", (0, 0)
    for c in cands:
        cover = sum(1 for p in paths if _under(p, c))
        key = (cover, len(Path(c).parts))
        if key > best_key:
            best, best_key = c, key
    return best


def _rebase(old_path: str, old_root: str, new_root: str) -> str:
    """把 old_path 里以 old_root 开头的那一段换成 new_root，不在其下返回空串。"""
    if not old_root or not new_root:
        return ""
    o = os.path.normpath(old_path)
    r = os.path.normpath(old_root).rstrip("\\/")
    if not r:
        return ""
    if _norm_cmp(o) == _norm_cmp(r):
        return os.path.normpath(new_root)
    prefix = r + os.sep
    if not _norm_cmp(o).startswith(_norm_cmp(prefix)):
        return ""
    tail = o[len(prefix):]
    return os.path.normpath(os.path.join(os.path.normpath(new_root), tail))


def _missing_paths() -> list[dict]:
    """实时扫一遍清单，挑出磁盘上已经不存在的路径（不依赖探测缓存，可能过期）。"""
    with _LOCK:
        rows = [dict(p) for p in _STORE["projects"]]
    return [p for p in rows if p.get("path") and not os.path.isdir(str(p["path"]))]


def path_repair_plan(old_root: str = "", new_root: str = "") -> dict:
    """算出「旧根 → 新根」的替换方案，一条都不落盘。"""
    bad = _missing_paths()
    guess = _common_root([str(p["path"]) for p in bad])
    old_root = (old_root or "").strip().strip('"')
    new_root = (new_root or "").strip().strip('"')
    if not old_root:
        old_root = guess

    items = []
    for p in bad:
        old = str(p["path"])
        new = _rebase(old, old_root, new_root) if (old_root and new_root) else ""
        # 前缀对不上时退一步：新根下面有没有同名文件夹？
        # 换了盘、或者中途改过上级目录名，这条能救回来。名字对上了才用，
        # 而且新路径会原样显示给用户确认，不会偷偷改。
        by_name = False
        if not new and new_root:
            cand = os.path.normpath(os.path.join(os.path.normpath(new_root),
                                                 os.path.basename(old.rstrip("\\/"))))
            if os.path.isdir(cand):
                new, by_name = cand, True

        if not old_root or not new_root:
            note, state = "填上新位置才能算", "wait"
        elif not new:
            note, state = "", "skip"
        elif os.path.isdir(new):
            note, state = ("按文件夹名对新根，确认一下对不对" if by_name else ""), "ok"
        else:
            note, state = "", "gone"
        items.append({
            "id": p["id"],
            "name": p.get("name") or os.path.basename(old),
            "old_path": old,
            "new_path": new,
            "state": state,
            "note": note,
        })

    # 能修的排前面 —— 打开弹窗第一眼该看到「可以做点什么」
    order = {"ok": 0, "gone": 1, "skip": 2, "wait": 3}
    items.sort(key=lambda x: (order.get(x["state"], 9), x["name"].lower()))
    return {
        "items": items,
        "old_root": old_root,
        "old_root_guess": guess,
        "new_root": new_root,
        "total": len(_STORE["projects"]),
        "missing": len(bad),
    }


def path_repair_apply(items: list[dict]) -> dict:
    """
    落盘。前端送来的是「我自己确认过的 id + 新路径」，
    但后端还是要再查一遍目录在不在 —— 前端那一眼可能是几分钟前的。
    """
    done: list[dict] = []
    skipped: list[dict] = []
    with _LOCK:
        for it in items or []:
            pid = str(it.get("id") or "")
            raw = str(it.get("path") or "").strip().strip('"')
            # 空串不能直接 normpath —— Windows 上 normpath("") 是 "."，
            # 而 "." 又真的存在，于是一个空路径会被当成合法值写进清单。
            if not raw or not os.path.isabs(raw):
                skipped.append({"id": pid, "why": "路径无效"})
                continue
            new = os.path.normpath(raw)
            rec = find_project(pid)
            if not rec:
                skipped.append({"id": pid, "why": "记录不存在"})
                continue
            if not os.path.isdir(new):
                skipped.append({"id": pid, "name": rec.get("name"), "why": "文件夹不存在"})
                continue
            old = rec.get("path")
            rec["path"] = new
            _PROBE_CACHE.pop(pid, None)
            done.append({"id": pid, "name": rec.get("name"), "from": old, "to": new})
        if done:
            save_store()

    msg = f"已修复 {len(done)} 个项目路径" if done else "没有改动任何项目"
    if skipped:
        msg += f"；{len(skipped)} 个跳过（{skipped[0]['why']}）"
    log(f"批量修路径：改好 {len(done)} 个，跳过 {len(skipped)} 个")
    return {"ok": True, "msg": msg, "done": done, "skipped": skipped}


# ─────────────────────────── 数据操作 ───────────────────────────

def find_project(pid: str) -> dict | None:
    for p in _STORE["projects"]:
        if p.get("id") == pid:
            return p
    return None


def upsert_project(payload: dict, pid: str | None = None, save: bool = True) -> dict:
    """
    save=False 时不落盘，留给调用方批量写完一次存。

    扫描导入一次要进十几个项目，逐个 save_store() 会连写十几份备份快照，
    既慢又把 backups/ 刷满 —— 真正有用的是「导入前那一份」。
    """
    path = (payload.get("path") or "").strip().strip('"')
    if not path:
        raise ValueError("本地路径不能为空")
    path = os.path.normpath(path)
    github = normalize_github(payload.get("github"))

    tags = payload.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r"[,，\s]+", tags) if t.strip()]

    with _LOCK:
        # 带了 id 就更新已有记录，否则新建
        target_id = pid or (payload.get("id") or "")
        rec = find_project(target_id) if target_id else None
        if rec is None:
            rec = {
                "id": uuid.uuid4().hex[:10],
                "created_at": now_iso(),
                "last_opened": None,
                "favorite": False,
            }
            _STORE["projects"].append(rec)

        rec["name"] = (payload.get("name") or os.path.basename(path) or path).strip()
        rec["path"] = path
        rec["github"] = github or ""
        rec["description"] = (payload.get("description") or "").strip()
        rec["tags"] = tags
        lang = (payload.get("language") or "").strip() if isinstance(payload.get("language"), str) else ""
        if not lang:
            lang = rec.get("language") or (infer_language(path) if os.path.isdir(path) else "")
        rec["language"] = str(lang).strip()
        if "favorite" in payload:
            rec["favorite"] = bool(payload["favorite"])
        if save:
            save_store()
            _PROBE_CACHE.pop(rec["id"], None)
    return rec


def delete_project(pid: str) -> bool:
    with _LOCK:
        before = len(_STORE["projects"])
        _STORE["projects"] = [p for p in _STORE["projects"] if p.get("id") != pid]
        if len(_STORE["projects"]) != before:
            save_store()
            _PROBE_CACHE.pop(pid, None)
            return True
    return False


# ─────────────────── 清单导出 / 导入 / 备份恢复 ───────────────────
#
# 清单是这软件唯一的「资产」：19 条记录、路径、仓库地址、标签、收藏。
# 换台机器这些东西不会跟着走，坏了也没有第二份 —— 所以给它三个出口：
# 导出成文件、自动留底、坏了能挑一份恢复。

EXPORT_FIELDS = ("name", "path", "github", "language", "tags", "description",
                 "favorite", "created_at", "last_opened")


def export_payload() -> dict:
    """整份清单，字段按白名单挑一遍 —— 别把内部临时字段也导出去。"""
    with _LOCK:
        projects = []
        for p in _STORE["projects"]:
            row = {k: p.get(k) for k in EXPORT_FIELDS if k in p}
            row["tags"] = list(row.get("tags") or [])
            projects.append(row)
        return {
            "app": APP_NAME,
            "version": _STORE.get("version") or 1,
            "exported_at": now_iso(),
            "projects": projects,
            "scan_roots": list(_STORE.get("scan_roots") or []),
        }


def import_projects(data: dict) -> dict:
    """
    合并导入：按「本地路径」判重，已存在的跳过，不会覆盖你现在改过的记录。

    为什么不按 id 判重：导出的文件可能来自另一台机器，那边的 id 在这边毫无意义，
    真正能代表「同一个项目」的是它的本地路径。
    """
    rows = data.get("projects")
    if not isinstance(rows, list):
        return {"ok": False, "error": "这个文件里没有 projects 列表，不像是本软件导出的清单"}

    added = skipped = 0
    bad = 0
    with _LOCK:
        existing = {os.path.normpath(p.get("path") or "").lower()
                    for p in _STORE["projects"]}
        for row in rows:
            if not isinstance(row, dict):
                bad += 1
                continue
            path = (row.get("path") or "").strip().strip('"')
            if not path:
                bad += 1
                continue
            path = os.path.normpath(path)
            key = path.lower()
            if key in existing:
                skipped += 1
                continue
            _STORE["projects"].append({
                "id": uuid.uuid4().hex[:10],
                "name": (row.get("name") or os.path.basename(path) or path).strip(),
                "path": path,
                "github": normalize_github(row.get("github")) or "",
                "language": str(row.get("language") or "").strip(),
                "tags": [str(t).strip() for t in (row.get("tags") or []) if str(t).strip()],
                "description": (row.get("description") or "").strip(),
                "favorite": bool(row.get("favorite")),
                "created_at": row.get("created_at") or now_iso(),
                "last_opened": row.get("last_opened"),
            })
            existing.add(key)
            added += 1

        # 扫描根也并进来：换机后「扫描导入」能直接选上次那些目录
        roots = data.get("scan_roots") or []
        if isinstance(roots, list):
            have = {str(r).lower() for r in _STORE.get("scan_roots") or []}
            for r in roots:
                r = str(r or "").strip()
                if r and r.lower() not in have:
                    _STORE.setdefault("scan_roots", []).append(r)
                    have.add(r.lower())

        if added:
            save_store()

    msg = f"导入 {added} 个" if added else "没有新增（路径都已存在）"
    if skipped:
        msg += f"，跳过 {skipped} 个重复路径"
    if bad:
        msg += f"，{bad} 条格式不对已忽略"
    log(f"导入清单：新增 {added}，跳过 {skipped}，异常 {bad}")
    return {"ok": True, "added": added, "skipped": skipped, "bad": bad,
            "total": len(_STORE["projects"]), "msg": msg}


def _backup_time(name: str, fallback: float) -> str:
    """
    备份时间优先从文件名里读。

    不能用文件的 mtime —— copy2 会把源文件的修改时间一起带过来，
    于是「刚才存的备份」会显示成「上次改清单的时间」，看着像没备份成功。
    """
    m = re.match(r"projects-(\d{8})-(\d{6})", name)
    if m:
        try:
            t = time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"))
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
        except ValueError:
            pass
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(fallback))


def list_backups() -> list[dict]:
    """备份列表，新的排前面。项目数读不出来（文件坏了）标成 -1，正好也是个信号。"""
    if not BACKUP_DIR.is_dir():
        return []
    out = []
    for f in BACKUP_DIR.glob("projects-*.json"):
        try:
            st = f.stat()
            try:
                n = len(json.loads(f.read_text(encoding="utf-8")).get("projects") or [])
            except Exception:  # noqa: BLE001  文件坏了也要列出来，让人看见
                n = -1
            out.append({
                "name": f.name,
                "size": st.st_size,
                "at": _backup_time(f.name, st.st_mtime),
                "projects": n,
            })
        except OSError:
            continue
    out.sort(key=lambda x: x["name"], reverse=True)   # 名字里就有时间戳
    return out


def restore_backup(name: str) -> dict:
    """
    用某份备份覆盖当前清单。

    动之前先把「现在这一版」也存一份 —— 万一恢复错了，还能再恢复回来。
    """
    safe = os.path.basename(name or "")
    if not re.fullmatch(r"projects-[\w.-]+\.json", safe):
        return {"ok": False, "error": "备份文件名不对"}
    path = BACKUP_DIR / safe
    if not path.is_file():
        return {"ok": False, "error": "找不到这份备份，可能已经被自动清理了"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"备份文件读不出来：{exc}"}

    projects = data.get("projects")
    if not isinstance(projects, list):
        return {"ok": False, "error": "这份备份里没有项目列表，不敢覆盖"}

    with _LOCK:
        _backup_now()                      # 先给现在这版留底
        _STORE["projects"] = projects
        if isinstance(data.get("scan_roots"), list):
            _STORE["scan_roots"] = data["scan_roots"]
        save_store(backup=False)
        _PROBE_CACHE.clear()               # 状态全变了，旧缓存别留着误导人

    log(f"恢复备份 {safe}：{len(projects)} 个项目")
    return {"ok": True, "count": len(projects),
            "msg": f"已恢复到 {safe}（{len(projects)} 个项目）"}


def git_push_all() -> dict:
    """
    把所有「本地领先远程」的项目挨个推上去。

    只挑缓存里 ahead>0 的：缓存说没得推就跳过（本来也不该推）；
    缓存说有就推 —— 哪怕它其实已经同步了，git 也只会回一句 Everything up-to-date，
    不会出事。
    """
    with _LOCK:
        recs = [dict(p) for p in _STORE["projects"]]

    results = []
    for rec in recs:
        st = _PROBE_CACHE.get(rec["id"]) or {}
        if not st.get("exists") or not st.get("is_git"):
            continue
        if (st.get("ahead") or 0) <= 0:
            continue
        try:
            res = git_push(rec)
        except Exception as exc:  # noqa: BLE001  单个失败不能拖垮整批
            res = {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
        results.append({
            "id": rec["id"],
            "name": rec.get("name") or os.path.basename(rec.get("path") or ""),
            "ok": bool(res.get("ok")),
            "msg": res.get("msg") or res.get("error") or "",
        })

    if results:
        # 推完重新探一遍，界面上的「待推送」才会跟着归零
        _PROBE_CACHE.update(probe_many(recs))

    ok_n = sum(1 for r in results if r["ok"])
    fail_n = len(results) - ok_n
    if not results:
        msg = "没有需要推送的项目"
    elif fail_n:
        msg = f"推成功 {ok_n} 个，失败 {fail_n} 个"
    else:
        msg = f"已推送 {ok_n} 个项目"
    log(f"全部推送：成功 {ok_n}，失败 {fail_n}")
    return {"ok": True, "results": results, "pushed": ok_n,
            "failed": fail_n, "msg": msg}


def state_payload(probe: bool = False) -> dict:
    with _LOCK:
        projects = [dict(p) for p in _STORE["projects"]]
        scan_roots = list(_STORE["scan_roots"])

    if probe:
        fresh = probe_many(projects)
        _PROBE_CACHE.update(fresh)

    items = []
    for p in projects:
        item = dict(p)
        item["status"] = _PROBE_CACHE.get(p["id"])
        items.append(item)

    # 汇总统计，前端顶部那排数字直接用它
    stats = {
        "total": len(items),
        "dirty": sum(1 for i in items if (i["status"] or {}).get("dirty")),
        "ahead": sum(1 for i in items if (i["status"] or {}).get("ahead", 0) > 0),
        "missing": sum(1 for i in items if i["status"] and not i["status"].get("exists")),
        "mismatch": sum(1 for i in items if (i["status"] or {}).get("match") is False),
        "linked": sum(1 for i in items if i.get("github")),
        "unlinked": sum(1 for i in items if not i.get("github")),
        # 上面那个 missing 来自探测缓存（可能还没探测、也可能过期）；
        # 这一个是真的去看目录在不在，用来决定「批量修路径」的提示条要不要出现。
        "missing_paths": sum(
            1 for i in items if i.get("path") and not os.path.isdir(str(i["path"]))),
    }
    return {"projects": items, "stats": stats, "scan_roots": scan_roots, "web_dir": str(WEB_DIR)}


# ─────────────────────────── 执行外部动作 ───────────────────────────

def list_drives() -> list[str]:
    """枚举本机盘符（Windows 下枚举 A-Z，存在的留下）。"""
    if not IS_WIN:
        return ["/"]
    drives = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        root = f"{letter}:\\"
        try:
            if os.path.exists(root):
                drives.append(root)
        except OSError:
            continue
    return drives


def shortcuts_of() -> list[dict]:
    """目录选择器左侧那排快捷入口。"""
    out: list[dict] = []
    home = os.path.expanduser("~")
    for label, p in (
        ("主目录", home),
        ("桌面", os.path.join(home, "Desktop")),
        ("下载", os.path.join(home, "Downloads")),
        ("文档", os.path.join(home, "Documents")),
    ):
        if os.path.isdir(p):
            out.append({"label": label, "path": p})
    for r in _STORE.get("scan_roots", [])[:4]:
        if os.path.isdir(r):
            out.append({"label": os.path.basename(r.rstrip("\\/")) or r, "path": r})
    for d in list_drives():
        out.append({"label": d, "path": d})
    return out


def browse_dir(target: str = "", with_files: bool = False) -> dict:
    """
    给界面里的「内置目录选择器」用：列出一个目录下的子文件夹。
    with_files=True 时顺便列出文件（发布资产选择器要用）。

    ── 为什么不用系统自带的文件夹对话框？
       那要让服务进程起一个 PowerShell 子进程去弹 WinForms 的 FolderBrowserDialog，
       而这个子进程还带着 CREATE_NO_WINDOW 标志 —— 它没有真正的宿主窗口，
       结果就是：对话框不显示、进程也不退出，前端按钮永远停在「弹窗中…」。
       顺便还会留下一堆僵尸 powershell.exe。
       内置浏览器不依赖任何外部 GUI，最省事也最稳。
    """
    if not target:
        # 空白起点 = 盘符列表
        return {
            "path": "",
            "parent": None,
            "is_drive_root": True,
            "self_repo": False,
            "self_github": "",
            "dirs": [{"name": d, "path": d, "is_repo": False} for d in list_drives()],
            "files": [],
            "shortcuts": shortcuts_of(),
        }

    target = os.path.normpath(target)
    if not os.path.isdir(target):
        raise ValueError(f"目录不存在：{target}")

    parent = os.path.dirname(target)
    if parent == target or len(target.rstrip("\\/")) <= 2:
        parent = ""  # 已经在盘符根，再往上就是盘符列表

    dirs = []
    files = []
    try:
        with os.scandir(target) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name in ("$Recycle.Bin", "System Volume Information",
                                      "Recovery", ".git"):
                            continue
                        dirs.append({
                            "name": e.name,
                            "path": e.path,
                            "is_repo": os.path.exists(os.path.join(e.path, ".git")),
                        })
                    elif with_files:
                        try:
                            size = e.stat(follow_symlinks=False).st_size
                        except OSError:
                            size = 0
                        files.append({"name": e.name, "path": e.path, "size": size})
                except OSError:
                    continue
    except PermissionError:
        raise ValueError("没有权限读取这个目录")
    except OSError as exc:
        raise ValueError(f"读取失败：{exc}")

    # Git 仓库排前面 —— 这个工具的用途就是找仓库，让它先露头
    dirs.sort(key=lambda x: (not x["is_repo"], x["name"].lower()))

    # 文件按「像不像发布产物」排：.zip/.exe/.msi 这些大概率就是要传的资产
    if with_files:
        rel_ext = (".zip", ".7z", ".rar", ".tar", ".gz", ".exe", ".msi", ".apk",
                   ".ipa", ".dmg", ".whl", ".deb", ".rpm", ".jar", ".pkg")
        files.sort(key=lambda f: (not f["name"].lower().endswith(rel_ext),
                                  -f["size"], f["name"].lower()))
        files = files[:1500]

    self_repo = os.path.exists(os.path.join(target, ".git"))
    remote = read_remote_from_config(target) if self_repo else None

    return {
        "path": target,
        "parent": parent,
        "is_drive_root": len(target.rstrip("\\/")) <= 2,
        "self_repo": self_repo,
        "self_github": normalize_github(remote) or "",
        "self_language": infer_language(target) if self_repo else "",
        "dirs": dirs[:600],
        "files": files,
        "shortcuts": shortcuts_of(),
    }


# ────────────────────── 把新开的窗口顶到最前 ──────────────────────
#
# 为什么需要这一段：
# 我们是**后台服务进程**，从它启动 explorer.exe / VS Code 时，Windows 的「前台锁」
# （foreground lock）不允许非前台进程抢焦点 —— 窗口其实开出来了，但排在浏览器窗口
# 下面，只在任务栏闪一下。这不是 explorer 的问题，任何后台进程启动 GUI 都这样。
# 做法：等窗口真的出现后，用 SetWindowPos 先钉成 TOPMOST 再撤销（这一步不受前台锁
# 限制），窗口就落到 z 序最上层；想连焦点一起给，再补一次模拟 Alt 键 —— 系统认定
# "刚有用户输入"才会放行 SetForegroundWindow。

EXPLORER_CLASSES = ("CabinetWClass", "ExploreWClass")   # 资源管理器
VSCODE_CLASSES = ("Chrome_WidgetWin_1",)                # VS Code 是 Electron，类名跟 Chrome 一样

_ENUM_PROC = None   # 回调类型缓存，别每次调用都重建


def _user32():
    """取一个声明好原型的 user32 —— 不声明的话 64 位下 HWND 会被截成 32 位。"""
    u = ctypes.windll.user32
    if getattr(u, "_ph_typed", False):
        return u
    P, I, U = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint
    W = ctypes.POINTER(ctypes.c_wchar)
    u.SetWindowPos.argtypes = [P, P, I, I, I, I, U]
    u.SetForegroundWindow.argtypes = [P]
    u.SetForegroundWindow.restype = ctypes.c_int
    u.GetForegroundWindow.restype = P
    u.IsIconic.argtypes = [P]
    u.IsIconic.restype = ctypes.c_int
    u.ShowWindow.argtypes = [P, I]
    u.GetClassNameW.argtypes = [P, W, I]
    u.GetWindowTextW.argtypes = [P, W, I]
    u.BringWindowToTop.argtypes = [P]
    u.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, U, P]
    u._ph_typed = True
    return u


def _windows_by_class(classes: tuple[str, ...]) -> dict[int, str]:
    """枚举当前所有指定类名的顶层窗口 → {hwnd: 窗口标题}"""
    global _ENUM_PROC
    if not IS_WIN:
        return {}
    if _ENUM_PROC is None:
        _ENUM_PROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    u = _user32()
    found: dict[int, str] = {}

    def cb(hwnd, _lparam):
        cls = ctypes.create_unicode_buffer(128)
        if u.GetClassNameW(hwnd, cls, 128) and cls.value in classes:
            title = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(hwnd, title, 512)
            found[int(hwnd or 0)] = title.value
        return True

    u.EnumWindows(_ENUM_PROC(cb), 0)
    return found


def _raise_window(hwnd: int) -> None:
    """把某个窗口提到最前，并尽量把焦点也给它。失败也只是"窗口在后面"，不影响功能。"""
    if not IS_WIN or not hwnd:
        return
    u = _user32()
    SW_RESTORE = 9
    HWND_TOPMOST, HWND_NOTOPMOST = ctypes.c_void_p(-1), ctypes.c_void_p(-2)
    flags = 0x0002 | 0x0001 | 0x0010 | 0x0040  # NOMOVE | NOSIZE | NOACTIVATE | SHOWWINDOW
    h = ctypes.c_void_p(hwnd)
    try:
        if u.IsIconic(h):
            u.ShowWindow(h, SW_RESTORE)
        # 钉成置顶再撤销：绕开前台锁，窗口稳稳落到 z 序最上层
        u.SetWindowPos(h, HWND_TOPMOST, 0, 0, 0, 0, flags)
        u.SetWindowPos(h, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        u.BringWindowToTop(h)
        if u.GetForegroundWindow() != hwnd:
            u.SetForegroundWindow(h)
        if u.GetForegroundWindow() != hwnd:
            # 还抢不到焦点：模拟一次 Alt（单独按 Alt 不触发任何操作），
            # 让系统认为刚发生过用户输入，前台锁才会松手
            VK_MENU, KEYUP = 0x12, 0x0002
            u.keybd_event(VK_MENU, 0, 0, None)
            u.keybd_event(VK_MENU, 0, KEYUP, None)
            u.SetForegroundWindow(h)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 窗口置顶失败：{exc}")


def promote_window_later(
    classes: tuple[str, ...], title_hint: str = "",
    before: dict[int, str] | None = None, timeout: float = 4.0,
) -> None:
    """
    等新窗口真的创建出来，再把它顶到最前。

    必须异步：explorer 从启动到窗口出现有几百毫秒延迟，同步等会把 HTTP 响应拖住。
    优先认「启动前不存在、现在新出现」的窗口；找不到再按标题匹配兜底
    （explorer 设了「在同一窗口打开」时会复用旧窗口，那种情况没有新窗口）。
    """
    if not IS_WIN:
        return
    base = before or {}
    hint = (title_hint or "").strip().lower()

    def work() -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.1)
            now = _windows_by_class(classes)
            fresh = [h for h in now if h not in base]
            if fresh:
                _raise_window(fresh[0])
                return
            if hint:
                hits = [h for h, t in now.items() if hint in t.lower()]
                if hits:
                    _raise_window(hits[0])
                    return

    threading.Thread(target=work, daemon=True).start()


def open_target(record: dict, target: str) -> tuple[bool, str]:
    path = record.get("path") or ""
    github = record.get("github") or ""

    if target == "folder":
        if not os.path.isdir(path):
            return False, "本地路径不存在"
        before = _windows_by_class(EXPLORER_CLASSES)
        os.startfile(path)  # noqa: S606  Windows 专用，打开资源管理器
        promote_window_later(EXPLORER_CLASSES, os.path.basename(os.path.normpath(path)), before)
        return True, "已打开文件夹"

    if target == "github":
        if not github:
            return False, "还没关联 GitHub 仓库"
        webbrowser.open(github)
        return True, "已打开 GitHub"

    if target == "vscode":
        if not os.path.isdir(path):
            return False, "本地路径不存在"
        before = _windows_by_class(VSCODE_CLASSES)
        try:
            subprocess.Popen(f'code "{path}"', shell=True, **NO_WINDOW)
            # 只按标题里的 "Visual Studio Code" 认窗口 —— 拿项目名去匹配的话，
            # 浏览器（同为 Chrome_WidgetWin_1）的标签页标题也会被误伤
            promote_window_later(VSCODE_CLASSES, "visual studio code", before, timeout=8.0)
            return True, "已在 VS Code 打开"
        except Exception as exc:  # noqa: BLE001
            return False, f"VS Code 启动失败：{exc}"

    if target == "terminal":
        if not os.path.isdir(path):
            return False, "本地路径不存在"
        try:
            subprocess.Popen(
                ["cmd", "/c", "start", "", "cmd", "/k", f"cd /d {path}"],
                shell=False, **NO_WINDOW,
            )
            return True, "已打开命令行"
        except Exception as exc:  # noqa: BLE001
            return False, f"命令行启动失败：{exc}"

    if target == "gitbash":
        if not os.path.isdir(path):
            return False, "本地路径不存在"
        for cand in (
            r"C:\Program Files\Git\git-bash.exe",
            r"C:\Program Files (x86)\Git\git-bash.exe",
        ):
            if os.path.isfile(cand):
                subprocess.Popen([cand, f"--cd={path}"], **NO_WINDOW)
                return True, "已打开 Git Bash"
        return False, "没找到 git-bash.exe"

    return False, f"未知操作：{target}"


# ─────────────────────────── HTTP 服务 ───────────────────────────

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _web_version() -> str:
    """
    前端资源的版本号 = app.js 的修改时间。

    页面开着好几天是常态，而这期间静态文件可能已经换过好几轮了。
    浏览器里跑的还是老 JS，表现出来特别迷惑：「明明改了却还是老样子」，
    甚至弹出一句代码里早就删掉的提示。让前端拿这个版本号对一下，不对就提醒刷新。
    """
    try:
        return str(int((WEB_DIR / "app.js").stat().st_mtime))
    except OSError:
        return ""


class Handler(BaseHTTPRequestHandler):
    server_version = "ProjectHub/1.0"
    protocol_version = "HTTP/1.1"

    # —— 基础响应工具 ——
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, data, code: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(code, raw, "application/json; charset=utf-8")

    def _ok(self, data=None, msg: str = "") -> None:
        self._json({"ok": True, "data": data, "msg": msg})

    def _fail(self, msg: str, code: int = 400) -> None:
        # 失败的请求全记一笔 —— 「点了没反应」的时候，这是唯一的线索来源
        log(f"{self.command} {urlparse(self.path).path} → {code}：{msg}", logging.WARNING)
        self._json({"ok": False, "error": msg}, code)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def log_message(self, fmt, *args):  # 保持控制台干净
        pass

    # —— 路由 ——
    def do_GET(self):  # noqa: N802
        try:
            path = urlparse(self.path).path
            if path.startswith("/api/"):
                return self._api_get(path)
            return self._static(path)
        except Exception:  # noqa: BLE001
            self._boom()

    def do_POST(self):  # noqa: N802
        try:
            path = urlparse(self.path).path
            return self._api_post(path)
        except Exception:  # noqa: BLE001
            self._boom()

    def do_DELETE(self):  # noqa: N802
        try:
            path = urlparse(self.path).path
            m = re.fullmatch(r"/api/projects/([0-9a-f]+)", path)
            if m:
                ok = delete_project(m.group(1))
                return self._ok({"deleted": ok}) if ok else self._fail("项目不存在", 404)
            return self._fail("未知接口", 404)
        except Exception:  # noqa: BLE001
            self._boom()

    def _boom(self) -> None:
        """
        兜底：任何没预料到的异常都要落到日志里。

        以前这种情况只会让请求悬空、前端转圈，用户看到的就是「点了没反应」，
        而现场信息随进程一起消失。现在至少有 traceback 可查。
        """
        log(f"{self.command} {urlparse(self.path).path} 未捕获异常：\n"
            f"{traceback.format_exc()}", logging.ERROR)
        try:
            self._fail("服务内部出错了，详情见 data/app.log", 500)
        except Exception:  # noqa: BLE001
            pass

    def _static(self, path: str) -> None:
        if path in ("/", ""):
            path = "/index.html"
        rel = path.lstrip("/")
        target = (WEB_DIR / rel).resolve()
        # 防目录穿越：确保解析出来的路径还在 web 目录里
        if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
            return self._send(404, b"Not Found", "text/plain; charset=utf-8")
        ctype = MIME.get(target.suffix.lower(), "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)

    def _api_get(self, path: str) -> None:
        if path == "/api/state":
            probe = "probe=1" in (self.path.split("?", 1) + [""])[1]
            return self._ok(state_payload(probe=probe))
        if path == "/api/ping":
            return self._ok({"app": APP_NAME, "pid": os.getpid(),
                             "web_version": _web_version()})
        if path == "/api/env":
            force = "force=1" in (self.path.split("?", 1) + [""])[1]
            return self._ok(env_check(force=force))
        if path == "/api/visibility":
            force = "force=1" in (self.path.split("?", 1) + [""])[1]
            with _LOCK:
                urls = [p.get("github") or "" for p in _STORE["projects"]]
            return self._ok({"map": repo_visibility(urls, force=force)})
        if path == "/api/export":
            return self._ok(export_payload())
        if path == "/api/backups":
            return self._ok({"items": list_backups(), "dir": str(BACKUP_DIR)})
        if path == "/api/log":
            qs = (self.path.split("?", 1) + [""])[1]
            m = re.search(r"lines=(\d+)", qs)
            want = int(m.group(1)) if m else 300
            data = read_log_tail(want)
            return self._ok(data)
        if path == "/api/repair-paths":
            qs = parse_qs((self.path.split("?", 1) + [""])[1])
            return self._ok(path_repair_plan(
                (qs.get("old_root") or [""])[0], (qs.get("new_root") or [""])[0]))
        if path == "/api/find-repo":
            qs = parse_qs((self.path.split("?", 1) + [""])[1])
            url = (qs.get("url") or [""])[0].strip()
            if not url:
                return self._fail("给个仓库地址才能查")
            # deep=0 只翻已登记的，秒回；默认深查，连扫描根一起翻
            deep = (qs.get("deep") or ["1"])[0] not in ("0", "false", "no")
            extra = [x for x in (qs.get("scope") or []) if x.strip()]
            res = find_local_clones(url, deep=deep, extra_roots=extra)
            if not res.get("ok"):
                return self._fail(res.get("error") or "查询失败")
            log(f"按链接反查 {res['slug']} → 命中 {len(res['hits'])} 处"
                f"（扫了 {res['scanned']} 个仓库）")
            return self._ok(res)
        # 单独探一个项目：卡片上点推送、打开提交弹窗时用它把状态拉新。
        # 前端发的是 GET，所以必须注册在 GET 分支 —— 以前只写在 do_POST 里，
        # 前端每次 GET 都吃 404「未知接口」，而探测失败又被静默吞掉，
        # 表现就是「推完了卡片还挂着待推送」。
        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/probe", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            st = probe_project(rec)
            _PROBE_CACHE[rec["id"]] = st
            return self._ok(st)
        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/git", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            return self._ok(git_detail(rec))
        # 推送前的预览：列清楚到底哪几个提交要出门。纯本地 git，点开即显示
        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/outgoing", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            return self._ok(git_outgoing(rec))
        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/diff", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            qs = (self.path.split("?", 1) + [""])[1]
            rel = parse_qs(qs).get("file", [""])[0]
            if not rel:
                return self._fail("没指定要看哪个文件")
            return self._ok(git_file_diff(rec, rel))
        return self._fail("未知接口", 404)

    def _api_post(self, path: str) -> None:
        payload = self._body()

        # 新增 / 编辑
        if path == "/api/projects":
            try:
                rec = upsert_project(payload)
                return self._ok(rec, "已保存")
            except ValueError as exc:
                return self._fail(str(exc))

        m = re.fullmatch(r"/api/projects/([0-9a-f]+)", path)
        if m:
            if not find_project(m.group(1)):
                return self._fail("项目不存在", 404)
            try:
                return self._ok(upsert_project(payload, m.group(1)), "已更新")
            except ValueError as exc:
                return self._fail(str(exc))

        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/probe", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            st = probe_project(rec)
            _PROBE_CACHE[rec["id"]] = st
            return self._ok(st)

        if path == "/api/probe-all":
            return self._ok(state_payload(probe=True))

        if path == "/api/import":
            return self._ok(import_projects(payload if isinstance(payload, dict) else {}))

        if path == "/api/restore":
            res = restore_backup((payload or {}).get("name") or "")
            if not res.get("ok"):
                return self._fail(res.get("error") or "恢复失败")
            return self._ok(res, res.get("msg") or "已恢复")

        if path == "/api/push-all":
            return self._ok(git_push_all())

        if path == "/api/open-folder":
            # 白名单，只认这几个目录 —— 别让它变成「传什么路径就开什么」的后门
            target = {"backups": BACKUP_DIR, "data": DATA_DIR}.get(
                (payload or {}).get("which") or "backups")
            if not target or not target.is_dir():
                return self._fail("这个目录还没有内容")
            try:
                os.startfile(str(target))  # noqa: S606  Windows 专用
            except Exception as exc:  # noqa: BLE001
                return self._fail(f"打不开目录：{exc}")
            return self._ok({"done": True}, "已打开")

        # 批量修路径：plan 只算不落盘，apply 真改
        if path == "/api/repair-paths":
            action = (payload.get("action") or "plan").strip()
            if action == "plan":
                return self._ok(path_repair_plan(
                    (payload.get("old_root") or "").strip(),
                    (payload.get("new_root") or "").strip(),
                ))
            if action == "apply":
                items = payload.get("items") or []
                if not isinstance(items, list):
                    return self._fail("参数格式不对")
                res = path_repair_apply(items)
                return self._ok(
                    {"done": res["done"], "skipped": res["skipped"]}, res["msg"])
            return self._fail(f"未知操作：{action}")

        # 推送预览（前端走 GET，这里也留一份，免得以后有人用 POST 调却吃 404）
        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/outgoing", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            return self._ok(git_outgoing(rec))

        # 提交 / 推送 / 拉取：一个入口，用 action 区分
        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/git", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            action = (payload.get("action") or "").strip()
            if action == "detail":
                return self._ok(git_detail(rec))
            if action == "commit":
                res = git_commit(
                    rec,
                    payload.get("message") or "",
                    payload.get("files"),
                    bool(payload.get("push")),
                )
            elif action == "push":
                res = git_push(rec)
            elif action == "pull":
                res = git_pull(rec)
            else:
                return self._fail("未知操作：" + (action or "（空）"))

            # 状态变了，顺手刷新缓存 —— 卡片上的徽章不用等下一次全量探测。
            # 这份状态直接塞进响应里，前端拿到就能改卡片，不必再多跑一趟探测
            # （那一趟以前正好撞上 probe 的 GET 404，于是「推完还显示待推送」）。
            st = probe_project(rec)
            _PROBE_CACHE[rec["id"]] = st
            if not res.get("ok"):
                return self._fail(res.get("error") or "操作失败")
            # 注意：提交成功但推送失败时 ok=True 而 error 有值，前端要能看到这段
            return self._ok({**res, "status": st}, res.get("msg") or "")

        if path == "/api/scan":
            root = (payload.get("root") or "").strip()
            if not root or not os.path.isdir(root):
                return self._fail("目录不存在：" + root)
            depth = int(payload.get("depth") or 3)
            found = scan_for_repos(root, max_depth=max(1, min(depth, 6)))
            with _LOCK:
                roots = _STORE.setdefault("scan_roots", [])
                if root not in roots:
                    roots.insert(0, root)
                    del roots[8:]  # 最多记住 8 个常用根目录
                save_store()
            known = {os.path.normpath(p.get("path", "")).lower() for p in _STORE["projects"]}
            for f in found:
                f["imported"] = os.path.normpath(f["path"]).lower() in known
            return self._ok({"root": root, "items": found})

        if path == "/api/scan/import":
            items = payload.get("items") or []
            added = 0
            added_ids: list[str] = []
            # 整批只落盘一次：8 个项目写成 8 次会连刷 8 份备份，还慢
            with _LOCK:
                for it in items:
                    try:
                        rec = upsert_project({
                            "path": it.get("path"),
                            "name": it.get("name"),
                            "github": it.get("github"),
                            "language": it.get("language"),
                            "tags": it.get("tags") or [],
                        }, save=False)
                        added_ids.append(rec["id"])
                        added += 1
                    except ValueError:
                        continue
                if added:
                    save_store()
                    for rid in added_ids:
                        _PROBE_CACHE.pop(rid, None)
            return self._ok({"added": added}, f"已导入 {added} 个项目")

        if path == "/api/pick-folder":
            # 旧接口：系统对话框，已废弃（会卡死，见 browse_dir 里的说明）。保留空返回以免老页面报错。
            return self._fail("请改用界面里的目录选择器", 410)

        if path == "/api/browse":
            try:
                return self._ok(browse_dir(
                    (payload.get("path") or "").strip(),
                    with_files=bool(payload.get("files")),
                ))
            except ValueError as exc:
                return self._fail(str(exc))

        # 发布 release：state 查现状，publish 真的发
        m = re.fullmatch(r"/api/projects/([0-9a-f]+)/release", path)
        if m:
            rec = find_project(m.group(1))
            if not rec:
                return self._fail("项目不存在", 404)
            action = (payload.get("action") or "state").strip()
            if action == "state":
                return self._ok(release_state(rec))
            if action == "publish":
                res = release_publish(rec, payload)
                if not res.get("ok"):
                    return self._fail(res.get("error") or "发布失败")
                return self._ok(
                    {"url": res.get("url") or "", "state": res.get("state") or {}},
                    res.get("msg") or "已发布",
                )
            if action in ("publish_draft", "delete_draft"):
                res = release_edit(rec, payload)
                if not res.get("ok"):
                    return self._fail(res.get("error") or "操作失败")
                return self._ok({"state": res.get("state") or {}},
                                res.get("msg") or "完成")
            return self._fail(f"未知操作：{action}")

        if path == "/api/open":
            rec = find_project(payload.get("id") or "")
            if not rec:
                return self._fail("项目不存在", 404)
            ok, msg = open_target(rec, payload.get("target") or "folder")
            if ok:
                rec["last_opened"] = now_iso()
                with _LOCK:
                    # 打开一次就备份一次纯属噪音 —— 这个字段变了不值得留底
                    save_store(backup=False)
            return self._ok({"done": ok}, msg) if ok else self._fail(msg)

        return self._fail("未知接口", 404)


# ─────────────────────────── 启动 ───────────────────────────

def port_in_use(port: int) -> bool:
    """短超时探一下端口有没有人在监听（本机探测，300ms 足够）。"""
    try:
        with socket.create_connection((HOST, port), timeout=0.3):
            return True
    except OSError:
        return False


def pick_port() -> int:
    for port in PORT_CANDIDATES:
        if port_in_use(port):
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if IS_WIN:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((HOST, port))
                return port
            except OSError:
                continue
    raise SystemExit("18800-18839 全被占用，请检查是不是开了太多实例。")


# ── 窗口启动：用户开着 Edge 就挂过去，没开才独立精简启动 ──
# 独立 profile 放在 data/ 下（data/ 本就不进版本库），不碰用户的 Edge 配置
EDGE_PROFILE_DIR = DATA_DIR / "edge-profile"
EDGE_PID_FILE = DATA_DIR / "edge-pid.json"

# 「没开 Edge」时冷启动用的精简参数。实测（空 profile，本机 Edge 156）：
#   默认 --app        17 进程 / 总工作集 929MB
#   加这一组参数       10 进程 / 总工作集 528MB
# 起决定作用的是 --disable-component-extensions-with-background-pages：
# Edge 就算 --app 也会带起 5 个内置组件扩展的渲染进程（每个约 47MB），
# --disable-extensions 拦不住它们；--disable-gpu 实测反而更费（547MB）。
EDGE_LEAN_FLAGS = [
    "--no-first-run", "--no-default-browser-check",
    "--disable-component-extensions-with-background-pages",
    "--disable-extensions",
    "--disable-sync",
    "--disable-background-mode",        # 关窗口后进程彻底退出，不留在后台
    "--disable-component-update",
    "--disable-background-networking",
    "--disable-default-apps",
]


def _parse_edge_pids(text: str) -> list[int]:
    """从 tasklist 的 CSV 输出里抠出 msedge.exe 的进程号。"""
    return [int(x) for x in re.findall(r'"msedge\.exe","(\d+)"', text or "", re.I)]


def _edge_pids() -> list[int]:
    """当前所有 msedge.exe 进程号；枚举失败就当没开（退回精简启动，总不会错）。"""
    if not IS_WIN:
        return []
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq msedge.exe", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=6, **NO_WINDOW,
        )
    except Exception:  # noqa: BLE001  超时 / 找不到命令
        return []
    if proc.returncode != 0:
        return []
    return _parse_edge_pids(proc.stdout.decode("utf-8", "replace"))


def _read_edge_pid() -> int:
    try:
        data = json.loads(EDGE_PID_FILE.read_text(encoding="utf-8"))
        return int(data.get("pid") or 0)
    except Exception:  # noqa: BLE001  文件不存在 / 内容坏了
        return 0


def _write_edge_pid(pid: int) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        EDGE_PID_FILE.write_text(json.dumps({"pid": pid}), encoding="utf-8")
    except OSError:
        pass


def edge_launch_plan(url: str, exe: str, edge_pids: list[int],
                     lean_pid: int = 0) -> tuple[list[str], bool]:
    """
    决定这次怎么开窗口：返回 (启动参数, 是否「冷启动的精简实例」)。

    三种情况：
    1. 用户自己开着 Edge（且我们起的精简窗口没在跑）
       → 不带 --user-data-dir 的 --app，直接挂到现有进程，只多一个窗口（最省）
    2. 我们的精简窗口还开着（lean_pid 还在进程表里）
       → 继续带精简配置；Chromium 会交给已有实例处理，同样只多一个窗口
    3. 一个 msedge 进程都没有 → 独立 profile + 精简参数冷启动
    """
    base = [exe, f"--app={url}", "--window-size=1360,900"]
    pids = set(edge_pids)
    lean_alive = bool(lean_pid) and lean_pid in pids
    if pids and not lean_alive:
        return base, False
    lean = base + [f"--user-data-dir={EDGE_PROFILE_DIR}", *EDGE_LEAN_FLAGS]
    return lean, not lean_alive


def open_window(url: str) -> None:
    """优先用 Edge 的 --app 模式：没有地址栏、没有标签页，看起来就是个独立软件。"""
    if IS_WIN:
        for exe in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
        ):
            if os.path.isfile(exe):
                try:
                    args, fresh = edge_launch_plan(url, exe, _edge_pids(), _read_edge_pid())
                    proc = subprocess.Popen(args, **NO_WINDOW)
                    if fresh:
                        # 记下精简实例的主进程号：下次判断它还在不在，在就继续复用
                        _write_edge_pid(proc.pid)
                    log(f"打开窗口（{'独立精简' if fresh else '复用现有 Edge'}）：{url}")
                    return
                except Exception:  # noqa: BLE001
                    break
    webbrowser.open(url)


def main() -> None:
    load_store()
    log(f"──── 启动 pid={os.getpid()} python={sys.version.split()[0]}"
        f" 平台={sys.platform} 清单={STORE_FILE}")

    # 已有实例在跑？直接再开一个窗口，不再起新服务
    if RUNTIME_FILE.exists():
        try:
            info = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
            old_port = int(info.get("port") or 0)
            if old_port and port_in_use(old_port):
                url = f"http://{HOST}:{old_port}/"
                print(f"{APP_NAME} 已在运行：{url}")
                log(f"已有实例在跑，只开窗口：{url}")
                open_window(url)
                return
        except Exception:  # noqa: BLE001
            pass

    port = pick_port()
    url = f"http://{HOST}:{port}/"
    log(f"监听 {url}")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_FILE.write_text(
        json.dumps({"port": port, "pid": os.getpid(), "started_at": now_iso()}),
        encoding="utf-8",
    )

    httpd = ThreadingHTTPServer((HOST, port), Handler)
    httpd.daemon_threads = True

    print("=" * 56)
    print(f"  {APP_NAME} 已启动")
    print(f"  地址：{url}")
    print(f"  数据：{STORE_FILE}")
    print("  关掉这个黑窗口即退出（或按 Ctrl+C）")
    print("=" * 56)

    # 后台预热：先把已有项目的状态探一遍，界面打开时就是热数据
    def warm():
        time.sleep(0.4)
        with _LOCK:
            recs = [dict(p) for p in _STORE["projects"]]
        if recs:
            _PROBE_CACHE.update(probe_many(recs))
            print(f"[ready] 已预检 {len(recs)} 个项目")

    threading.Thread(target=warm, daemon=True).start()
    if AUTO_OPEN:
        threading.Thread(target=lambda: (time.sleep(0.6), open_window(url)), daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n再见 🌿")
    finally:
        log("──── 退出")
        httpd.server_close()
        try:
            RUNTIME_FILE.unlink(missing_ok=True)
        except OSError:
            pass


def _fatal(msg: str) -> None:
    """
    启动失败时的最后一道门。

    打包成 --noconsole 的 exe 后，双击启动是没有任何窗口的：
    端口全占、权限不足、清单损坏，用户只会看到「什么都没发生」。
    这里用系统弹窗把原因说出来，比静默退出强得多。
    """
    log(f"启动失败：{msg}", logging.ERROR)
    try:
        if IS_WIN:
            ctypes.windll.user32.MessageBoxW(
                None, f"{msg}\n\n日志：{LOG_FILE}", f"{APP_NAME} 启动失败", 0x10)
    except Exception:  # noqa: BLE001
        pass
    print(f"[fatal] {msg}")


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        # pick_port 用 SystemExit("18800-18839 全被占用…") 表示起不来
        if isinstance(exc.code, str) and exc.code:
            _fatal(exc.code)
        raise
    except BaseException as exc:  # noqa: BLE001
        _fatal(f"{exc.__class__.__name__}: {exc}")
        raise SystemExit(1)

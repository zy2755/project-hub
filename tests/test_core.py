#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
核心函数的断言测试。

    python -m unittest discover -s tests -v
    python tests/test_core.py          # 也行

为什么只测这几个函数：
    split_remote / _parse_status_z / safe_asset_name / suggest_tag / _safe_rel
    每一个都在真实使用中踩过坑（.git 后缀被当成仓库名、` D` 被误判成已暂存、
    中文资产名被 GitHub 剥掉、草稿 tag 猜错、路径穿越）。它们靠「我记得」维持
    太脆弱了 —— 这些断言就是把踩过的坑钉死，以后改代码时手一抖就能立刻发现。

测试不碰真实数据：涉及清单的用例会把 STORE_FILE 换成临时目录。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402

WIN = sys.platform == "win32"


class RemoteTest(unittest.TestCase):
    """远程地址解析 —— 少认一种写法就会误报「远程不一致」。"""

    def test_https(self):
        self.assertEqual(server.split_remote("https://github.com/owner/repo.git"),
                         ("github.com", "owner", "repo"))

    def test_scp_style(self):
        self.assertEqual(server.split_remote("git@github.com:owner/repo.git"),
                         ("github.com", "owner", "repo"))

    def test_ssh_with_port_does_not_eat_owner(self):
        # 曾经的 bug：443 被当成用户名，owner 变成 443/a
        self.assertEqual(server.split_remote("ssh://git@ssh.github.com:443/owner/repo.git"),
                         ("github.com", "owner", "repo"))

    def test_credentials_are_ignored(self):
        self.assertEqual(server.split_remote("https://user:token@github.com/owner/repo"),
                         ("github.com", "owner", "repo"))

    def test_local_path_is_not_remote(self):
        for bad in (r"D:\git克隆\demo", "file:///D:/x", "/home/me/repo", ""):
            self.assertIsNone(server.split_remote(bad), bad)

    def test_too_short_is_none(self):
        self.assertIsNone(server.split_remote("https://github.com/onlyowner"))

    def test_ssh_github_is_normalized_host(self):
        self.assertEqual(server._norm_host("ssh.github.com"), "github.com")

    def test_slug_equal_for_same_repo(self):
        a = server.repo_slug("https://github.com/owner/repo.git")
        b = server.repo_slug("git@github.com:owner/repo")
        self.assertEqual(a, b)
        self.assertEqual(a, "github.com/owner/repo")

    def test_slug_differs_across_hosts(self):
        self.assertNotEqual(server.repo_slug("https://github.com/a/b"),
                            server.repo_slug("https://gitee.com/a/b"))

    def test_normalize_github(self):
        self.assertEqual(server.normalize_github("git@github.com:o/r.git"),
                         "https://github.com/o/r")
        self.assertEqual(server.normalize_github("https://github.com/o/r/"),
                         "https://github.com/o/r")

    def test_normalize_keeps_non_github(self):
        # 非 GitHub 的地址原样保留，不能瞎改成 github.com
        self.assertEqual(server.normalize_github("https://gitee.com/o/r"),
                         "https://gitee.com/o/r")

    def test_normalize_empty(self):
        self.assertIsNone(server.normalize_github(""))
        self.assertIsNone(server.normalize_github(None))


class StatusTest(unittest.TestCase):
    """`git status --porcelain -z` 解析 —— 两列状态最容易看反。"""

    def test_worktree_modified_is_not_staged(self):
        self.assertEqual(server._parse_status_z(" M a.txt\0"), [("M", "a.txt", False)])

    def test_staged_modified(self):
        self.assertEqual(server._parse_status_z("M  b.txt\0"), [("M", "b.txt", True)])

    def test_deleted_in_worktree_is_not_staged(self):
        # 这个坑踩过：` D` 被当成已暂存
        self.assertEqual(server._parse_status_z(" D d.txt\0"), [("D", "d.txt", False)])

    def test_untracked(self):
        self.assertEqual(server._parse_status_z("?? c.txt\0"), [("?", "c.txt", False)])

    def test_added_is_staged(self):
        self.assertEqual(server._parse_status_z("A  e.txt\0"), [("A", "e.txt", True)])

    def test_conflict(self):
        self.assertEqual(server._parse_status_z("UU f.txt\0"), [("U", "f.txt", True)])

    def test_rename_skips_old_path(self):
        # 重命名后面跟着原路径，不能让它变成一条独立记录
        got = server._parse_status_z("R  new.txt\0old.txt\0")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1], "new.txt")

    def test_chinese_path_untouched(self):
        # -z 的意义就在这里：中文原样给出，不是八进制转义
        self.assertEqual(server._parse_status_z(" M 中文 文件.txt\0"),
                         [("M", "中文 文件.txt", False)])

    def test_empty(self):
        self.assertEqual(server._parse_status_z(""), [])


class AssetNameTest(unittest.TestCase):
    """资产名必须转成 ASCII —— GitHub 上传接口会把非 ASCII 字符直接删掉。"""

    def test_pure_chinese_gets_fallback(self):
        self.assertEqual(server.safe_asset_name("预览.png"), "asset-1.png")
        self.assertEqual(server.safe_asset_name("预览.png", 3), "asset-3.png")

    def test_dash_leading_chinese(self):
        # "release-中文.zip" 转完主体是 "release"，不是 "release-"
        self.assertEqual(server.safe_asset_name("release-中文.zip"), "release.zip")

    def test_space_and_chinese(self):
        self.assertEqual(server.safe_asset_name("中文 space 混合.png"), "space.png")

    def test_ascii_untouched(self):
        self.assertEqual(server.safe_asset_name("app-1.0.exe"), "app-1.0.exe")

    def test_pure_chinese_uses_repo_tag_hint(self):
        # 发布时传的 fallback = 仓库名-tag，比 asset-1.exe 一眼看得出来历
        self.assertEqual(server.safe_asset_name("抽帧小工具.exe", 1, "chouzhen-v1.1.4"),
                         "chouzhen-v1.1.4.exe")
        self.assertEqual(server.safe_asset_name("预览.png", 2, "我的仓库-v1.0.0"), "v1.0.0.png")

    def test_ascii_name_ignores_hint(self):
        self.assertEqual(server.safe_asset_name("app-1.0.exe", 1, "repo-v1"), "app-1.0.exe")

    def test_all_symbols(self):
        self.assertEqual(server.safe_asset_name("!!!.tar.gz"), "tar.gz")

    def test_result_is_ascii(self):
        for raw in ("项目打包.zip", "v1.0 中文.exe", "预览.png"):
            name = server.safe_asset_name(raw)
            self.assertTrue(name.isascii(), f"{raw} → {name} 里还有非 ASCII")


class TagTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(server.suggest_tag([]), "v1.0.0")

    def test_bump_patch(self):
        self.assertEqual(server.suggest_tag(["v1.2.3"]), "v1.2.4")

    def test_picks_highest(self):
        self.assertEqual(server.suggest_tag(["v1.2.3", "v2.0.0", "beta"]), "v2.0.1")

    def test_without_v_prefix(self):
        self.assertEqual(server.suggest_tag(["1.0.0", "v1.0.9"]), "v1.0.10")


class SafeRelTest(unittest.TestCase):
    """这个路径最后会拼成磁盘路径去读文件，必须挡穿越。"""

    def test_normal(self):
        self.assertEqual(server._safe_rel("src/a.py"), "src/a.py")

    def test_backslash_normalized(self):
        self.assertEqual(server._safe_rel(r"src\a.py"), "src/a.py")

    def test_rejects_traversal(self):
        for bad in ("../x", "a/../../secret.txt", "..\\..\\Windows\\win.ini"):
            self.assertIsNone(server._safe_rel(bad), bad)

    def test_rejects_absolute(self):
        for bad in ("/etc/passwd", "C:/Windows/win.ini", r"C:\Windows\win.ini"):
            self.assertIsNone(server._safe_rel(bad), bad)

    def test_rejects_empty(self):
        for bad in ("", ".", "./"):
            self.assertIsNone(server._safe_rel(bad), bad)


class ErrorMapTest(unittest.TestCase):
    def test_gh_release_not_found_does_not_say_repo_missing(self):
        msg = server._gh_error("release not found")
        self.assertIn("版本号", msg)
        self.assertNotIn("仓库", msg)

    def test_gh_repo_not_found(self):
        self.assertIn("仓库", server._gh_error("HTTP 404: Not Found"))

    def test_gh_not_logged_in(self):
        self.assertIn("gh auth login", server._gh_error("HTTP 401: Bad credentials"))

    def test_gh_unknown_passthrough(self):
        self.assertEqual(server._gh_error("something weird"), "something weird")

    def test_git_auth_hint(self):
        msg = server._friendly_git_error("fatal: could not read Username for 'https://github.com'")
        self.assertIn("凭据", msg)

    def test_git_network_hint(self):
        self.assertIn("连不上", server._friendly_git_error("fatal: unable to access: connection timed out"))

    def test_git_handshake_hint(self):
        # 代理 TLS 握手失败：要翻成人话并给出「换节点/重启代理」的动作
        raw = ("fatal: unable to access 'https://github.com/zy2755/zy2755.git': "
               "schannel: failed to receive handshake, SSL/TLS connection failed")
        msg = server._friendly_git_error(raw)
        self.assertIn("握手", msg)
        self.assertIn("节点", msg)
        self.assertNotIn("schannel", msg)

    def test_git_openssl_handshake_hint(self):
        msg = server._friendly_git_error("error: openssl_connect: failed SSL handshake")
        self.assertIn("握手", msg)

    def test_git_empty_reply_hint(self):
        self.assertIn("代理", server._friendly_git_error("error: Empty reply from server"))

    def test_git_env_drops_inherited_proxy_when_config_exists(self):
        # gitconfig 配了代理时，父进程带来的临时代理环境变量不能盖过它
        from unittest import mock
        fake = dict(os.environ, HTTPS_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9")
        with mock.patch.dict(os.environ, fake, clear=True), \
             mock.patch.object(server, "_git_has_proxy_config", return_value=True):
            env = server._git_env()
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("http_proxy", env)

    def test_git_env_keeps_env_proxy_without_config(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7890"}, clear=True), \
             mock.patch.object(server, "_git_has_proxy_config", return_value=False):
            env = server._git_env()
        self.assertEqual(env.get("HTTPS_PROXY"), "http://127.0.0.1:7890")

    def test_git_nothing_to_commit(self):
        self.assertIn("没有可提交", server._friendly_git_error("nothing to commit, working tree clean"))

    def test_tail_joins_lines(self):
        # toast 是单行的，多行错误要拼成一句
        self.assertEqual(server._tail("a\n\nb\nc\n", 2), "b c")


@unittest.skipUnless(WIN, "路径推断按 Windows 盘符语义写，只在 Windows 上有意义")
class PathRepairTest(unittest.TestCase):
    """批量修路径：旧根 → 新根。"""

    def test_common_root_votes_for_majority(self):
        # 跨盘时「取公共前缀」会返回空，投票才能选出项目真正待的地方
        got = server._common_root([
            r"D:\git克隆\proj-a", r"D:\git克隆\proj-b", r"C:\elsewhere\x",
        ])
        self.assertEqual(got, r"D:\git克隆")

    def test_common_root_single_path_steps_up(self):
        self.assertEqual(server._common_root([r"D:\a\b"]), r"D:\a")

    def test_common_root_nested(self):
        self.assertEqual(server._common_root([r"D:\a", r"D:\a\b\c"]), r"D:\a")

    def test_rebase(self):
        self.assertEqual(server._rebase(r"D:\git克隆\a\b", r"D:\git克隆", r"E:\code"),
                         r"E:\code\a\b")

    def test_rebase_case_insensitive(self):
        self.assertEqual(server._rebase(r"d:\GIT克隆\a", r"D:\git克隆", r"E:\x"),
                         r"E:\x\a")

    def test_rebase_outside_root(self):
        self.assertEqual(server._rebase(r"E:\other\a", r"D:\git克隆", r"F:\x"), "")

    def test_rebase_equal_path(self):
        self.assertEqual(server._rebase(r"D:\a", r"D:\a", r"E:\b"), r"E:\b")

    def test_under(self):
        self.assertTrue(server._under(r"D:\a\b", r"D:\a"))
        self.assertTrue(server._under(r"D:\a", r"D:\a"))
        self.assertFalse(server._under(r"D:\ab", r"D:\a"))       # 前缀相似但不是子目录
        self.assertFalse(server._under(r"E:\a\b", r"D:\a"))

    # ── 用临时目录跑完整流程 ──

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hubtest-"))
        self._old_store = server._STORE
        self._old_file = server.STORE_FILE
        self._old_data = server.DATA_DIR
        server.DATA_DIR = self.tmp / "data"
        server.STORE_FILE = server.DATA_DIR / "projects.json"

        self.old_root = self.tmp / "old"
        self.new_root = self.tmp / "new"
        (self.new_root / "proj-a").mkdir(parents=True)   # 新位置真实存在
        (self.new_root / "proj-c").mkdir()

        server._STORE = {
            "version": 1, "scan_roots": [], "settings": {},
            "projects": [
                {"id": "aaaa", "name": "能修的", "path": str(self.old_root / "proj-a")},
                {"id": "bbbb", "name": "没有的", "path": str(self.old_root / "proj-b")},
                {"id": "cccc", "name": "原名对上", "path": str(self.tmp / "磁盘换了" / "proj-c")},
            ],
        }

    def tearDown(self):
        server._STORE = self._old_store
        server.STORE_FILE = self._old_file
        server.DATA_DIR = self._old_data
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plan_marks_states(self):
        plan = server.path_repair_plan(str(self.old_root), str(self.new_root))
        by_id = {x["id"]: x for x in plan["items"]}
        self.assertEqual(plan["missing"], 3)
        self.assertEqual(by_id["aaaa"]["state"], "ok")
        self.assertEqual(by_id["bbbb"]["state"], "gone")
        # 不在旧根下，但新根里有同名文件夹 —— 靠名字对上
        self.assertEqual(by_id["cccc"]["state"], "ok")
        self.assertTrue(by_id["cccc"]["new_path"].endswith("proj-c"))

    def test_plan_without_new_root_waits(self):
        plan = server.path_repair_plan(str(self.old_root), "")
        self.assertTrue(all(x["state"] == "wait" for x in plan["items"]))

    def test_apply_moves_only_valid(self):
        plan = server.path_repair_plan(str(self.old_root), str(self.new_root))
        target = next(x for x in plan["items"] if x["id"] == "aaaa")
        res = server.path_repair_apply([{"id": "aaaa", "path": target["new_path"]}])
        self.assertEqual(len(res["done"]), 1)
        rec = server.find_project("aaaa")
        self.assertEqual(rec["path"], str(self.new_root / "proj-a"))
        self.assertTrue(server.STORE_FILE.exists(), "改完要落盘")

    def test_apply_rejects_empty_path(self):
        # 空串在 Windows 上 normpath 成 "."，而 "." 真的存在 —— 必须挡掉
        res = server.path_repair_apply([{"id": "aaaa", "path": ""}])
        self.assertEqual(len(res["done"]), 0)
        self.assertEqual(server.find_project("aaaa")["path"], str(self.old_root / "proj-a"))

    def test_apply_rejects_relative_path(self):
        res = server.path_repair_apply([{"id": "aaaa", "path": "some/relative"}])
        self.assertEqual(len(res["done"]), 0)

    def test_apply_rejects_missing_dir(self):
        res = server.path_repair_apply([{"id": "aaaa", "path": str(self.tmp / "不存在")}])
        self.assertEqual(len(res["done"]), 0)
        self.assertIn("文件夹不存在", res["skipped"][0]["why"])

    def test_apply_unknown_id(self):
        res = server.path_repair_apply([{"id": "zzzz", "path": str(self.new_root)}])
        self.assertEqual(len(res["done"]), 0)


class FindLocalCloneTest(unittest.TestCase):
    """按链接反查本地 —— 两轮：已登记的 + 扫描根里没登记的。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ph-find-"))
        self._old_store = server._STORE
        self._old_dir = server.DATA_DIR
        self._old_file = server.STORE_FILE
        server.DATA_DIR = self.tmp
        server.STORE_FILE = self.tmp / "projects.json"

        # 磁盘上一个「克隆了但没登记」的仓库
        self.clone = self.tmp / "root" / "loose-clone"
        (self.clone / ".git").mkdir(parents=True)
        (self.clone / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = git@github.com:zy2755/loose-repo.git\n',
            encoding="utf-8")
        self.root = self.tmp / "root"

        # 另一处：已登记的项目
        self.reg = self.tmp / "reg" / "known"
        (self.reg / ".git").mkdir(parents=True)
        server._STORE = {
            "version": 1, "scan_roots": [str(self.root)], "settings": {},
            "projects": [{
                "id": "abc123", "name": "已登记的",
                "path": str(self.reg),
                "github": "https://github.com/zy2755/known-repo",
            }],
        }

    def tearDown(self):
        server._STORE = self._old_store
        server.DATA_DIR = self._old_dir
        server.STORE_FILE = self._old_file

    def test_registered_hit(self):
        r = server.find_local_clones("https://github.com/zy2755/known-repo")
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["hits"]), 1)
        self.assertTrue(r["hits"][0]["registered"])
        self.assertEqual(r["hits"][0]["id"], "abc123")

    def test_unregistered_found_by_scanning(self):
        r = server.find_local_clones("https://github.com/zy2755/loose-repo")
        self.assertEqual(len(r["hits"]), 1)
        h = r["hits"][0]
        self.assertFalse(h["registered"])
        self.assertEqual(Path(h["path"]), self.clone)

    def test_registered_beats_scanning(self):
        # 两个都命中时，登记过的必须排前面
        server._STORE["projects"].append({
            "id": "def456", "name": "同一个", "path": str(self.clone),
            "github": "https://github.com/zy2755/loose-repo",
        })
        r = server.find_local_clones("https://github.com/zy2755/loose-repo")
        self.assertTrue(r["hits"][0]["registered"])
        self.assertEqual(len(r["hits"]), 1, "同一个路径不该出现两次")

    def test_matched_by_git_config_when_field_empty(self):
        # 记录里 github 字段空着，但本地 .git/config 指向这个仓库 —— 也该认出来
        (self.reg / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = https://github.com/zy2755/known-repo.git\n',
            encoding="utf-8")
        server._STORE["projects"][0]["github"] = ""
        r = server.find_local_clones("git@github.com:zy2755/known-repo.git")
        self.assertEqual(len(r["hits"]), 1)
        self.assertIn(".git/config", r["hits"][0]["why"])

    def test_shallow_only_skips_roots(self):
        r = server.find_local_clones("https://github.com/zy2755/loose-repo", deep=False)
        self.assertEqual(r["hits"], [])
        self.assertEqual(r["scanned"], 0)

    def test_extra_roots(self):
        # 扫描根之外临时指定一个目录，也能捞到
        other = self.tmp / "other" / "deep-clone"
        (other / ".git").mkdir(parents=True)
        (other / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = https://github.com/zy2755/deep-repo\n',
            encoding="utf-8")
        r = server.find_local_clones("https://github.com/zy2755/deep-repo",
                                     extra_roots=[str(self.tmp / "other")])
        self.assertEqual(len(r["hits"]), 1)
        self.assertIn(str(self.tmp / "other"), r["roots"])

    def test_bad_url_rejected(self):
        for bad in ["", "随便写点什么", r"D:\git克隆\xxx", "https://github.com/onlyowner"]:
            r = server.find_local_clones(bad)
            self.assertFalse(r["ok"], f"{bad!r} 不该被当成仓库地址")

    def test_no_hit_is_ok(self):
        r = server.find_local_clones("https://github.com/zy2755/nothing-here")
        self.assertTrue(r["ok"])
        self.assertEqual(r["hits"], [])

    def test_case_insensitive(self):
        r = server.find_local_clones("https://github.com/ZY2755/Loose-Repo")
        self.assertEqual(r["slug"], "github.com/zy2755/loose-repo")
        self.assertEqual(len(r["hits"]), 1)


class WriteAccessTest(unittest.TestCase):
    """
    多账号预检：宁可放过，不可错拦。

    这里钉死的是一条原则 —— **查不出权限时必须放行**。预检是提前提醒，
    不是给正常推送砌墙；要是因为没网就把人挡在门外，那比 403 还烦。
    """

    def setUp(self):
        self._acc, self._bin = server._gh_account, server._gh_bin
        self._run = server._gh_run
        server._PERM_CACHE.clear()

    def tearDown(self):
        server._gh_account, server._gh_bin = self._acc, self._bin
        server._gh_run = self._run
        server._PERM_CACHE.clear()

    def test_empty_slug_passes(self):
        r = server.check_write_access("")
        self.assertFalse(r["block"])
        self.assertFalse(r["known"])

    def test_own_repo_short_circuits(self):
        """自己名下的仓库直接放行，连 API 都不该打（这里根本没网，也得 True）。"""
        server._gh_account = lambda: "zy2755"
        server._gh_bin = lambda: ""          # 就算找不到 gh，也不该影响自己仓库
        r = server.check_write_access("zy2755/anything")
        self.assertFalse(r["block"])
        self.assertTrue(r["known"])

    def test_owner_case_insensitive(self):
        server._gh_account = lambda: "Zy2755"
        server._gh_bin = lambda: ""
        r = server.check_write_access("zy2755/whatever")
        self.assertFalse(r["block"])
        self.assertTrue(r["known"])

    def test_no_gh_passes(self):
        """没装 gh 就查不了权限 —— 放行，让 git push 自己去报错。"""
        server._gh_account = lambda: "someoneelse"
        server._gh_bin = lambda: ""
        r = server.check_write_access("other/repo")
        self.assertFalse(r["block"])
        self.assertFalse(r["known"])

    def test_unknown_login_passes(self):
        """读不出当前账号时也不能拦。"""
        server._gh_account = lambda: ""
        server._gh_bin = lambda: ""
        r = server.check_write_access("other/repo")
        self.assertFalse(r["block"])

    def test_network_error_passes(self):
        """API 抽风（不是 404）时放行，别把网络问题当成没权限。"""
        server._gh_account = lambda: "someoneelse"
        server._gh_bin = lambda: "gh"
        server._gh_run = lambda *a, **k: (1, "", "dial tcp: lookup api.github.com: no such host")
        r = server.check_write_access("other/repo")
        self.assertFalse(r["block"])
        self.assertFalse(r["known"])

    def test_readonly_blocks(self):
        """明确读到 push=false 才拦，并且把归属说清楚。"""
        server._gh_account = lambda: "someoneelse"
        server._gh_bin = lambda: "gh"
        # owner 必须是「别人的」才走得到 API —— 跟自己同名会被短路放行
        server._gh_run = lambda *a, **k: (0, "false\tacme", "")
        r = server.check_write_access("acme/repo")
        self.assertTrue(r["block"])
        self.assertTrue(r["known"])
        self.assertIn("只读权限", r["error"])
        self.assertIn("acme", r["error"])

    def test_writable_passes(self):
        server._gh_account = lambda: "someoneelse"
        server._gh_bin = lambda: "gh"
        server._gh_run = lambda *a, **k: (0, "true\tacme", "")
        r = server.check_write_access("acme/repo")
        self.assertFalse(r["block"])
        self.assertTrue(r["known"])
        self.assertEqual(r["owner"], "acme")

    def test_notfound_blocks(self):
        """404 要说清楚是「找不到」还是「没被授权」，这两种用户都得知道。"""
        server._gh_account = lambda: "someoneelse"
        server._gh_bin = lambda: "gh"
        server._gh_run = lambda *a, **k: (1, "", "gh: Not Found (HTTP 404)")
        r = server.check_write_access("private/repo")
        self.assertTrue(r["block"])
        self.assertIn("没有访问权限", r["error"])


class TestRepoVisibility(unittest.TestCase):
    """
    公开/私有标记。

    这块只有一个绝对不能错的点：**不能把私有标成公开**（反过来也别）。
    所以查不到时一律不标 —— 少一个标签没人吃亏，标错了可能有人把还没打算
    公开的代码当众推出去。下面几条就是钉这个。
    """

    def setUp(self):
        self._bin, self._run = server._gh_bin, server._gh_run
        self._vis = dict(server._VIS_CACHE)
        server._VIS_CACHE.clear()
        server._gh_bin = lambda: "gh"

    def tearDown(self):
        server._gh_bin, server._gh_run = self._bin, self._run
        server._VIS_CACHE.clear()
        server._VIS_CACHE.update(self._vis)

    def test_parses_graphql(self):
        """一条 GraphQL 查多个仓库，私有/公开各归各位；null 表示查不到。"""
        server._gh_run = lambda *a, **k: (0, json.dumps({"data": {
            "r0": {"isPrivate": True}, "r1": {"isPrivate": False}, "r2": None}}), "")
        r = server.repo_visibility([
            "https://github.com/Acme/Secret.git",
            "git@github.com:acme/open.git",
            "https://github.com/acme/gone",
        ])
        self.assertIs(r["github.com/acme/secret"]["private"], True)
        self.assertIs(r["github.com/acme/open"]["private"], False)
        self.assertNotIn("github.com/acme/gone", r)

    def test_skips_non_github(self):
        """Gitee / 本地路径不归 gh 管，不该为它们发一次请求。"""
        calls = []

        def fake(*a, **k):
            calls.append(a)
            return 0, "{}", ""

        server._gh_run = fake
        r = server.repo_visibility(["https://gitee.com/a/b.git", "D:/local/repo"])
        self.assertEqual(r, {})
        self.assertEqual(calls, [])

    def test_cache_hit_skips_api(self):
        """十分钟内重复问同一个库，第二次不该再打 API。"""
        server._gh_run = lambda *a, **k: (
            0, json.dumps({"data": {"r0": {"isPrivate": False}}}), "")
        server.repo_visibility(["https://github.com/a/b"])

        def boom(*a, **k):
            raise AssertionError("缓存命中却还是打了 API")

        server._gh_run = boom
        r = server.repo_visibility(["https://github.com/a/b"])
        self.assertIs(r["github.com/a/b"]["private"], False)

    def test_force_bypasses_cache(self):
        """刚改完仓库归属要能立刻看到变化，force 得真的绕过缓存。"""
        server._gh_run = lambda *a, **k: (
            0, json.dumps({"data": {"r0": {"isPrivate": True}}}), "")
        server.repo_visibility(["https://github.com/a/b"])
        server._gh_run = lambda *a, **k: (
            0, json.dumps({"data": {"r0": {"isPrivate": False}}}), "")
        r = server.repo_visibility(["https://github.com/a/b"], force=True)
        self.assertIs(r["github.com/a/b"]["private"], False)

    def test_bad_response_is_silent(self):
        """API 抽风返回乱七八糟的内容：不崩、不标错。"""
        server._gh_run = lambda *a, **k: (0, "not json at all", "")
        self.assertEqual(server.repo_visibility(["https://github.com/a/b"]), {})

    def test_gh_failure_is_silent(self):
        """没登录 / 没网：什么都不标，别让卡片弹错误。"""
        server._gh_run = lambda *a, **k: (1, "", "gh: auth required")
        self.assertEqual(server.repo_visibility(["https://github.com/a/b"]), {})


class TestDataSafety(unittest.TestCase):
    """
    清单的导出 / 导入 / 备份恢复。

    这堆函数错了不是「界面难看」，是「项目全没了」—— 所以去重、上限、回滚
    每一条都单独钉一遍。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ph-data-"))
        self._old = (server._STORE, server.DATA_DIR, server.STORE_FILE,
                     server.BACKUP_DIR, server.BACKUP_KEEP)
        server.DATA_DIR = self.tmp
        server.STORE_FILE = self.tmp / "projects.json"
        server.BACKUP_DIR = self.tmp / "backups"
        server._STORE = {"version": 1, "projects": [], "scan_roots": [], "settings": {}}

    def tearDown(self):
        (server._STORE, server.DATA_DIR, server.STORE_FILE,
         server.BACKUP_DIR, server.BACKUP_KEEP) = self._old

    def seed(self, *names):
        for n in names:
            server._STORE["projects"].append({
                "id": n, "name": n, "path": str(self.tmp / n), "github": "",
                "tags": [], "language": "", "description": "",
                "favorite": False, "created_at": server.now_iso(), "last_opened": None,
            })

    def test_export_then_import_merges(self):
        """导出的东西要能原样导回来，而且不夹带内部 id。"""
        self.seed("a", "b")
        snap = server.export_payload()
        self.assertEqual(len(snap["projects"]), 2)
        self.assertNotIn("id", snap["projects"][0])   # id 是本机的，换机器没意义

        server._STORE["projects"] = []
        r = server.import_projects(snap)
        self.assertTrue(r["ok"])
        self.assertEqual(r["added"], 2)
        self.assertEqual(len(server._STORE["projects"]), 2)

    def test_import_dedups_by_path(self):
        """同一份导两次不能变成四份 —— 按本地路径判重。"""
        self.seed("a")
        snap = server.export_payload()
        r = server.import_projects(snap)
        self.assertEqual(r["added"], 0)
        self.assertEqual(r["skipped"], 1)
        self.assertEqual(len(server._STORE["projects"]), 1)

    def test_import_rejects_garbage(self):
        """不是本软件导出的 JSON：直接拒绝，别把清单改坏。"""
        r = server.import_projects({"foo": 1})
        self.assertFalse(r["ok"])
        self.assertTrue(r["error"])

    def test_upsert_without_save_defers_write(self):
        """save=False 时不落盘，留给批量导入最后存一次。

        扫描导入一次能进十几个项目，逐个 save_store() 会连写十几份备份快照，
        backups/ 里三十份全是同一份清单 —— 有用的是「导入前那一份」。
        """
        server.upsert_project({"path": str(self.tmp / "r1"), "name": "r1"}, save=False)
        server.upsert_project({"path": str(self.tmp / "r2"), "name": "r2"}, save=False)
        self.assertEqual(len(server._STORE["projects"]), 2)
        self.assertFalse(server.STORE_FILE.exists(), "save=False 不该碰磁盘")
        self.assertEqual(server.list_backups(), [])

        server.save_store()                      # 调用方收尾时一次性写
        self.assertTrue(server.STORE_FILE.exists())

    def test_save_creates_backup(self):
        """第二次保存时，磁盘上那一版应该被留底。"""
        self.seed("a")
        server.save_store()                       # 首次：没东西可备份
        self.assertEqual(server.list_backups(), [])

        self.seed("b")
        server.save_store()
        items = server.list_backups()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["projects"], 1)  # 备份的是保存前那一版

    def test_no_backup_when_disabled(self):
        """只更新 last_opened 这种写盘不该产生备份，否则三十份全是噪音。"""
        self.seed("a")
        server.save_store()
        self.seed("b")
        server.save_store(backup=False)
        self.assertEqual(server.list_backups(), [])

    def test_backup_keeps_limit(self):
        """超过上限要淘汰最老的，不然一年后能攒出几千个文件。"""
        server.BACKUP_KEEP = 3
        self.seed("a")
        server.save_store()
        for i in range(6):
            self.seed(f"x{i}")
            server.save_store()
        self.assertEqual(len(server.list_backups()), 3)

    def test_restore_rolls_back(self):
        """恢复一份旧备份，项目数要回到当时的样子。"""
        self.seed("a", "b")
        server.save_store()
        name = server._backup_now()
        self.assertTrue(name)

        server._STORE["projects"] = [p for p in server._STORE["projects"] if p["name"] != "b"]
        server.save_store()
        self.assertEqual(len(server._STORE["projects"]), 1)

        r = server.restore_backup(name)
        self.assertTrue(r["ok"])
        self.assertEqual(len(server._STORE["projects"]), 2)

    def test_restore_rejects_path_traversal(self):
        """文件名只认自己那套格式，别让它顺着 name 翻到别的目录去。"""
        r = server.restore_backup("../../../etc/passwd")
        self.assertFalse(r["ok"])

    def test_restore_missing_file(self):
        r = server.restore_backup("projects-20200101-000000-00.json")
        self.assertFalse(r["ok"])
        self.assertIn("找不到", r["error"])


class TestGitOutgoing(unittest.TestCase):
    """
    推送预览：git_outgoing 只读本地 git，把「本地领先远程」的提交列出来。
    这是「推之前先看一眼」的数据源 —— 列错了，用户就会照着错的信息盲推。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ph-out-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self._run("init", "-q", "-b", "main")
        (self.work / "a.txt").write_text("hello\n", encoding="utf-8")
        self._run("add", ".")
        self._run("commit", "-q", "-m", "第一次提交")

        # 本地 bare 当远程，全程不过网络，测试才不会被代理/账号拖慢
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)],
                       check=True, capture_output=True, timeout=60, **self._kw)
        self._run("remote", "add", "origin", str(self.remote))
        self._run("push", "-q", "-u", "origin", "main")

        # 再走一个提交，让本地「领先远程 1 个」
        (self.work / "b.txt").write_text("第二版\n", encoding="utf-8")
        self._run("add", ".")
        self._run("commit", "-q", "-m", "加了 b.txt")

    @property
    def _kw(self):
        return {"creationflags": 0x08000000} if WIN else {}

    def _run(self, *args):
        subprocess.run(
            ["git", "-C", str(self.work),
             "-c", "commit.gpgsign=false",
             "-c", "user.name=测试", "-c", "user.email=t@example.com", *args],
            check=True, capture_output=True, timeout=60, **self._kw)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rec(self):
        return {"id": "out1", "name": "预览测试", "path": str(self.work), "github": ""}

    def test_lists_ahead_commits(self):
        d = server.git_outgoing(self._rec())
        self.assertTrue(d["ok"], d.get("error"))
        self.assertEqual(d["branch"], "main")
        self.assertEqual(d["upstream"], "origin/main")
        self.assertEqual(d["count"], 1)
        self.assertEqual(len(d["commits"]), 1)
        c = d["commits"][0]
        self.assertEqual(c["subject"], "加了 b.txt")
        self.assertTrue(c["hash"])
        self.assertEqual(c["author"], "测试")
        self.assertTrue(c["when"])
        self.assertGreaterEqual(d["stat"]["files"], 1)
        self.assertFalse(d["no_upstream"])
        self.assertFalse(d["truncated"])

    def test_missing_path_reports_error(self):
        d = server.git_outgoing({"id": "zz", "path": str(self.tmp / "nope")})
        self.assertFalse(d["ok"])
        self.assertEqual(d["error"], "本地路径不存在")

    def test_not_a_repo_reports_error(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        d = server.git_outgoing({"id": "zz", "path": str(plain)})
        self.assertFalse(d["ok"])
        self.assertEqual(d["error"], "这个目录还不是 Git 仓库")

    def test_no_upstream_lists_whole_branch(self):
        """首次推送：没有上游时把整条分支列出来，前端据此提示「将新建远程分支」。"""
        self._run("remote", "remove", "origin")
        d = server.git_outgoing(self._rec())
        self.assertTrue(d["ok"], d.get("error"))
        self.assertTrue(d["no_upstream"])
        self.assertIsNone(d["upstream"])
        self.assertEqual(d["count"], 2)
        self.assertEqual(len(d["commits"]), 2)

    def test_reports_commits_waiting_on_remote(self):
        """远程有本地没拉的提交时要给出 behind 数，前端据此提醒先拉取、别白推。"""
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(self.remote), str(other)],
                       check=True, capture_output=True, timeout=60, **self._kw)
        (other / "remote-only.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(other), "add", "."],
                       check=True, capture_output=True, timeout=60, **self._kw)
        subprocess.run(["git", "-C", str(other),
                        "-c", "user.name=别人", "-c", "user.email=o@example.com",
                        "commit", "-q", "-m", "远程新提交"],
                       check=True, capture_output=True, timeout=60, **self._kw)
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"],
                       check=True, capture_output=True, timeout=60, **self._kw)
        self._run("fetch", "-q", "origin")

        d = server.git_outgoing(self._rec())
        self.assertTrue(d["ok"], d.get("error"))
        self.assertEqual(d["count"], 1)     # 本地领先 1
        self.assertEqual(d["behind"], 1)    # 远程也领先 1，直接推会被拒


class TestHttpGetRoutes(unittest.TestCase):
    """
    真起一个 HTTP 服务，用 GET 打一遍接口。

    纯函数测试盖不住「路由注册到了错误的方法里」这类错：
    `/api/projects/<id>/probe` 曾经只写在 do_POST 里，而前端一直用 GET，
    于是每次都吃 404 —— 偏偏探测失败是被静默吞掉的，界面上只表现为
    「推送成功了，卡片还挂着待推送」。这种 bug 只有真发一次请求才能发现。
    """

    @classmethod
    def setUpClass(cls):
        import http.client
        import random
        import threading
        from http.server import ThreadingHTTPServer

        cls._http = http.client
        cls._old_store = server._STORE
        cls.tmp = Path(tempfile.mkdtemp(prefix="ph-http-"))
        server._STORE = {
            "version": 1,
            "projects": [{
                "id": "abc123", "name": "假项目", "path": str(cls.tmp / "nope"),
                "github": "", "tags": [], "language": "", "description": "",
                "favorite": False, "created_at": server.now_iso(), "last_opened": None,
            }],
            "scan_roots": [], "settings": {},
        }

        # 端口从 20000 往上试：这台机器的动态端口范围是 1024–15000，
        # 落在里面的端口可能已经被出站连接占作源端口，绑不上（WinError 10013）
        cls.httpd = None
        for _ in range(10):
            port = random.randint(20000, 40000)
            try:
                cls.httpd = ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
                break
            except OSError:
                continue
        if cls.httpd is None:
            raise unittest.SkipTest("没找到能绑的端口")
        cls.port = cls.httpd.server_address[1]
        cls.httpd.RequestHandlerClass.log_message = lambda *a, **k: None  # 别刷屏
        cls.th = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server._STORE = cls._old_store

    def get(self, path):
        conn = self._http.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", path)          # 直连，绕开环境变量里的代理
            r = conn.getresponse()
            return r.status, json.loads(r.read().decode("utf-8"))
        finally:
            conn.close()

    def test_probe_route_accepts_get(self):
        """前端用的就是 GET，这条必须通。"""
        code, body = self.get("/api/projects/abc123/probe")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("ahead", body["data"])
        self.assertEqual(body["data"]["ahead"], 0)

    def test_outgoing_route_accepts_get(self):
        """推送预览接口：前端也用 GET，路由必须注册在 GET 分支里。"""
        code, body = self.get("/api/projects/abc123/outgoing")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["data"]["ok"])      # 路径不存在，函数自己带了 error
        self.assertEqual(body["data"]["error"], "本地路径不存在")

    def test_probe_unknown_project_is_404(self):
        code, body = self.get("/api/projects/ffffff/probe")
        self.assertEqual(code, 404)
        self.assertFalse(body["ok"])

    def test_state_route_works(self):
        code, body = self.get("/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(len(body["data"]["projects"]), 1)


class EdgeLaunchPlanTest(unittest.TestCase):
    """edge_launch_plan：已开 Edge 就挂过去，没开才用独立精简配置冷启动。"""

    URL = "http://127.0.0.1:18800/"
    EXE = r"C:\x\msedge.exe"

    def plan(self, pids, lean=0):
        return server.edge_launch_plan(self.URL, self.EXE, pids, lean)

    def test_user_edge_running_attaches_without_profile(self):
        args, fresh = self.plan([100, 200])
        self.assertFalse(fresh)
        self.assertFalse(any(a.startswith("--user-data-dir=") for a in args))
        self.assertIn(f"--app={self.URL}", args)

    def test_cold_start_uses_lean_profile(self):
        args, fresh = self.plan([])
        self.assertTrue(fresh)
        self.assertIn(f"--user-data-dir={server.EDGE_PROFILE_DIR}", args)
        self.assertIn("--disable-component-extensions-with-background-pages", args)
        self.assertIn("--disable-background-mode", args)

    def test_own_lean_window_reused(self):
        args, fresh = self.plan([300, 400], lean=300)
        self.assertFalse(fresh)
        self.assertIn(f"--user-data-dir={server.EDGE_PROFILE_DIR}", args)

    def test_stale_lean_pid_with_user_edge_attaches(self):
        args, fresh = self.plan([500], lean=300)
        self.assertFalse(fresh)
        self.assertFalse(any(a.startswith("--user-data-dir=") for a in args))

    def test_parse_tasklist_csv(self):
        txt = ('"msedge.exe","120","Console","1","50,000 K"\n'
               '"msedge.exe","330","Console","1","88,000 K"\n')
        self.assertEqual(server._parse_edge_pids(txt), [120, 330])

    def test_parse_no_match(self):
        self.assertEqual(server._parse_edge_pids("信息: 没有运行的任务匹配指定标准。"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

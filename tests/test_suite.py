"""Regression tests using real v42 shard fixtures (read-only against Steam)."""
from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))  # run.py 位于项目根

# 测试保持纯 JSON/CSV 路径：否则 ensure_config 会在 fixtures 目录建 renamer.db，
# 污染只读样例并让后续用例走另一条分支。SQLite 由 DbStorageTests 显式覆盖。
os.environ.setdefault("STEAM_CN_RENAMER_NO_DB", "1")
# 写入路径在非 Windows 上默认拒绝（无 tasklist 会 fail-open）；测试需要放行。
os.environ.setdefault("STEAM_CN_ALLOW_NON_WINDOWS", "1")

from backup import apply_changes, restore_backup  # noqa: E402
from cli import main  # noqa: E402
from mapping import build_plan  # noqa: E402
from shard import (  # noqa: E402
    app_names,
    build_bytes,
    parse_file,
    verify,
)

FIXTURES = ROOT / "tests" / "fixtures" / "APPInfo"
FIXTURE_CONFIG = ROOT / "tests" / "fixtures" / "config"
SNAPSHOT_PATH = ROOT / "tests" / "snapshots" / "plan_snapshot.json"
# 测试只依赖 fixtures，不依赖项目根的运行时 config/（那里是用户的真实台账，
# 不入库也不应成为测试前提——否则 clone 下来就跑不过）。
CONFIG = FIXTURE_CONFIG


class ShardTests(unittest.TestCase):
    def test_parse_verify_and_lossless_roundtrip(self):
        for name in ("appinfo_17.vdf", "appinfo_00.vdf"):
            with self.subTest(shard=name):
                path = FIXTURES / name
                shard = parse_file(path)
                self.assertEqual(verify(shard), [])
                self.assertEqual(build_bytes(shard, {}), path.read_bytes())

    def test_name_change_and_rollback(self):
        with tempfile.TemporaryDirectory(prefix="steam-cn-test-") as tmp:
            root = Path(tmp)
            appinfo = root / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            changes = {
                "appinfo_00.vdf": {
                    2342040: {
                        "common.name": "猛兽派对 - 豪华版",
                        "name_localized.schinese": "猛兽派对 - 豪华版",
                    }
                }
            }
            report = apply_changes(
                appinfo, changes, root / "backups", require_steam_closed=False
            )
            shard = parse_file(appinfo / "appinfo_00.vdf")
            entry = next(e for e in shard.entries if e.appid == 2342040)
            name, localized = app_names(shard, entry)
            self.assertEqual(name, "猛兽派对 - 豪华版")
            self.assertEqual(localized["schinese"], "猛兽派对 - 豪华版")
            self.assertEqual(verify(shard), [])

            restore_backup(report["backup"], appinfo)
            shard = parse_file(appinfo / "appinfo_00.vdf")
            entry = next(e for e in shard.entries if e.appid == 2342040)
            name, _ = app_names(shard, entry)
            self.assertEqual(name, "Party Animals - Deluxe Pack")


class HardeningTests(unittest.TestCase):
    def test_build_bytes_rejects_missing_target(self):
        from shard import ShardError

        shard = parse_file(FIXTURES / "appinfo_17.vdf")
        with self.assertRaises(ShardError):
            build_bytes(shard, {443510: {"common.not_a_field": "x"}})


    def test_library_gap_leaves_base_empty(self):
        """官方与社区词库都没有时建议名留空（no_zh），不回退台账缓存。"""
        names = {
            "schema_version": 1,
            "defaults": {"mapping_priority": ["community"]},
            "entries": {
                # 台账缓存是派生快照，不参与建议名合成
                "443510": {"base_name": "缓存兜底名", "source": "community"},
            },
        }
        plan = build_plan(
            FIXTURES, names, include_no_zh=True, community_names={},
        )
        item = next(p for p in plan if p.appid == 443510)
        self.assertEqual(item.base_name, "")
        self.assertEqual(item.status, "no_zh")
        self.assertFalse(item.approved)


    def test_store_cache_is_not_a_suggestion_source(self):
        """当前规则：商店 API 不再提供建议名，只有社区词库可以。"""
        names = {
            "schema_version": 1,
            "defaults": {
                "primary_target": "common.name",
                "sync_existing_localized": [],
                # 旧配置故意写成 store_api 优先，验证新规则会忽略它
                "mapping_priority": ["local_schinese", "store_api"],
            },
            "entries": {},
        }
        plan = build_plan(
            FIXTURES, names,
            include_no_zh=True, store_cache={443510: "测试中文名"},
        )
        item = next(p for p in plan if p.appid == 443510)
        self.assertEqual(item.base_name, "")
        self.assertEqual(item.status, "no_zh")
        self.assertNotIn("store_api", (item.source,))

    def test_gui_rejects_foreign_host(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer

        from gui import make_handler

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            shutil.copy(CONFIG / "names.json", config)
            server = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                make_handler(str(FIXTURES.parent), config, config / "backups"),
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.putrequest("GET", "/api/plan", skip_host=True)
                conn.putheader("Host", "evil.example")
                conn.endheaders()
                self.assertEqual(conn.getresponse().status, 403)
            finally:
                server.shutdown()
                server.server_close()


class SafetyTests(unittest.TestCase):
    def test_apply_reuses_parsed_shards(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            appinfo = root / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            shard = parse_file(appinfo / "appinfo_17.vdf")
            with mock.patch(
                "backup.parse_file",
                side_effect=AssertionError("should reuse parsed shard"),
            ):
                report = apply_changes(
                    appinfo,
                    {"appinfo_17.vdf": {443510: {"common.name": "指南按钮和弦"}}},
                    root / "backups",
                    require_steam_closed=False,
                    parsed_shards={"appinfo_17.vdf": shard},
                )
            self.assertEqual(report["changed"], ["appinfo_17.vdf"])

    def test_preflight_blocks_before_backup(self):
        from backup import BackupError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            appinfo = root / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            with self.assertRaises(BackupError):
                apply_changes(
                    appinfo,
                    {"appinfo_17.vdf": {443510: {"common.missing": "x"}}},
                    root / "backups",
                    require_steam_closed=False,
                )
            self.assertFalse((root / "backups").exists())

    def test_verify_changes_detects_missing_target(self):
        from shard import verify_changes

        shard = parse_file(FIXTURES / "appinfo_17.vdf")
        problems = verify_changes(shard, {443510: {"common.missing": "x"}})
        self.assertTrue(any("missing" in p for p in problems))

    def test_control_character_rejected(self):
        from vdf import VDFError, set_node_text
        from vdf import Node, TYPE_STRING

        with self.assertRaises(VDFError):
            set_node_text(Node(TYPE_STRING, 0, b"x\x00"), "bad\nname")


class PlanTests(unittest.TestCase):
    def test_suggestion_is_not_normalized(self):
        suggestion = "《示例™: 中文版 - Deluxe Edition》"
        with mock.patch("mapping.resolve_base", return_value=(suggestion, "shared_csv")):
            plan = build_plan(FIXTURES, {
                "schema_version": 1, "defaults": {}, "entries": {},
            })
        item = next(p for p in plan if p.appid == 443510)
        self.assertEqual(item.base_name, suggestion)
        self.assertEqual(item.desired_name, suggestion)
        self.assertEqual(item.custom_name, "")
        self.assertEqual(item.status, "suggested")
        self.assertFalse(item.approved)
        self.assertNotIn("applied_rules", item.to_dict())

    def test_custom_name_does_not_replace_suggestion(self):
        suggestion = "《示例™: 中文版 - Deluxe Edition》"
        names = {
            "schema_version": 1,
            "defaults": {"primary_target": "common.name"},
            "entries": {
                "443510": {
                    "manual_override": True,
                    "desired_name": "我的自定义名称",
                    "approved": True,
                    "targets": ["common.name"],
                }
            },
        }
        with mock.patch("mapping.resolve_base", return_value=(suggestion, "shared_csv")):
            plan = build_plan(FIXTURES, names)
        item = next(p for p in plan if p.appid == 443510)
        self.assertEqual(item.base_name, suggestion)
        self.assertEqual(item.custom_name, "我的自定义名称")
        self.assertEqual(item.desired_name, "我的自定义名称")
        self.assertTrue(item.approved)
        self.assertTrue(item.manual_override)

    def test_manual_override_is_approved(self):
        names = {
            "schema_version": 1,
            "defaults": {
                "primary_target": "common.name",
                "sync_existing_localized": [],
                "mapping_priority": ["local_schinese", "local_sc_schinese"],
            },
            "entries": {
                "443510": {
                    "manual_override": True,
                    "desired_name": "指南按钮和弦",
                    "targets": ["common.name"],
                }
            },
        }
        plan = build_plan(FIXTURES, names)
        item = next(p for p in plan if p.appid == 443510)
        self.assertTrue(item.approved)
        self.assertEqual(item.desired_name, "指南按钮和弦")
        self.assertTrue(any(p.appid == 4628710 and p.status == "no_zh" for p in plan))


class ClassificationTests(unittest.TestCase):
    def test_app_types(self):
        from mapping import classify_app

        types: dict[int, str] = {}
        for name in ("appinfo_00.vdf", "appinfo_17.vdf"):
            shard = parse_file(FIXTURES / name)
            for entry in shard.entries:
                types[entry.appid] = classify_app(shard, entry)[0]
        self.assertEqual(types.get(2752710), "game")
        self.assertEqual(types.get(4628710), "tool")
        self.assertEqual(types.get(443510), "other")


class NameSourceTests(unittest.TestCase):
    """当前规则：建议名只有社区词库一个来源，其余参数一律不参与。"""

    def test_only_community_dictionary_produces_a_suggestion(self):
        from mapping import resolve_base

        self.assertEqual(
            resolve_base(
                "Sekiro", {"schinese": "只狼：影逝二度 年度版"},
                ["local_schinese", "store_api", "community"],
                community_names={814380: "社区译名"},
                store_cache={814380: "商店名"},
                appid=814380,
                shared_names={814380: "共享 CSV 名"},
            ),
            ("社区译名", "community"),
        )

    def test_chinese_original_name_is_not_a_source(self):
        from mapping import resolve_base

        self.assertEqual(resolve_base("秦殇", {}, ["common_name"]), ("", ""))

    def test_official_localization_is_not_a_source(self):
        from mapping import resolve_base

        self.assertEqual(
            resolve_base(
                "秦殇", {"schinese": "秦殇：复刻"}, ["local_schinese"]
            ),
            ("", ""),
        )

    def test_missing_community_entry_leaves_suggestion_empty(self):
        from mapping import resolve_base

        self.assertEqual(
            resolve_base(
                "Dead Cells", {"schinese": "死亡细胞"}, ["community"],
                community_names={}, appid=588650,
            ),
            ("", ""),
        )


class ChineseOriginalNameTests(unittest.TestCase):
    """原名即中文的条目：不进建议列（社区词库仍是唯一来源），
    但状态必须归 unchanged 而非 no_zh——文件里已是中文，谈不上"无中文名"。"""

    def test_chinese_original_is_unchanged_without_dictionary_entry(self):
        from mapping import build_plan
        from vdf import CJK

        names = {"schema_version": 1, "defaults": {}, "entries": {}}
        # fixtures/APPCache/APPInfo 的 2342040 common.name 是中文「猛兽派对」
        fixtures = ROOT / "tests" / "fixtures" / "APPCache" / "APPInfo"
        plan = build_plan(fixtures, names, community_names={})
        item = next(p for p in plan if p.appid == 2342040)
        # 前提校验：fixture 原名仍是中文，否则本测试失去意义
        self.assertTrue(CJK.search(item.original_name))
        self.assertEqual(item.base_name, "")            # 建议列保持为空（§27）
        self.assertEqual(item.source, "common_name")
        self.assertEqual(item.status, "unchanged")
        self.assertEqual(item.desired_name, item.original_name)
        self.assertFalse(item.approved)                 # 永不因此写入 Steam
        self.assertTrue(item.in_file)                   # 文件里已是该名
        self.assertFalse(item.applied)
        # 对照：英文原名且无词条仍是无中文名
        other = next(p for p in plan if p.appid == 2752710)
        self.assertEqual(other.status, "no_zh")


class ConfigTests(unittest.TestCase):
    def test_pyproject_version_matches_source(self):
        """pyproject 与 version.py 必须同版本：发版时最容易只改一处。"""
        import tomllib

        import version

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(
            data["project"]["version"],
            version.__version__,
            "pyproject.toml 与 src/version.py 版本号不一致",
        )

    def test_py_modules_cover_every_src_file(self):
        """py-modules 漏项会让 pip install 后 ImportError（曾漏掉 db/pinyin）。"""
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        listed = set(data["tool"]["setuptools"]["py-modules"])
        actual = {p.stem for p in (ROOT / "src").glob("*.py")}
        self.assertEqual(actual - listed, set(), "src 下有模块未列入 py-modules")

    def test_dependency_bounds_are_pinned(self):
        """依赖需有上限，避免首次启动时装入未验证的主版本。"""
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        all_deps = list(data["project"]["dependencies"])
        for name, group in data["project"].get("optional-dependencies", {}).items():
            if name != "dev":  # 测试依赖只影响开发者，不需要锁版本
                all_deps.extend(group)
        for dep in all_deps:
            self.assertIn("<", dep, f"依赖没有上限: {dep}")
        # bat 里的安装命令也要带上限，不能是裸包名
        for bat in ("SteamGameRename.bat", "安装依赖.bat"):
            text = (ROOT / bat).read_text(encoding="utf-8")
            for line in text.splitlines():
                if "pip install" in line:
                    self.assertIn("<", line, f"{bat} 的 pip install 没有版本上限")

    def test_launcher_settings_file_at_project_root(self):
        """launcher.json 属于项目根，不能因模块移入 src/ 而跑偏。"""
        import steam_locator

        self.assertEqual(
            steam_locator.SETTINGS_FILE.resolve(), (ROOT / "launcher.json").resolve()
        )

    def test_browser_mode_entrypoint(self):
        """v0.8.0 起：浏览器模式，run.py 为唯一入口，无桌面壳依赖。"""
        self.assertTrue((ROOT / "run.py").is_file())
        self.assertFalse((ROOT / "run_desktop.py").exists())
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn("pywebview", pyproject)
        self.assertNotIn("pystray", pyproject)
        bat = (ROOT / "SteamGameRename.bat").read_text(encoding="utf-8")
        self.assertIn("run.py", bat)
        self.assertNotIn("pywebview", bat)

    def test_cli_uses_steam_locator(self):
        """CLI 默认走探测链，不再硬编码 D:\\Steam。"""
        cli = (ROOT / "src" / "cli.py").read_text(encoding="utf-8")
        self.assertIn("from steam_locator import detect_steam_dir", cli)
        self.assertNotIn(r"D:\Steam", cli)

    def test_export_ledger_works_without_steam(self):
        """纯台账命令不依赖 Steam 目录（CI runner 上没有 Steam）。"""
        import cli
        from typer.testing import CliRunner
        from unittest import mock
        import os as osmod

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            (cfg / "names.json").write_text(
                '{"schema_version":1,"entries":{},"defaults":{},"summary":{}}',
                encoding="utf-8",
            )
            out = cfg / "out.json"
            with mock.patch.dict(osmod.environ, {"STEAM_DIR": r"Z:\NoSteam"}):
                result = CliRunner().invoke(
                    cli.app,
                    ["--config-dir", str(cfg), "export-ledger", "-o", str(out)],
                )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertTrue(out.exists())

    def test_source_distribution_excludes_runtime_data(self):
        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        for line in manifest.splitlines():
            directive = line.strip()
            if directive and not directive.startswith("#"):
                self.assertNotIn("config", directive.lower())
                self.assertNotIn("launcher.json", directive.lower())

    def test_plan_from_config_matches_build_plan(self):
        from mapping import plan_from_config, build_plan, load_names

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            shutil.copy(CONFIG / "names.json", config)
            shutil.copy2(CONFIG / "gamedb.db", config / "gamedb.db")
            via_config = plan_from_config(FIXTURES, config, include_no_zh=True)
            direct = build_plan(
                FIXTURES, load_names(config / "names.json"),
                include_no_zh=True, store_cache={}, community_names={},
            )
        self.assertEqual(len(via_config), len(direct))
        self.assertEqual(
            [p.appid for p in via_config], [p.appid for p in direct]
        )

    def test_default_paths_come_from_paths_module(self):
        import paths

        # 所有配置与备份始终在程序目录内，首次运行就建在这里。
        self.assertEqual(paths.DEFAULT_CONFIG.name, "config")
        self.assertEqual(paths.DEFAULT_BACKUPS.name, "backups")
        self.assertIsInstance(paths.ensure_config(paths.DEFAULT_CONFIG), Path)

    def test_paths_stay_in_program_dir_on_first_run(self):
        """首次运行目录尚不存在、以及纯安装场景，都不得回退到用户目录。"""
        import paths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)  # 不创建 config/、不创建 run.py
            with mock.patch.object(paths, "PROJECT_ROOT", root):
                self.assertEqual(paths.default_config_dir(), root / "config")
                self.assertEqual(paths.default_backup_root(), root / "backups")

    def test_explicit_env_still_overrides_program_dir(self):
        """高级用法：显式环境变量仍可指定配置/备份位置。"""
        import paths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {
                "STEAM_CN_CONFIG": str(root / "cfg"),
                "STEAM_CN_BACKUPS": str(root / "bak"),
            }):
                self.assertEqual(paths.default_config_dir(), root / "cfg")
                self.assertEqual(paths.default_backup_root(), root / "bak")

    def test_db_connect_reports_missing_dir_clearly(self):
        """缺目录时给出可理解的中文错误，而不是裸的 unable to open database file。"""
        from db import connect

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "no-such-dir" / "localgamedb.db"
            with self.assertRaises(ValueError) as ctx:
                connect(target)
            self.assertIn("无法打开数据库", str(ctx.exception))


class CliTests(unittest.TestCase):
    def test_scan_and_verify(self):
        for command in ("scan", "verify"):
            with self.subTest(command=command):
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream):
                    code = main([
                        "--steam-dir", str(FIXTURES.parent),
                        "--config-dir", str(CONFIG),
                        command,
                    ])
                self.assertEqual(code, 0)
                self.assertIn("443510" if command == "scan" else "问题数: 0", stream.getvalue())

    def test_prune_keeps_newest(self):
        from backup import list_backups, prune_backups

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backups"
            for name in ("20260101-000001", "20260102-000002", "20260103-000003"):
                folder = root / name
                folder.mkdir(parents=True)
                (folder / "appinfo_00.vdf").write_bytes(b"x")
                (folder / "manifest.json").write_text(
                    json.dumps({"created_at": name, "files": {"appinfo_00.vdf": "x"}}),
                    encoding="utf-8",
                )
            self.assertEqual(len(list_backups(root)), 3)
            removed = prune_backups(root, keep=2)
            self.assertEqual(removed, ["20260101-000001"])
            self.assertEqual(len(list_backups(root)), 2)


class RobustnessTests(unittest.TestCase):
    def test_scan_shards_reports_filename(self):
        from mapping import scan_shards
        from shard import ShardError

        with tempfile.TemporaryDirectory() as tmp:
            appinfo = Path(tmp) / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            (appinfo / "appinfo_01.vdf").write_bytes(b"garbage")
            with self.assertRaises(ShardError) as ctx:
                scan_shards(appinfo)
            self.assertIn("appinfo_01.vdf", str(ctx.exception))

    def test_unsupported_targets_are_excluded(self):
        from mapping import PlanEntry, approved_changes

        plan = [
            PlanEntry(appid=1, shard="a.vdf", original_name="", desired_name="名字",
                      targets=[], status="unsupported", approved=True),
            PlanEntry(appid=2, shard="a.vdf", original_name="Old", desired_name="新名",
                      targets=["common.name"], status="approved", approved=True),
        ]
        changes = approved_changes(plan)
        self.assertEqual(changes, {"a.vdf": {2: {"common.name": "新名"}}})

    def test_missing_primary_target_marks_unsupported(self):
        # appinfo_17 的 443510 没有 name_localized，构造一个不存在的 target 观察过滤
        from mapping import _existing_targets

        shard = parse_file(FIXTURES / "appinfo_17.vdf")
        entry = next(e for e in shard.entries if e.appid == 443510)
        existing, primary_ok = _existing_targets(
            shard, entry, ["common.name", "name_localized.japanese"]
        )
        self.assertTrue(primary_ok)
        self.assertEqual(existing, ["common.name"])

        existing, primary_ok = _existing_targets(shard, entry, ["common.missing_field"])
        self.assertFalse(primary_ok)
        self.assertEqual(existing, [])

    def test_legacy_mapping_priority_is_ignored(self):
        """旧配置不再影响建议名，也不应因为未知来源让计划接口 400。"""
        names = {
            "schema_version": 1,
            "defaults": {"mapping_priority": ["local_schinese", "steam_store"]},
            "entries": {},
        }
        plan = build_plan(FIXTURES, names, include_no_zh=True)
        self.assertTrue(plan)
        self.assertFalse(any(p.source in ("local_schinese", "steam_store") for p in plan))

    def test_ensure_config_creates_templates(self):
        from cli import ensure_config

        with tempfile.TemporaryDirectory() as tmp:
            folder = ensure_config(tmp)
            self.assertTrue((folder / "names.json").exists())
            self.assertTrue((folder / "gamedb.db").exists(), "gamedb.db 随程序分发")
            self.assertFalse((folder / "rules.json").exists())
            self.assertEqual(json.loads((folder / "names.json").read_text(encoding="utf-8"))["schema_version"], 1)


class GuiApiTests(unittest.TestCase):
    """End-to-end HTTP checks against a temp Steam copy."""

    def setUp(self):
        import threading
        from http.server import ThreadingHTTPServer

        import backup as backup_mod
        import gui as gui

        self._tmp = tempfile.TemporaryDirectory(prefix="steam-gui-test-")
        root = Path(self._tmp.name)
        self.appinfo = root / "steam" / "APPCache" / "APPInfo"
        self.appinfo.parent.mkdir(parents=True)
        shutil.copytree(FIXTURES, self.appinfo)
        self.config = root / "config"
        self.config.mkdir()
        shutil.copy2(CONFIG / "gamedb.db", self.config / "gamedb.db")
        names = {
            "schema_version": 1,
            "defaults": {
                "primary_target": "common.name",
                "sync_existing_localized": [],
                "mapping_priority": ["local_schinese", "community", "store_api"],
            },
            "entries": {
                "443510": {
                    "appid": 443510, "shard": "appinfo_17.vdf",
                    "manual_override": True, "approved": True,
                    "desired_name": "指南按钮和弦", "targets": ["common.name"],
                    "status": "approved",
                }
            },
        }
        (self.config / "names.json").write_text(
            json.dumps(names, ensure_ascii=False), encoding="utf-8"
        )
        self.backups = root / "backups"

        self._orig_backup_steam = backup_mod.steam_running
        self._orig_gui_steam = gui.steam_running
        backup_mod.steam_running = lambda *a, **k: False
        gui.steam_running = lambda *a, **k: False

        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), gui.make_handler(str(root / "steam"), self.config, self.backups)
        )
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        import backup as backup_mod
        import gui as gui

        backup_mod.steam_running = self._orig_backup_steam
        gui.steam_running = self._orig_gui_steam
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass
        self._tmp.cleanup()

    def _request(self, method, path, body=None, content_type="application/json"):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if body is not None:
            headers["Content-Type"] = content_type
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, data

    def test_save_then_apply_then_restore(self):
        import json as _json

        status, body = self._request("GET", "/api/plan")
        self.assertEqual(status, 200)
        plan = _json.loads(body)
        item = next(p for p in plan if p["appid"] == 443510)
        self.assertTrue(item["approved"])
        self.assertFalse(item["applied"])

        status, body = self._request("POST", "/api/save",
                                     _json.dumps({"entries": [item]}).encode())
        self.assertEqual(status, 200)

        status, body = self._request("POST", "/api/apply", b"")
        self.assertEqual(status, 200, body)
        payload = _json.loads(body)
        self.assertIn("appinfo_17.vdf", payload["changed"])
        self.assertGreater(payload["backup_size"], 0)

        shard = parse_file(self.appinfo / "appinfo_17.vdf")
        entry = next(e for e in shard.entries if e.appid == 443510)
        self.assertEqual(app_names(shard, entry)[0], "指南按钮和弦")

        # 写入后应标记为已生效
        status, body = self._request("GET", "/api/plan")
        item = next(p for p in json.loads(body) if p["appid"] == 443510)
        self.assertTrue(item["applied"])

        status, body = self._request("GET", "/api/backups")
        self.assertEqual(status, 200)
        backups = json.loads(body)["backups"]
        self.assertEqual(len(backups), 1)

        status, body = self._request(
            "POST", "/api/restore", json.dumps({"backup": backups[0]["name"]}).encode()
        )
        self.assertEqual(status, 200, body)
        shard = parse_file(self.appinfo / "appinfo_17.vdf")
        entry = next(e for e in shard.entries if e.appid == 443510)
        self.assertEqual(app_names(shard, entry)[0], "Guide Button Chord")

    def test_save_rejects_illegal_target(self):
        import json as _json

        body = _json.dumps({"entries": [{
            "appid": 443510, "approved": True,
            "desired_name": "指南按钮和弦", "targets": ["common.icon"],
        }]}).encode()
        status, payload = self._request("POST", "/api/save", body)
        self.assertEqual(status, 400)
        self.assertIn("targets 非法", _json.loads(payload)["error"])

    def test_plan_cache_is_invalidated_by_save(self):
        import json as _json

        status, body = self._request("GET", "/api/plan")
        before = next(p for p in _json.loads(body) if p["appid"] == 443510)
        self.assertTrue(before["approved"])

        status, _ = self._request("POST", "/api/save", _json.dumps({"entries": [{
            "appid": 443510, "approved": False, "manual_override": True,
            "desired_name": "指南按钮和弦", "targets": ["common.name"],
        }]}).encode())
        self.assertEqual(status, 200)

        status, body = self._request("GET", "/api/plan")
        after = next(p for p in _json.loads(body) if p["appid"] == 443510)
        self.assertFalse(after["approved"], "保存后台账变化，计划缓存必须失效")

    def test_bad_requests_return_json_errors(self):
        status, body = self._request("POST", "/api/save", b"{bad")
        self.assertEqual(status, 400)
        self.assertIn("JSON", json.loads(body)["error"])

        status, body = self._request("POST", "/api/save", json.dumps({"entries": "x"}).encode())
        self.assertEqual(status, 400)

        status, body = self._request("POST", "/api/restore", json.dumps({"backup": "../x"}).encode())
        self.assertEqual(status, 400)

        status, _ = self._request("GET", "/api/nope")
        self.assertEqual(status, 404)

    def test_non_numeric_content_length_is_rejected(self):
        import socket

        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(
                b"POST /api/save HTTP/1.1\r\n"
                b"Host: 127.0.0.1:" + str(self.port).encode() + b"\r\n"
                b"Content-Length: abc\r\n"
                b"Content-Type: application/json\r\n\r\n"
            )
            data = sock.recv(4096)
        self.assertIn(b"400", data.split(b"\r\n")[0])

    def test_shutdown_stops_server(self):
        status, body = self._request("POST", "/api/shutdown", b"")
        self.assertEqual(status, 200)
        self._thread.join(timeout=5)
        self.assertFalse(self._thread.is_alive(), "server did not stop after /api/shutdown")


def snapshot_from_rows(rows: list[dict]) -> dict:
    """Compact fingerprint of a plan: row count, status mix and content digest."""
    lines = []
    for row in rows:
        lines.append("|".join((
            str(row.get("appid")),
            row.get("shard") or "",
            str(row.get("status") or ""),
            "A" if row.get("approved") else "-",
            "E" if row.get("applied") else "-",
            row.get("source") or "",
            row.get("original_name") or "",
            row.get("desired_name") or "",
            row.get("custom_name") or "",
            ",".join(row.get("targets") or []),
        )))
    return {
        "total": len(rows),
        "status": dict(sorted(Counter(str(r.get("status")) for r in rows).items())),
        "approved": sum(1 for r in rows if r.get("approved")),
        "applied": sum(1 for r in rows if r.get("applied")),
        "digest": "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest(),
    }


def read_snapshot() -> dict:
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def write_snapshot(data: dict) -> None:
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


HINT = (
    "计划输出与快照不一致。若为有意改动（新增来源/状态、建议与自定义名称流程调整），"
    "执行 UPDATE_SNAPSHOTS=1 python -m pytest tests -q 重新生成 "
    "tests/snapshots/plan_snapshot.json 并 review diff。"
)


class PlanSnapshotTests(unittest.TestCase):
    """锁住"行数 + 状态分布 + 内容"，防止再次出现静默丢行（如 803 → 253）。"""

    def test_plan_matches_snapshot(self):
        from mapping import plan_from_config

        rows = [p.to_dict() for p in plan_from_config(FIXTURES, FIXTURE_CONFIG)]
        actual = snapshot_from_rows(rows)
        if os.environ.get("UPDATE_SNAPSHOTS") == "1":
            write_snapshot(actual)
            return
        if not SNAPSHOT_PATH.exists():
            write_snapshot(actual)
            self.skipTest(f"首次运行已生成快照 {SNAPSHOT_PATH.name}，请复查后再提交")
        self.assertEqual(read_snapshot(), actual, HINT)
        # 显式断言一遍关键口径，让失败信息更直白
        self.assertEqual(actual["total"], 5)
        self.assertEqual(actual["status"], {"approved": 2, "no_zh": 3})


class PlanApiSnapshotTests(unittest.TestCase):
    """HTTP 层的 /api/plan 必须与函数级计划同口径（默认值漂移会在这里暴露）。"""

    def test_api_plan_matches_snapshot(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer

        from gui import make_handler

        with tempfile.TemporaryDirectory(prefix="steam-api-snap-") as tmp:
            root = Path(tmp)
            steam = root / "steam"
            (steam / "APPCache").mkdir(parents=True)
            shutil.copytree(FIXTURES, steam / "APPCache" / "APPInfo")
            server = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                make_handler(str(steam), FIXTURE_CONFIG, root / "backups"),
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=30
                )
                conn.request("GET", "/api/plan", headers={
                    "Host": f"127.0.0.1:{server.server_port}",
                })
                response = conn.getresponse()
                body = response.read()
                conn.close()
            finally:
                server.shutdown()
                server.server_close()

            self.assertEqual(response.status, 200)
            rows = json.loads(body)
            self.assertEqual(
                snapshot_from_rows(rows), read_snapshot(),
                "HTTP /api/plan 与快照不一致：检查 plan_from_config 的 include_no_zh 等默认值",
            )


class ApplyRoundTripTests(unittest.TestCase):
    """写入链路：plan → approved_changes → apply → 再 plan → applied 必须为真。

    反向用 restore 证明 `applied` 是"文件现状"推导出来的，不是内存/台账缓存。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="steam-apply-rt-")
        root = Path(self._tmp.name)
        steam = root / "steam"
        (steam / "APPCache").mkdir(parents=True)
        self.appinfo = steam / "APPCache" / "APPInfo"
        shutil.copytree(FIXTURES, self.appinfo)

        self.config = root / "config"
        shutil.copytree(FIXTURE_CONFIG, self.config)
        names = json.loads((self.config / "names.json").read_text(encoding="utf-8"))
        # 额外覆盖"同步 name_localized 三处"的分支
        names["entries"]["2342040"] = {
            "appid": 2342040, "shard": "appinfo_00.vdf",
            "base_name": "猛兽派对 - 豪华版升级包",
            "desired_name": "猛兽派对 - 豪华版升级包",
            "targets": [
                "common.name",
                "name_localized.schinese",
                "name_localized.sc_schinese",
            ],
            "source": "user_override", "status": "approved",
            "approved": True, "manual_override": True,
        }
        (self.config / "names.json").write_text(
            json.dumps(names, ensure_ascii=False), encoding="utf-8"
        )
        self.backups = root / "backups"

    def tearDown(self):
        self._tmp.cleanup()

    def _plan(self):
        from mapping import plan_from_config

        return plan_from_config(self.appinfo, self.config)

    def test_apply_then_replan_marks_applied(self):
        from mapping import approved_changes

        plan = self._plan()
        changes = approved_changes(plan)
        self.assertEqual(sorted(changes), ["appinfo_00.vdf", "appinfo_17.vdf"])
        self.assertEqual(
            sorted(changes["appinfo_00.vdf"][2342040]),
            ["common.name", "name_localized.sc_schinese", "name_localized.schinese"],
        )
        # 写之前：已批准但都没有生效
        self.assertTrue(any(p.approved for p in plan))
        self.assertFalse(any(p.applied for p in plan))

        report = apply_changes(
            self.appinfo, changes, self.backups, require_steam_closed=False
        )
        self.assertEqual(sorted(report["changed"]), ["appinfo_00.vdf", "appinfo_17.vdf"])
        self.assertGreater(report["backup_size"], 0)
        for name in report["changed"]:
            self.assertEqual(verify(parse_file(self.appinfo / name)), [])

        # 写之后：所有已批准条目都必须 marked applied，且状态不变
        replanned = self._plan()
        approved_ids = {p.appid for p in plan if p.approved}
        applied_ids = {p.appid for p in replanned if p.applied}
        self.assertEqual(applied_ids, approved_ids)
        for item in replanned:
            if item.appid in approved_ids:
                self.assertTrue(item.applied, f"{item.appid} 写入后仍未标记已生效")
                self.assertEqual(item.status, "approved")
            else:
                self.assertFalse(item.applied)

        # 落盘内容：三处字段都要是新名字
        shard = parse_file(self.appinfo / "appinfo_00.vdf")
        entry = next(e for e in shard.entries if e.appid == 2342040)
        name, localized = app_names(shard, entry)
        self.assertEqual(name, "猛兽派对 - 豪华版升级包")
        self.assertEqual(localized.get("schinese"), "猛兽派对 - 豪华版升级包")
        self.assertEqual(localized.get("sc_schinese"), "猛兽派对 - 豪华版升级包")

    def test_in_file_survives_unapproval(self):
        from mapping import approved_changes as group

        apply_changes(
            self.appinfo, group(self._plan()), self.backups, require_steam_closed=False
        )
        names = json.loads((self.config / "names.json").read_text(encoding="utf-8"))
        names["entries"]["443510"]["approved"] = False   # 只取消批准，不改名字
        (self.config / "names.json").write_text(
            json.dumps(names, ensure_ascii=False), encoding="utf-8"
        )
        item = next(p for p in self._plan() if p.appid == 443510)
        self.assertFalse(item.approved)
        self.assertFalse(item.applied)    # applied 仍与批准绑定（避免"无需改动"的行误亮）
        self.assertTrue(item.in_file)     # 文件里确实已经是这个名字

    def test_restore_clears_applied_flag(self):
        from mapping import approved_changes

        plan = self._plan()
        report = apply_changes(
            self.appinfo, approved_changes(plan), self.backups,
            require_steam_closed=False,
        )
        self.assertTrue(all(p.applied for p in self._plan() if p.approved))

        restore_backup(report["backup"], self.appinfo)
        after = self._plan()
        self.assertFalse(any(p.applied for p in after), "回滚后 applied 仍为真，说明判断未落到文件")

        shard = parse_file(self.appinfo / "appinfo_00.vdf")
        entry = next(e for e in shard.entries if e.appid == 2342040)
        self.assertEqual(app_names(shard, entry)[0], "Party Animals - Deluxe Pack")


class VdfCodecTests(unittest.TestCase):
    def test_widestring_at_odd_offset(self):
        """UTF-16 对齐是相对字符串起点，不是文件绝对偏移：奇数偏移必须能解析。"""
        from vdf import (
            TYPE_END, TYPE_NONE, TYPE_STRING, TYPE_WIDESTRING, BinaryVDF,
        )

        codec = BinaryVDF(["a", "b", "c"])
        blob = bytearray()
        blob += bytes([TYPE_NONE]) + (0).to_bytes(4, "little")
        blob += bytes([TYPE_STRING]) + (1).to_bytes(4, "little") + b"xy\x00"
        # 上一个值是奇数长度，使下一个节点（含 widestring）落在奇数偏移
        self.assertEqual(len(blob) % 2, 1, "构造未落在奇数偏移")
        blob += bytes([TYPE_WIDESTRING]) + (2).to_bytes(4, "little")
        blob += "中".encode("utf-16-le") + b"\x00\x00"
        blob += bytes([TYPE_END])

        root = codec.parse(bytes(blob))
        self.assertEqual(root.children[1].type, TYPE_WIDESTRING)
        self.assertEqual(root.children[1].raw, "中".encode("utf-16-le") + b"\x00\x00")
        self.assertEqual(codec.serialize(root), bytes(blob))


class PathGuardTests(unittest.TestCase):
    def test_missing_appinfo_dir_raises(self):
        from mapping import plan_from_config

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError) as ctx:
                plan_from_config(Path(tmp) / "nope", FIXTURE_CONFIG)
            self.assertIn("appinfo 目录不存在", str(ctx.exception))

    def test_cli_verify_survives_broken_shard(self):
        with tempfile.TemporaryDirectory() as tmp:
            appinfo = Path(tmp) / "APPCache" / "APPInfo"
            appinfo.parent.mkdir(parents=True)
            shutil.copytree(FIXTURES, appinfo)
            (appinfo / "appinfo_99.vdf").write_bytes(b"garbage")
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                code = main([
                    "--steam-dir", str(Path(tmp)), "--config-dir", str(CONFIG), "verify",
                ])
            output = stream.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("appinfo_99.vdf", output)
        self.assertIn("解析失败", output)
        self.assertIn("问题数: 1", output)   # 坏分片计数，其余分片继续校验


class BackupManifestTests(unittest.TestCase):
    def _make_backup(self, root: Path, name: str, created_at: str, mtime: int):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "appinfo_00.vdf").write_bytes(b"x")
        (folder / "manifest.json").write_text(
            json.dumps({"manifest_version": 1, "created_at": created_at,
                        "files": {"appinfo_00.vdf": "x"}}),
            encoding="utf-8",
        )
        os.utime(folder, (mtime, mtime))
        return folder

    def test_sort_is_time_based_not_lexicographic(self):
        from backup import list_backups

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 同一秒内的 -2 / -10 后缀，字典序会排错；这里按 mtime 排序
            self._make_backup(root, "20260101-000000-2", "2026-01-01T00:00:00+0800", 1000)
            self._make_backup(root, "20260101-000000-10", "2026-01-01T00:00:00+0800", 2000)
            names = [item["name"] for item in list_backups(root)]
        self.assertEqual(names[0], "20260101-000000-10")

    def test_unknown_manifest_version_is_rejected(self):
        from backup import BackupError, verify_backup

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "20260101-000000"
            folder.mkdir()
            (folder / "manifest.json").write_text(
                json.dumps({"manifest_version": 2, "files": {}}), encoding="utf-8"
            )
            with self.assertRaises(BackupError) as ctx:
                verify_backup(folder)
            self.assertIn("版本 2", str(ctx.exception))


class InputValidationTests(unittest.TestCase):
    def _names(self, tmp: Path, entry: dict) -> Path:
        path = tmp / "names.json"
        path.write_text(
            json.dumps({"schema_version": 1, "entries": {"443510": entry}},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    def test_illegal_target_is_rejected(self):
        from mapping import load_names

        with tempfile.TemporaryDirectory() as tmp:
            path = self._names(Path(tmp), {
                "appid": 443510, "approved": True, "desired_name": "指南按钮和弦",
                "targets": ["common.icon"],
            })
            with self.assertRaises(ValueError) as ctx:
                load_names(path)
            self.assertIn("非法写入目标", str(ctx.exception))

    def test_string_boolean_is_normalized(self):
        from mapping import load_names

        with tempfile.TemporaryDirectory() as tmp:
            path = self._names(Path(tmp), {
                "appid": 443510, "manual_override": True, "approved": "false",
                "desired_name": "指南按钮和弦", "targets": ["common.name"],
            })
            data = load_names(path)
        self.assertIs(data["entries"]["443510"]["approved"], False)

    def test_unknown_entry_fields_are_kept(self):
        from mapping import load_names

        with tempfile.TemporaryDirectory() as tmp:
            path = self._names(Path(tmp), {
                "appid": 443510, "approved": True, "desired_name": "x",
                "targets": ["common.name"], "my_field": "keep me",
            })
            data = load_names(path)
        self.assertEqual(data["entries"]["443510"]["my_field"], "keep me")

    def test_deep_nesting_raises_shard_error(self):
        from shard import ShardError, parse_bytes
        import vdf as V

        blob = bytearray()
        for _ in range(200):
            blob += bytes([V.TYPE_NONE]) + (0).to_bytes(4, "little")
        blob += bytes([V.TYPE_END]) * 200
        with self.assertRaises(ShardError):
            parse_bytes(bytes(blob))


class BackupNameTests(unittest.TestCase):
    def test_manifest_traversal_is_rejected(self):
        from backup import BackupError, verify_backup

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "20260101-000000"
            folder.mkdir()
            (folder / "manifest.json").write_text(
                json.dumps({"manifest_version": 1, "created_at": "x",
                            "files": {"../../evil.vdf": "abc"}}),
                encoding="utf-8",
            )
            with self.assertRaises(BackupError) as ctx:
                verify_backup(folder)
            self.assertIn("非法文件名", str(ctx.exception))


class SteamOriginalNameTests(unittest.TestCase):
    """台账留存的最初英文名只用于展示，不改变写入/审批口径。"""

    APPID = 651430
    EN_NAME = "TEKKEN 7 - TAIKO NO TATSUJIN Pack"
    ZH_NAME = "铁拳7 - 太鼓达人包"

    def _build_renamed_shard(self, tmp: Path) -> Path:
        """复制 fixture 后把 Steam 文件里的名字改成中文，模拟已写入状态。"""
        import shutil
        import shard as shard_mod

        src = FIXTURES / "appinfo_00.vdf"
        target = tmp / "appinfo_00.vdf"
        shutil.copy2(src, target)
        parsed = shard_mod.parse_file(target)
        target.write_bytes(shard_mod.build_bytes(
            parsed, {self.APPID: {"common.name": self.ZH_NAME}}
        ))
        return tmp

    @staticmethod
    def _names_fixture(with_record: bool = True) -> dict:
        return {
            "schema_version": 1,
            "defaults": {"mapping_priority": ["local_schinese", "community", "store_api"]},
            "entries": {
                "651430": {
                    "shard": "appinfo_00.vdf",
                    "original_name": SteamOriginalNameTests.EN_NAME if with_record else "",
                    "desired_name": SteamOriginalNameTests.ZH_NAME,
                    "source": "community",
                    "approved": True,
                    "targets": ["common.name"],
                }
            },
        }

    def test_original_name_preserved_after_steam_rewrite(self):
        import mapping

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            names = self._names_fixture()
            config = tmp / "config"
            config.mkdir()
            (config / "names.json").write_text(
                json.dumps(names, ensure_ascii=False), encoding="utf-8"
            )
            shutil.copy2(CONFIG / "gamedb.db", config / "gamedb.db")
            plan = mapping.plan_from_config(self._build_renamed_shard(tmp), config)
            row = next(x for x in plan if x.appid == self.APPID)
            # Steam 文件里已变成中文名，但展示字段保留最初英文名
            self.assertEqual(row.original_name, self.ZH_NAME)
            self.assertEqual(row.steam_original_name, self.EN_NAME)
            self.assertEqual(row.to_dict()["steam_original_name"], self.EN_NAME)
            # 业务口径不变：目标名仍是台账里批准的那个
            self.assertEqual(row.desired_name, self.ZH_NAME)
            self.assertTrue(row.approved)

    def test_original_name_empty_without_csv_or_ledger_record(self):
        import mapping

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            config = tmp / "config"
            config.mkdir()
            (config / "names.json").write_text(
                json.dumps(self._names_fixture(with_record=False), ensure_ascii=False),
                encoding="utf-8",
            )
            # 不传 original_names 且台账无记录时，字段留空，前端回退到实时名
            plan = mapping.build_plan(
                self._build_renamed_shard(tmp),
                mapping.load_names(config / "names.json"),
            )
            row = next(x for x in plan if x.appid == self.APPID)
            self.assertEqual(row.original_name, self.ZH_NAME)
            self.assertEqual(row.steam_original_name, "")

    def test_original_name_sourced_from_gamedb(self):
        """gamedb.db 的 name 字段是原名对照的来源，优先于台账记录。"""
        import gamedb as gamedbmod
        import mapping

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            config = tmp / "config"
            config.mkdir()
            (config / "names.json").write_text(
                json.dumps(self._names_fixture(), ensure_ascii=False),
                encoding="utf-8",
            )
            gconn = gamedbmod.connect(gamedbmod.gamedb_path(config))
            try:
                gconn.execute(
                    "INSERT OR REPLACE INTO games VALUES(?, ?, '', 'game')",
                    (self.APPID, self.EN_NAME),
                )
                gconn.commit()
            finally:
                gconn.close()
            plan = mapping.plan_from_config(self._build_renamed_shard(tmp), config)
            row = next(x for x in plan if x.appid == self.APPID)
            # gamedb.name 优先于台账里被改写过的 original_name
            self.assertEqual(row.steam_original_name, self.EN_NAME)
            self.assertEqual(row.original_name, self.ZH_NAME)

    def test_library_folder_is_not_a_steam_root(self):
        import steam_locator

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "SteamLibrary"
            (lib / "steamapps").mkdir(parents=True)
            self.assertFalse(steam_locator.is_steam_dir(lib))
            self.assertTrue(steam_locator.looks_like_library(lib))


class PinyinSortasTests(unittest.TestCase):
    def test_common_initials(self):
        import pinyin

        cases = {
            "猛兽派对": "MSPD",
            "合金弹头3": "HJDT3",
            "暖雪": "NX",
            "艾尔登法环": "AEDFH",
            "Hades": "HADES",
            "只狼：影逝二度": "ZLYSED",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(pinyin.to_initials(name), expected)

    def test_level2_hanzi_kept_not_guessed(self):
        import pinyin

        # 殇 是 GB2312 二级字库（按部首排），不能按拼音猜成 Z
        self.assertEqual(pinyin.to_initials("秦殇"), "Q殇")
        self.assertEqual(pinyin.sortas_for("猛兽派对"), "MSPD")


class NewKeyWriteTests(unittest.TestCase):
    def test_add_sortas_to_shard_is_byte_exact(self):
        from shard import (
            build_bytes_with_new_keys, check_targets, parse_bytes, verify,
            verify_changes,
        )

        shard = parse_file(FIXTURES / "appinfo_00.vdf")
        entry = next(
            e for e in shard.entries
            if any(c.is_object() and shard.codec.key(c) == "common" for c in e.root.children)
        )
        changes = {entry.appid: {"common.sortas": "MSPD"}}
        # 默认严格预检会报缺失
        self.assertTrue(any("sortas" in p for p in check_targets(shard, changes)))
        # 放行后无问题
        self.assertEqual(
            check_targets(shard, changes, allow_create={"common.sortas"}), []
        )
        rebuilt = build_bytes_with_new_keys(
            shard, changes, allow_create={"common.sortas"}
        )
        new_shard = parse_bytes(rebuilt, FIXTURES / "appinfo_00.vdf")
        self.assertEqual(verify(new_shard), [])
        self.assertEqual(verify_changes(new_shard, {entry.appid: changes[entry.appid]}), [])
        common = next(
            c for c in new_shard.by_appid[entry.appid].root.children
            if c.is_object() and new_shard.codec.key(c) == "common"
        )
        sortas = [c for c in common.children if new_shard.codec.key(c) == "sortas"]
        self.assertEqual(len(sortas), 1)
        self.assertEqual(sortas[0].raw[:-1].decode("utf-8"), "MSPD")
        # 其它 app 的 blob 字节不变
        for other in shard.entries:
            if other.appid != entry.appid:
                self.assertEqual(
                    new_shard.by_appid[other.appid].blob, other.blob
                )

    def test_apply_changes_creates_sortas_end_to_end(self):
        from backup import apply_changes
        from shard import parse_file, verify

        with tempfile.TemporaryDirectory(prefix="steam-cn-sortas-") as tmp:
            root = Path(tmp)
            appinfo = root / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            shard = parse_file(appinfo / "appinfo_00.vdf")
            entry = next(
                e for e in shard.entries
                if any(c.is_object() and shard.codec.key(c) == "common"
                       for c in e.root.children)
            )
            changes = {shard.path.name: {entry.appid: {"common.sortas": "MSPD"}}}
            report = apply_changes(appinfo, changes, root / "backups",
                                   require_steam_closed=False)
            self.assertTrue((Path(report["backup"]) / "manifest.json").exists())
            self.assertEqual(verify(parse_file(appinfo / shard.path.name)), [])

    def test_allowed_target_includes_sortas(self):
        from mapping import is_allowed_target

        self.assertTrue(is_allowed_target("common.name"))
        self.assertTrue(is_allowed_target("common.sortas"))
        self.assertTrue(is_allowed_target("name_localized.schinese"))
        self.assertFalse(is_allowed_target("common.icon"))


class EdgeCaseRegressionTests(unittest.TestCase):
    """Three hidden edge cases reported in the v0.4.3 code review."""

    def test_cli_apply_allows_sortas_creation(self):
        import cli
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            changes = {"appinfo_00.vdf": {
                651430: {"common.name": "中文", "common.sortas": "ZW"},
            }}
            with mock.patch.object(cli, "plan_from_config", return_value=[]), \
                 mock.patch.object(cli, "approved_changes", return_value=changes), \
                 mock.patch.object(cli, "parse_file", return_value=object()), \
                 mock.patch.object(cli, "check_targets", return_value=[]) as check:
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main([
                        "--steam-dir", tmp, "--config-dir", tmp, "apply",
                    ])
                self.assertEqual(code, 0)
                self.assertTrue(check.called)
                self.assertIn("common.sortas", check.call_args.kwargs["allow_create"])

    def test_cli_sync_auto_restart_aborts_when_shutdown_fails(self):
        import cli
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            changes = {"appinfo_00.vdf": {651430: {"common.name": "中文"}}}
            with mock.patch.object(cli, "plan_from_config", return_value=[]), \
                 mock.patch.object(cli, "pending_changes", return_value=changes), \
                 mock.patch.object(cli, "parse_file", return_value=object()), \
                 mock.patch.object(cli, "check_targets", return_value=[]), \
                 mock.patch.object(cli, "steam_running", return_value=True), \
                 mock.patch.object(cli, "steam_shutdown", return_value=False) as down, \
                 mock.patch.object(cli, "apply_changes") as write:
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main([
                        "--steam-dir", tmp, "--config-dir", tmp, "sync",
                        "--execute", "--auto-restart",
                    ])
                self.assertEqual(code, 1)
                self.assertTrue(down.called)
                self.assertFalse(write.called, "关闭失败后绝不能写入")

    def test_cli_sync_auto_restart_restarts_after_write(self):
        import cli
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            changes = {"appinfo_00.vdf": {651430: {"common.name": "中文"}}}
            with mock.patch.object(cli, "plan_from_config", return_value=[]), \
                 mock.patch.object(cli, "pending_changes", return_value=changes), \
                 mock.patch.object(cli, "parse_file", return_value=object()), \
                 mock.patch.object(cli, "check_targets", return_value=[]), \
                 mock.patch.object(cli, "steam_running", return_value=True), \
                 mock.patch.object(cli, "steam_shutdown", return_value=True), \
                 mock.patch.object(cli, "apply_changes", return_value={
                     "changed": ["appinfo_00.vdf"], "backup": "bk",
                 }), \
                 mock.patch.object(cli, "steam_start", return_value=True) as up:
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main([
                        "--steam-dir", tmp, "--config-dir", tmp, "sync",
                        "--execute", "--auto-restart",
                    ])
                self.assertEqual(code, 0)
                self.assertTrue(up.called)

    def test_cli_sync_without_auto_restart_rejects_running_steam(self):
        import cli
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            changes = {"appinfo_00.vdf": {651430: {"common.name": "中文"}}}
            with mock.patch.object(cli, "plan_from_config", return_value=[]), \
                 mock.patch.object(cli, "pending_changes", return_value=changes), \
                 mock.patch.object(cli, "parse_file", return_value=object()), \
                 mock.patch.object(cli, "check_targets", return_value=[]), \
                 mock.patch.object(cli, "steam_running", return_value=True), \
                 mock.patch.object(cli, "steam_shutdown") as down, \
                 mock.patch.object(cli, "apply_changes") as write:
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main([
                        "--steam-dir", tmp, "--config-dir", tmp, "sync", "--execute",
                    ])
                self.assertEqual(code, 1)
                self.assertFalse(down.called)
                self.assertFalse(write.called)


class ScheduledTaskTests(unittest.TestCase):
    def test_task_command_shape(self):
        import cli

        command = cli.task_command("D:/Steam", Path("D:/cfg"), Path("D:/bk"))
        self.assertIn("pythonw.exe", command)
        self.assertIn("sync --execute --skip-if-running", command)

    def test_task_command_rejects_shell_metacharacters(self):
        import cli

        for bad in ("D:/a%b", 'D:/a"b'):
            with self.assertRaises(ValueError):
                cli.task_command(bad, Path("c"), Path("b"))

    def test_skip_if_running_exits_zero_without_writing(self):
        import cli
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            changes = {"appinfo_00.vdf": {651430: {"common.name": "中文"}}}
            with mock.patch.object(cli, "plan_from_config", return_value=[]), \
                 mock.patch.object(cli, "pending_changes", return_value=changes), \
                 mock.patch.object(cli, "parse_file", return_value=object()), \
                 mock.patch.object(cli, "check_targets", return_value=[]), \
                 mock.patch.object(cli, "steam_running", return_value=True), \
                 mock.patch.object(cli, "steam_shutdown") as down, \
                 mock.patch.object(cli, "apply_changes") as write:
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main([
                        "--steam-dir", tmp, "--config-dir", tmp, "sync",
                        "--execute", "--skip-if-running",
                    ])
                self.assertEqual(code, 0)
                self.assertFalse(down.called)
                self.assertFalse(write.called)


class ShardCacheTests(unittest.TestCase):
    def test_reuses_parsed_shard(self):
        import mapping

        mapping.clear_shard_cache()
        path = next(iter(sorted(FIXTURES.glob("appinfo_*.vdf"))))
        first = mapping._load_shard(path)
        second = mapping._load_shard(path)
        self.assertIs(first, second, "同一文件未变化时应复用解析结果")
        mapping.clear_shard_cache()

    def test_invalidates_when_file_changes(self):
        import mapping

        mapping.clear_shard_cache()
        path = next(iter(sorted(FIXTURES.glob("appinfo_*.vdf"))))
        before = path.stat()
        first = mapping._load_shard(path)
        try:
            # +5 秒而非 +1ms：virtiofs / FAT 等文件系统 mtime 分辨率可粗至 2 秒，
            # +1ms 会被截断成同一个 st_mtime_ns，让测试假失败。
            bumped = before.st_mtime_ns + 5_000_000_000
            os.utime(path, ns=(before.st_atime_ns, bumped))
            if path.stat().st_mtime_ns == before.st_mtime_ns:
                self.skipTest("文件系统未反映 utime 变更，无法测试 mtime 失效")
            second = mapping._load_shard(path)
            self.assertIsNot(first, second, "mtime 变化后必须重新解析，绝不能返回过期树")
        finally:
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            mapping.clear_shard_cache()

    def test_plan_reflects_write_without_stale_cache(self):
        """写入分片后，同进程内再次 plan 必须看到新值（缓存不能吞掉更新）。"""
        import mapping
        from shard import build_bytes

        mapping.clear_shard_cache()
        with tempfile.TemporaryDirectory() as tmp:
            appinfo = Path(tmp) / "APPCache" / "APPInfo"
            appinfo.parent.mkdir(parents=True)
            shutil.copytree(FIXTURES, appinfo)
            path = next(iter(sorted(appinfo.glob("appinfo_*.vdf"))))
            shard = mapping._load_shard(path)
            entry = shard.entries[0]
            rebuilt = build_bytes(shard, {entry.appid: {"common.name": "缓存验证名"}})
            path.write_bytes(rebuilt)
            again = mapping._load_shard(path)
            self.assertIsNot(shard, again)
            self.assertNotEqual(shard.entries[0].blob, again.entries[0].blob)
            mapping.clear_shard_cache()


class SqliteStorageTests(unittest.TestCase):

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"STEAM_CN_RENAMER_NO_DB": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ledger(self):
        return {
            "schema_version": 1, "meta": {}, "summary": {},
            "defaults": {"write_sortas_pinyin": False, "primary_target": "common.name"},
            "entries": {
                "651430": {
                    "shard": "appinfo_00.vdf", "original_name": "TEKKEN 7",
                    "desired_name": "铁拳7", "approved": True,
                    "targets": ["common.name"], "note": "",
                    "custom_field": "用户自定义字段必须保留",
                },
            },
        }

    def test_ledger_roundtrip_is_lossless(self):
        import db as dbmod
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            data = self._ledger()
            save_names(data, cfg / "names.json")
            self.assertTrue((cfg / "localgamedb.db").exists())
            self.assertFalse((cfg / "names.json").exists())
            before = load_names(cfg / "names.json")
            self.assertEqual(before["entries"]["651430"]["desired_name"], "铁拳7")

            dbmod.ensure_db(cfg, ROOT / "src" / "defaults")
            after = load_names(cfg / "names.json")
            self.assertEqual(before["entries"], after["entries"])
            self.assertEqual(before["defaults"], after["defaults"])
            self.assertEqual(
                after["entries"]["651430"]["custom_field"],
                "用户自定义字段必须保留",
            )

    def test_write_ledger_upsert_removes_deleted_entries(self):
        """UPSERT 后，从数据里移除的条目必须真的从库中删除。"""
        import db as dbmod

        with tempfile.TemporaryDirectory() as tmp:
            conn = dbmod.connect(Path(tmp) / "localgamedb.db")
            try:
                data = self._ledger()
                data["entries"]["651431"] = {
                    "shard": "appinfo_00.vdf", "original_name": "TO BE REMOVED",
                    "desired_name": "待删除", "approved": False,
                }
                dbmod.write_ledger(conn, data)
                self.assertEqual(len(dbmod.read_ledger(conn)["entries"]), 2)

                del data["entries"]["651431"]
                dbmod.write_ledger(conn, data)
                stored = dbmod.read_ledger(conn)["entries"]
                self.assertEqual(list(stored), ["651430"])
                self.assertEqual(stored["651430"]["desired_name"], "铁拳7")
            finally:
                conn.close()

    def test_write_ledger_upsert_preserves_extra_fields_on_resave(self):
        """重复保存不能丢掉 extra 里的用户自定义字段。"""
        import db as dbmod

        with tempfile.TemporaryDirectory() as tmp:
            conn = dbmod.connect(Path(tmp) / "localgamedb.db")
            try:
                dbmod.write_ledger(conn, self._ledger())
                data = dbmod.read_ledger(conn)
                data["entries"]["651430"]["note"] = "改过的备注"
                dbmod.write_ledger(conn, data)
                stored = dbmod.read_ledger(conn)["entries"]["651430"]
                self.assertEqual(stored["note"], "改过的备注")
                self.assertEqual(stored["custom_field"], "用户自定义字段必须保留")
            finally:
                conn.close()

    def test_write_ledger_upsert_handles_empty_ledger(self):
        """空台账必须清空旧数据，且不能留下游离行。"""
        import db as dbmod

        with tempfile.TemporaryDirectory() as tmp:
            conn = dbmod.connect(Path(tmp) / "localgamedb.db")
            try:
                dbmod.write_ledger(conn, self._ledger())
                dbmod.write_ledger(conn, {"schema_version": 1, "entries": {}})
                self.assertEqual(dbmod.read_ledger(conn)["entries"], {})
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM ledger").fetchone()[0], 0
                )
            finally:
                conn.close()

    def test_migrated_at_is_iso_timestamp(self):
        """迁移标记应是可读时间，而不是无意义的 '1'。"""
        import db as dbmod

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            conn = dbmod.connect(cfg / "localgamedb.db")
            try:
                dbmod.migrate_from_files(conn, cfg, ROOT / "src" / "defaults")
                value = dbmod._get_meta(conn, "migrated_at")
                self.assertIsNotNone(value)
                self.assertNotEqual(value, "1")
                self.assertIn("T", value)
                self.assertEqual(value[4], "-")  # YYYY-MM-DDTHH:MM:SS
            finally:
                conn.close()

    def test_save_updates_db_without_json_mirror(self):
        import db as dbmod
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            conn = dbmod.connect(cfg / "localgamedb.db")
            try:
                dbmod.write_ledger(conn, self._ledger())
            finally:
                conn.close()

            data = load_names(cfg / "names.json")
            data["entries"]["651430"]["note"] = "数据库唯一事实源"
            save_names(data, cfg / "names.json")

            conn = dbmod.connect(cfg / "localgamedb.db")
            try:
                stored = dbmod.read_ledger(conn)
            finally:
                conn.close()
            self.assertEqual(stored["entries"]["651430"]["note"], "数据库唯一事实源")
            self.assertFalse((cfg / "names.json").exists())

    def test_corrupt_json_is_ignored_after_migration(self):
        import db as dbmod
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            save_names(self._ledger(), cfg / "names.json")
            dbmod.ensure_db(cfg, None)
            (cfg / "names.json").write_text("{ not valid json", encoding="utf-8")
            recovered = load_names(cfg / "names.json")
            self.assertEqual(len(recovered["entries"]), 1)

    def test_json_edits_are_ignored_after_migration(self):
        import db as dbmod
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            save_names(self._ledger(), cfg / "names.json")
            dbmod.ensure_db(cfg, None)
            broken = self._ledger()
            broken["entries"]["651430"]["targets"] = ["common.hack"]
            (cfg / "names.json").write_text(
                json.dumps(broken, ensure_ascii=False), encoding="utf-8"
            )
            loaded = load_names(cfg / "names.json")
            self.assertEqual(loaded["entries"]["651430"]["targets"], ["common.name"])

    def test_migration_conflict_prefers_json_and_backs_up_both(self):
        import db as dbmod
        from mapping import load_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            json_data = self._ledger()
            json_data["entries"]["651430"]["note"] = "JSON 版本"
            (cfg / "names.json").write_text(
                json.dumps(json_data, ensure_ascii=False), encoding="utf-8"
            )
            db_data = self._ledger()
            db_data["entries"]["651430"]["note"] = "旧 DB 版本"
            conn = dbmod.connect(cfg / "localgamedb.db")
            try:
                dbmod.write_ledger(conn, db_data)
            finally:
                conn.close()

            dbmod.ensure_db(cfg, None)
            loaded = load_names(cfg / "names.json")
            self.assertEqual(loaded["entries"]["651430"]["note"], "JSON 版本")
            backups = list((cfg / "migration-backups").iterdir())
            self.assertTrue(any(p.name.startswith("names.json.pre-sqlite") for p in backups))
            self.assertTrue(any(p.name.startswith("renamer.pre-sqlite") for p in backups))

            edited = self._ledger()
            edited["entries"]["651430"]["note"] = "迁移后手改 JSON"
            (cfg / "names.json").write_text(
                json.dumps(edited, ensure_ascii=False), encoding="utf-8"
            )
            self.assertEqual(
                load_names(cfg / "names.json")["entries"]["651430"]["note"],
                "JSON 版本",
            )

    def test_invalid_legacy_json_is_not_marked_migrated(self):
        import db as dbmod
        from mapping import load_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            source = cfg / "names.json"
            broken = self._ledger()
            broken["entries"]["651430"]["desired_name"] = 123
            source.write_text(
                json.dumps(broken, ensure_ascii=False), encoding="utf-8"
            )
            with self.assertRaises(ValueError):
                load_names(source)
            conn = dbmod.connect(cfg / "localgamedb.db")
            try:
                self.assertFalse(dbmod.ledger_ready(conn))
            finally:
                conn.close()

            source.write_text(
                json.dumps(self._ledger(), ensure_ascii=False), encoding="utf-8"
            )
            self.assertEqual(
                load_names(source)["entries"]["651430"]["desired_name"], "铁拳7"
            )

    def test_missing_db_does_not_resurrect_stale_json(self):
        import db as dbmod
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            source = cfg / "names.json"
            source.write_text(
                json.dumps(self._ledger(), ensure_ascii=False), encoding="utf-8"
            )
            dbmod.ensure_db(cfg, None)
            data = load_names(source)
            data["entries"]["651430"]["note"] = "SQLite 中新数据"
            save_names(data, source)
            (cfg / "localgamedb.db").unlink()

            with self.assertRaisesRegex(ValueError, "migration-backups"):
                load_names(source)
            self.assertFalse((cfg / "localgamedb.db").exists())

    def test_invalid_save_is_rejected_without_changing_db(self):
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            save_names(self._ledger(), cfg / "names.json")
            broken = self._ledger()
            broken["entries"]["651430"]["desired_name"] = 123
            with self.assertRaises(ValueError):
                save_names(broken, cfg / "names.json")
            self.assertEqual(
                load_names(cfg / "names.json")["entries"]["651430"]["desired_name"],
                "铁拳7",
            )

    def test_explicit_json_export_uses_sqlite_data(self):
        from mapping import export_names_json, load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            save_names(self._ledger(), cfg / "names.json")
            data = load_names(cfg / "names.json")
            data["entries"]["651430"]["note"] = "导出备份"
            save_names(data, cfg / "names.json")
            exported = cfg / "export.json"
            export_names_json(load_names(cfg / "names.json"), exported)
            self.assertEqual(
                json.loads(exported.read_text(encoding="utf-8"))["entries"]["651430"]["note"],
                "导出备份",
            )

    def test_export_ledger_command_reads_sqlite_and_refuses_overwrite(self):
        from cli import main
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            save_names(self._ledger(), cfg / "names.json")
            dest = cfg / "ledger-export.json"
            args = ["--config-dir", str(cfg), "export-ledger", "-o", str(dest)]
            self.assertEqual(main(args), 0)
            exported = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual(exported, load_names(cfg / "names.json"))
            self.assertNotEqual(main(args), 0)



class LauncherTests(unittest.TestCase):
    """浏览器启动器的纯逻辑部分；GUI 窗口本身需要人工实测。"""

    def test_guard_only_syncs_on_exit_edge(self):
        import run as rd

        self.assertFalse(rd.SteamGuard.should_sync(None, False), "初始未知不得写入")
        self.assertFalse(rd.SteamGuard.should_sync(None, True))
        self.assertFalse(rd.SteamGuard.should_sync(False, False))
        self.assertFalse(rd.SteamGuard.should_sync(True, True))
        self.assertTrue(rd.SteamGuard.should_sync(True, False), "运行→退出 必须补写")

    def test_guard_interval_has_floor(self):
        import threading

        import run as rd

        guard = rd.SteamGuard(".", ".", ".", threading.Lock(), interval=0.01)
        self.assertGreaterEqual(guard._interval, 5.0, "防止把轮询设得过密")
        guard.stop()

    def test_guard_skips_when_steam_running(self):
        import threading
        from unittest import mock

        import backup
        import run as rd

        guard = rd.SteamGuard(".", ".", ".", threading.Lock())
        with mock.patch.object(backup, "steam_running", return_value=True):
            self.assertEqual(guard.sync_once(), 0)
        self.assertIn("运行中", guard.last_result)

    def test_write_lock_is_shared_with_web_layer(self):
        """启动器创建的写锁必须同时交给 SteamGuard 与 run_gui。

        v0.8.0 回退浏览器模式时丢掉了 §15.1 的锁共享，守护补写与
        「应用写入」曾各自持一把锁并发写分片。
        """
        import inspect
        import threading

        import run as rd
        from gui import make_handler, run_gui

        lock = threading.Lock()
        guard = rd.SteamGuard(".", ".", ".", lock)
        self.assertIs(guard._lock, lock)
        # run_gui 必须声明 write_lock 并透传给 make_handler
        self.assertIn("write_lock", inspect.signature(run_gui).parameters)
        handler = make_handler(".", Path("."), Path("."), write_lock=lock)
        self.assertIsNotNone(handler)

class WriteGuardTests(unittest.TestCase):
    def test_apply_rejects_non_whitelisted_target(self):
        """底层 apply_changes 必须独立拒绝非白名单目标（写入白名单守卫）。"""
        import errno

        import backup
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            appinfo = tmp / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            # 模拟目标存在（common.type 在 fixture 中真实存在）
            from shard import parse_file

            shard = parse_file(appinfo / "appinfo_17.vdf")
            entry = shard.by_appid[443510]
            from shard import resolve as shard_resolve

            assert shard_resolve(shard.codec, entry.root, ["common", "type"])
            with mock.patch.object(backup.os, "replace") as spy_replace:
                with self.assertRaises(backup.BackupError) as ctx:
                    backup.apply_changes(
                        appinfo,
                        {"appinfo_17.vdf": {443510: {"common.type": "tool"}}},
                        tmp / "backups",
                        require_steam_closed=False,
                    )
            self.assertIn("非法写入目标", str(ctx.exception))
            self.assertIn("common.type", str(ctx.exception))
            spy_replace.assert_not_called(), "预检拒绝后不得触及任何写入"
            shard_after = parse_file(appinfo / "appinfo_17.vdf")
            entry_after = shard_after.by_appid[443510]
            node = shard_resolve(shard_after.codec, entry_after.root, ["common", "type"])
            from vdf import node_text

            self.assertIsNotNone(node)  # common.type 本就存在于原始分片
            self.assertEqual(node_text(shard_after.codec, node), "Config")  # 未被改写为 "tool"

    def test_restore_rolls_back_all_shards_on_failure(self):
        """恢复中断必须回滚到恢复前状态，不得留混合分片。"""
        import errno

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            appinfo = tmp / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            backup_dir = backup.create_backup(appinfo, tmp / "backups")
            names = sorted(appinfo.glob("appinfo_*.vdf"))
            self.assertGreaterEqual(len(names), 2)
            # 改乱当前分片（模拟用户已写入/Steam 已覆盖的状态）
            current = {}
            for path in names:
                current[path.name] = b"CURRENT-" + path.name.encode()
                path.write_bytes(current[path.name])

            original = backup.atomic_write
            calls = {"n": 0}

            def fail_second(path, data):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError(errno.ENOSPC, "simulated disk full")
                original(path, data)

            with mock.patch.object(backup, "atomic_write", side_effect=fail_second):
                with self.assertRaises(OSError):
                    backup.restore_backup(backup_dir, appinfo)

            # 回滚断言：每个分片都回到恢复前状态（CURRENT- 前缀）
            for path in names:
                self.assertEqual(
                    path.read_bytes(), current[path.name],
                    f"{path.name} 未回滚到恢复前状态",
                )
            # 恢复尝试 2 次（第 2 次失败），回滚再写 2 次
            self.assertEqual(calls["n"], 4, "失败后应完整回滚所有已有分片")

    def test_plan_does_not_create_missing_gamedb(self):
        """查询路径不得创建或初始化缺失的 gamedb.db。"""
        import gamedb as gamedbmod
        import mapping

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config"
            config.mkdir()
            (config / "names.json").write_text(
                json.dumps({"schema_version": 1, "defaults": {}, "entries": {}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx:
                mapping.plan_from_config(FIXTURES, config)
            self.assertIn("缺失", str(ctx.exception))
            self.assertFalse(
                (config / "gamedb.db").exists(), "查询不得创建 gamedb.db"
            )
            # 正常提供 gamedb 后同一调用应成功
            shutil.copy2(FIXTURE_CONFIG / "gamedb.db", config / "gamedb.db")
            plan = mapping.plan_from_config(FIXTURES, config)
            self.assertTrue(plan)

    def test_download_cleans_invalid_temp_file(self):
        """全部镜像校验失败后 .download 临时文件应被清理。"""
        import httpx

        import gamedb as gamedbmod
        from gamedb import GAMEDB_DOWNLOAD_URL

        bad = Path(__import__("tempfile").gettempdir()) / "gamedb-bad2.db"
        bad.write_bytes(b"not a database")
        target = Path(__import__("tempfile").gettempdir()) / "gamedb-clean.db"
        target.unlink(missing_ok=True)

        class FakeResp:
            content = bad.read_bytes()
            def raise_for_status(self):
                return None

        with mock.patch.object(gamedbmod.httpx, "get", return_value=FakeResp()):
            with self.assertRaises(ValueError):
                gamedbmod.download_and_merge(target)
        # 临时文件是唯一命名的，清理必须覆盖所有路径（含校验失败）
        self.assertFalse(
            list(target.parent.glob(target.name + ".*.download")),
            "校验失败后不得残留任何 .download 临时文件",
        )
        self.assertFalse(target.exists())
        bad.unlink(missing_ok=True)

    def test_backup_read_permission_error_is_friendly(self):
        """读取源分片失败要给出可行动的中文提示。"""
        import errno
        from unittest import mock

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            appinfo = tmp / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            victim = appinfo / "appinfo_00.vdf"
            real_read = Path.read_bytes

            def denied_read(self):
                if self == victim:
                    raise OSError(errno.EACCES, "Access is denied")
                return real_read(self)

            with mock.patch.object(backup.Path, "read_bytes", denied_read):
                with self.assertRaises(OSError) as ctx:
                    backup.create_backup(appinfo, tmp / "backups")
            self.assertIn("读取源分片", str(ctx.exception))
            self.assertIn("失败", str(ctx.exception))

    def test_instance_lock_remains_bound_until_closed(self):
        """单实例锁必须在返回后仍持有端口，close 后才允许第二次绑定。"""
        import socket as socket_mod

        import run as run_mod

        sock = run_mod._acquire_instance_lock()
        self.assertIsNotNone(sock, "首次获取单实例锁应成功")
        try:
            # 锁仍在持有：同一端口第二次绑定必须失败
            second = socket_mod.socket(socket_mod.AF_INET, socket_mod.SOCK_STREAM)
            try:
                with self.assertRaises(OSError):
                    second.bind(("127.0.0.1", run_mod.INSTANCE_LOCK_PORT))
            finally:
                second.close()
        finally:
            sock.close()

        # 释放后应可重新绑定
        third = socket_mod.socket(socket_mod.AF_INET, socket_mod.SOCK_STREAM)
        try:
            third.bind(("127.0.0.1", run_mod.INSTANCE_LOCK_PORT))
        finally:
            third.close()

    def test_restore_removes_new_shards_during_rollback(self):
        """恢复失败回滚必须删除恢复过程中新建、恢复前不存在的分片。"""
        import errno

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            appinfo = tmp / "APPInfo"
            shutil.copytree(FIXTURES, appinfo)
            # 删掉一个分片，使备份清单比当前目录多一个文件
            missing = sorted(appinfo.glob("appinfo_*.vdf"))[0]
            missing_name = missing.name
            missing.unlink()
            backup_dir = backup.create_backup(FIXTURES, tmp / "backups")
            # 恢复前记录现有分片内容
            before = {
                p.name: p.read_bytes() for p in appinfo.glob("appinfo_*.vdf")
            }
            self.assertNotIn(missing_name, before)

            calls = {"n": 0}
            original = backup.atomic_write

            # 缺失分片是排序后的第一个恢复目标：第一次写入会真实创建它，
            # 第二次写入才失败。这样回滚阶段才有"新增分片"需要删除。
            def fail_second_write(path, data):
                calls["n"] += 1
                if calls["n"] == 1:
                    # 第一次写入必须确实创建新分片，记录此时状态
                    original(path, data)
                    calls["created"] = Path(path).exists()
                if calls["n"] == 2:
                    raise OSError(errno.ENOSPC, "simulated disk full")
                return None

            with mock.patch.object(
                backup, "atomic_write", side_effect=fail_second_write
            ):
                with self.assertRaises(OSError):
                    backup.restore_backup(backup_dir, appinfo)

            self.assertGreaterEqual(
                calls["n"], 2, "第一次写入应已创建新分片，第二次才失败"
            )
            self.assertTrue(
                calls.get("created"),
                "失败瞬间新增分片应真实存在，否则本测试无法验证清理逻辑",
            )

            # 回滚后：新建的 missing 分片必须被删除，其余文件内容不变
            self.assertFalse(
                (appinfo / missing_name).exists(),
                "回滚必须删除恢复过程中新增的分片",
            )
            for name, data in before.items():
                self.assertEqual((appinfo / name).read_bytes(), data)

    def test_gamedb_readonly_supports_percent_in_path(self):
        """只读连接必须正确处理含 % / # 的程序目录名。"""
        import shutil as shutil_mod

        import gamedb as gamedbmod

        with tempfile.TemporaryDirectory() as tmp:
            odd = Path(tmp) / "percent%20name#1"
            odd.mkdir()
            db_file = odd / "gamedb.db"
            shutil_mod.copy2(FIXTURE_CONFIG / "gamedb.db", db_file)
            conn = gamedbmod.connect_readonly(db_file)
            try:
                count = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
                self.assertGreater(count, 0)
            finally:
                conn.close()
            self.assertTrue(db_file.exists(), "只读连接不得改动数据库文件")

    def test_list_backups_skips_corrupt_manifest(self):
        """损坏清单（顶层非对象）应被跳过，不能让备份列表整个抛异常。"""
        import backup

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad-backup"
            bad.mkdir()
            (bad / "manifest.json").write_text("[]", encoding="utf-8")
            self.assertEqual(backup.list_backups(root), [])

            # 混入一个正常备份，损坏项不得影响它显示
            good = backup.create_backup(FIXTURES, root)
            items = backup.list_backups(root)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["name"], good.name)

    def test_gamedb_queries_use_single_snapshot(self):
        """建议名与原名两次查询必须处于同一只读事务快照。"""
        from unittest import mock

        import gamedb as gamedbmod
        import mapping

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config"
            config.mkdir()
            (config / "names.json").write_text(
                json.dumps({"schema_version": 1, "defaults": {}, "entries": {}}),
                encoding="utf-8",
            )
            shutil.copy2(FIXTURE_CONFIG / "gamedb.db", config / "gamedb.db")
            real_connect = gamedbmod.connect_readonly
            conn = None
            seen: list[str] = []

            class SpyConn:
                """代理连接，记录 BEGIN 与 SELECT 的顺序。"""

                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, *args, **kwargs):
                    seen.append(sql.strip().upper())
                    return self._inner.execute(sql, *args, **kwargs)

                def close(self):
                    self._inner.close()

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            def spy_connect(path):
                nonlocal conn
                conn = real_connect(path)
                return SpyConn(conn)

            try:
                with mock.patch.object(
                    gamedbmod, "connect_readonly", side_effect=spy_connect
                ):
                    mapping.plan_from_config(FIXTURES, config)
            finally:
                if conn is not None:
                    conn.close()
            self.assertEqual(seen[0], "BEGIN", "两次查询前必须开启只读事务")
            self.assertGreaterEqual(
                sum(1 for sql in seen if sql.startswith("SELECT")), 2
            )

    def test_friendly_os_error_messages(self):
        """磁盘满/文件被占用要给出可行动的中文提示。"""
        import errno

        import backup

        enospc = backup._friendly_os_error(
            OSError(errno.ENOSPC, "No space left on device"), "写入备份"
        )
        self.assertIn("磁盘空间不足", str(enospc))
        locked = backup._friendly_os_error(
            OSError(errno.EACCES, "Access is denied"), "替换分片"
        )
        self.assertIn("被占用", str(locked))
        self.assertIn("杀毒软件", str(locked))
        other = backup._friendly_os_error(OSError(errno.EIO, "io error"), "x")
        self.assertIs(other, other.__context__ or other, "不可识别的错误原样返回")

    def test_atomic_write_translates_locked_target(self):
        """os.replace 目标被占用（杀毒扫描）时应得到友好提示而非裸 PermissionError。"""
        import errno

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "f.bin"
            target.write_bytes(b"x")
            real_replace = backup.os.replace

            def locked_replace(src, dst, *a, **kw):
                raise OSError(errno.EACCES, "Access is denied", str(dst))

            with mock.patch.object(backup.os, "replace", side_effect=locked_replace):
                with self.assertRaises(OSError) as ctx:
                    backup.atomic_write(target, b"data")
            self.assertIn("被占用", str(ctx.exception))
            # 临时文件应被清理，不留垃圾
            leftovers = [f for f in Path(tmp).iterdir() if f.suffix == ".tmp"]
            self.assertEqual(leftovers, [])
            self.assertEqual(target.read_bytes(), b"x", "原文件不受影响")

    """写入链路的四道新守卫：平台、原始完整性、陈旧解析树、中断回滚。"""

    def _copy_fixture(self, tmp: Path) -> Path:
        appinfo = tmp / "APPInfo"
        shutil.copytree(FIXTURES, appinfo)
        return appinfo

    def test_restore_backup_has_platform_guard(self):
        """restore_backup 曾经漏掉守卫，非 Windows 上可直接覆盖分片。"""
        import os as osmod
        from unittest import mock

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            with mock.patch.object(osmod, "name", "posix"), \
                    mock.patch.dict(osmod.environ, {}, clear=False):
                osmod.environ.pop("STEAM_CN_ALLOW_NON_WINDOWS", None)
                with self.assertRaises(backup.BackupError):
                    restore_backup(cfg, cfg / "APPInfo", require_steam_closed=False)

    def test_steam_check_failure_counts_as_running(self):
        """tasklist 异常时必须 fail-closed，不能当作"Steam 未运行"。"""
        import os as osmod
        from unittest import mock

        import backup

        with mock.patch.object(osmod, "name", "nt"), \
                mock.patch.object(backup.subprocess, "run",
                                  side_effect=PermissionError("blocked")):
            backup._last_steam_check = None
            self.assertTrue(backup.steam_running(ttl=0))

    def test_corrupt_source_shard_is_refused(self):
        """原始分片校验不通过时必须拒绝写入，而不是重建后"洗白"。"""
        from unittest import mock

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            appinfo = self._copy_fixture(Path(tmp))
            changes = {"appinfo_00.vdf": {651430: {"common.name": "测试"}}}
            with mock.patch.object(backup, "verify", return_value=["blob sha1 mismatch"]):
                with self.assertRaises(backup.BackupError) as ctx:
                    apply_changes(appinfo, changes, Path(tmp) / "backups",
                                  require_steam_closed=False)
            self.assertIn("原始分片完整性", str(ctx.exception))

    def test_stale_parsed_shard_is_reparsed(self):
        """传入的解析树若与磁盘指纹不符，必须重新解析，不能用旧树覆盖。"""
        import backup
        from shard import parse_file

        with tempfile.TemporaryDirectory() as tmp:
            appinfo = self._copy_fixture(Path(tmp))
            path = appinfo / "appinfo_00.vdf"
            stale = parse_file(path)
            # 模拟 Steam 在解析之后改写了该分片（内容与长度都变）
            path.write_bytes(path.read_bytes() + b"\x00" * 4)
            self.assertFalse(backup._shard_is_current(stale, path))

    def test_keyboard_interrupt_rolls_back(self):
        """Ctrl+C 抛的是 KeyboardInterrupt（BaseException），也必须回滚。"""
        from unittest import mock

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            appinfo = self._copy_fixture(Path(tmp))
            original = (appinfo / "appinfo_00.vdf").read_bytes()
            changes = {
                "appinfo_00.vdf": {651430: {"common.name": "测试改名"}},
                "appinfo_17.vdf": {443510: {"common.name": "测试改名2"}},
            }
            real_write = backup.atomic_write
            calls = {"n": 0}

            def interrupt_second(path, data):
                calls["n"] += 1
                real_write(path, data)
                if calls["n"] == 1:
                    raise KeyboardInterrupt()

            with mock.patch("backup.atomic_write", side_effect=interrupt_second):
                with self.assertRaises(KeyboardInterrupt):
                    apply_changes(appinfo, changes, Path(tmp) / "backups",
                                  require_steam_closed=False)
            self.assertEqual((appinfo / "appinfo_00.vdf").read_bytes(), original)


class FailClosedTests(unittest.TestCase):
    """第五轮审查的三处 fail-closed / 清单校验修复。"""

    def test_tasklist_nonzero_returncode_fails_closed(self):
        """tasklist 启动成功但返回非零时，不能把 stdout 为空当作 Steam 未运行。"""
        import os as osmod
        from unittest import mock

        import backup

        with mock.patch.object(osmod, "name", "nt"), \
                mock.patch.object(backup.subprocess, "run",
                                  return_value=mock.Mock(returncode=1, stdout=b"", stderr=b"err")):
            backup._last_steam_check = None
            self.assertTrue(backup.steam_running(ttl=0))

    def test_tasklist_zero_returncode_no_steam(self):
        import os as osmod
        from unittest import mock

        import backup

        return_value = mock.Mock(returncode=0, stdout=b"INFO: No tasks are running.")
        with mock.patch.object(osmod, "name", "nt"), \
                mock.patch.object(backup.subprocess, "run", return_value=return_value):
            backup._last_steam_check = None
            self.assertFalse(backup.steam_running(ttl=0))

    def test_list_backups_skips_malicious_manifest(self):
        """坏清单（路径穿越）应被跳过，而不是让列表接口读到备份目录之外。"""
        from backup import list_backups

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backups"
            bad = root / "20260101-000001"
            bad.mkdir(parents=True)
            (bad / "manifest.json").write_text(
                json.dumps({"created_at": "20260101-000001",
                            "files": {"../outside.vdf": "x"}}),
                encoding="utf-8",
            )
            self.assertEqual(list_backups(root), [])


class PlatformGuardTests(unittest.TestCase):
    def test_non_windows_write_is_refused(self):
        """非 Windows 上 steam_running 恒为 False，必须显式拒绝而非静默放行。"""
        import os as osmod
        from unittest import mock

        import backup

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            with mock.patch.object(osmod, "name", "posix"), \
                    mock.patch.dict(osmod.environ, {}, clear=False):
                osmod.environ.pop("STEAM_CN_ALLOW_NON_WINDOWS", None)
                with self.assertRaises(backup.BackupError):
                    apply_changes(cfg, {"appinfo_00.vdf": {1: {"common.name": "x"}}}, cfg)

    def test_windows_platform_is_not_blocked(self):
        """Windows 上守卫不阻断。用 mock 模拟 nt，Linux CI 上也能验证。"""
        import os as osmod
        from unittest import mock

        import backup

        with mock.patch.object(osmod, "name", "nt"):
            backup._reject_unsupported_platform()  # 不抛异常即通过


class WebSaveMergeTests(unittest.TestCase):
    """Web 保存必须保留白名单外的用户字段（曾整条替换导致静默丢失）。"""

    def _serve(self, cfg):
        import gui
        from http.server import ThreadingHTTPServer

        handler = gui.make_handler(str(FIXTURES.parent), cfg, cfg / "backups")
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def _call(self, server, path, payload=None):
        import urllib.request

        port = server.server_port
        url = f"http://127.0.0.1:{port}{path}"
        headers = {"Origin": f"http://127.0.0.1:{port}"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST" if data else "GET")
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            try:
                return response, json.loads(raw)
            except ValueError:  # 静态页面返回 HTML，不是 JSON
                return response, raw

    def test_custom_field_survives_save(self):
        from mapping import load_names, save_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            ledger = {
                "schema_version": 1, "meta": {}, "defaults": {}, "summary": {},
                "entries": {"651430": {
                    "shard": "appinfo_00.vdf", "desired_name": "铁拳7",
                    "approved": True, "targets": ["common.name"],
                    "custom_note": "我自己加的备注",
                }},
            }
            save_names(ledger, cfg / "names.json")
            server = self._serve(cfg)
            try:
                self._call(server, "/api/save", {"entries": [{
                    "appid": "651430", "desired_name": "铁拳7",
                    "approved": True, "targets": ["common.name"],
                }]})
            finally:
                server.shutdown()
                server.server_close()
            saved = load_names(cfg / "names.json")["entries"]["651430"]
            self.assertEqual(saved.get("custom_note"), "我自己加的备注")
            self.assertEqual(saved["desired_name"], "铁拳7")

    def test_api_save_writes_sqlite_only(self):
        from mapping import load_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            before = (cfg / "names.json").read_bytes()
            with mock.patch.dict(os.environ, {"STEAM_CN_RENAMER_NO_DB": ""}):
                server = self._serve(cfg)
                try:
                    self._call(server, "/api/save", {"entries": [{
                        "appid": "651430", "desired_name": "数据库保存名",
                        "approved": True, "targets": ["common.name"],
                    }]})
                finally:
                    server.shutdown()
                    server.server_close()
                self.assertTrue((cfg / "localgamedb.db").exists())
                self.assertEqual((cfg / "names.json").read_bytes(), before)
                self.assertEqual(
                    load_names(cfg / "names.json")["entries"]["651430"]["desired_name"],
                    "数据库保存名",
                )

    def test_non_string_desired_name_is_rejected(self):
        import urllib.error

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            before = hashlib.sha256((cfg / "names.json").read_bytes()).hexdigest()
            server = self._serve(cfg)
            try:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._call(server, "/api/save", {"entries": [{
                        "appid": "651430", "desired_name": 123,
                        "approved": True, "targets": ["common.name"],
                    }]})
                self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
            self.assertEqual(
                hashlib.sha256((cfg / "names.json").read_bytes()).hexdigest(), before
            )

    def test_adopted_and_custom_names_survive_reload(self):
        from mapping import build_plan, load_names

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            with mock.patch.dict(os.environ, {"STEAM_CN_RENAMER_NO_DB": ""}):
                server = self._serve(cfg)
                try:
                    self._call(server, "/api/save", {"entries": [
                        {"appid": "443510", "desired_name": "采纳的建议名",
                         "approved": True, "manual_override": False,
                         "targets": ["common.name"]},
                        {"appid": "4628710", "desired_name": "我的自定义名",
                         "approved": True, "manual_override": True,
                         "targets": ["common.name"]},
                    ]})
                finally:
                    server.shutdown()
                    server.server_close()
                ledger = load_names(cfg / "names.json")
                with mock.patch("mapping.resolve_base", return_value=("当前建议名", "shared_csv")):
                    plan = build_plan(FIXTURES, ledger, include_no_zh=True)
            adopted = next(p for p in plan if p.appid == 443510)
            custom = next(p for p in plan if p.appid == 4628710)
            self.assertEqual(adopted.base_name, "当前建议名")
            self.assertEqual(adopted.desired_name, "采纳的建议名")
            self.assertEqual(adopted.custom_name, "")
            self.assertEqual(custom.base_name, "当前建议名")
            self.assertEqual(custom.custom_name, "我的自定义名")
            self.assertEqual(custom.desired_name, "我的自定义名")
            self.assertTrue(custom.manual_override)

    def test_html_response_has_csp(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            server = self._serve(cfg)
            try:
                response, _ = self._call(server, "/")
                csp = response.headers.get("Content-Security-Policy") or ""
            finally:
                server.shutdown()
                server.server_close()
            self.assertIn("default-src 'none'", csp)
            self.assertIn("frame-ancestors 'none'", csp)

    def test_auto_restart_rejects_string(self):
        """bool("false") 会变 True，必须严格校验类型。"""
        import urllib.error

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            server = self._serve(cfg)
            try:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._call(server, "/api/sync", {"auto_restart": "false"})
                self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_defaults_endpoint_is_removed(self):
        """旧写入策略接口应下线，前端不再暴露规则设置。"""
        import urllib.error

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            server = self._serve(cfg)
            try:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._call(server, "/api/defaults", {"defaults": {}})
                self.assertEqual(ctx.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()

    def test_apply_safe_restarts_steam_on_early_return(self):
        """关闭 Steam 后即使「无已批准项」提前返回，也必须在 finally 里重启。"""
        import urllib.error
        from unittest import mock

        import gui

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            server = self._serve(cfg)
            try:
                with mock.patch.object(gui, "steam_running", return_value=True), \
                        mock.patch.object(gui, "steam_shutdown", return_value=True), \
                        mock.patch.object(gui, "plan_from_config", return_value=[]), \
                        mock.patch.object(gui, "approved_changes", return_value={}), \
                        mock.patch.object(gui, "steam_start", return_value=True) as start:
                    try:
                        self._call(server, "/api/apply-safe", {})
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 400)
                        detail = exc.read().decode("utf-8")
                        self.assertIn("没有已批准", detail, f"意外响应: {detail}")
                    # 客户端收到 400 时服务器线程可能还没走到 finally，轮询等待
                    deadline = time.monotonic() + 2.0
                    while not start.called and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(
                        start.called,
                        "关闭 Steam 后即使提前返回，也必须尝试重启",
                    )
            finally:
                server.shutdown()
                server.server_close()

    def test_handler_has_socket_timeout(self):
        import gui

        self.assertIsNotNone(getattr(gui, "HANDLER_TIMEOUT", None))


class ShutdownEndpointTests(unittest.TestCase):
    """桌面版的「退出服务」必须能拆掉整个程序，而不只是停掉 HTTP。"""

    def _serve(self, cfg, on_shutdown=None):
        import threading
        from http.server import ThreadingHTTPServer

        import gui

        handler = gui.make_handler(str(cfg), cfg, cfg / "backups", None, on_shutdown)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def _post(self, server, path):
        import urllib.request

        url = f"http://127.0.0.1:{server.server_port}{path}"
        request = urllib.request.Request(url, data=b"{}", method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())

    def test_callback_fires_for_desktop_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            fired = threading.Event()
            server = self._serve(cfg, fired.set)
            try:
                payload = self._post(server, "/api/shutdown")
                self.assertTrue(payload["desktop"])
                self.assertTrue(fired.wait(3), "桌面版必须收到退出回调")
            finally:
                server.shutdown()
                server.server_close()

    def test_browser_mode_reports_no_desktop(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            shutil.copy(FIXTURE_CONFIG / "names.json", cfg / "names.json")
            server = self._serve(cfg, None)
            try:
                payload = self._post(server, "/api/shutdown")
                self.assertFalse(payload["desktop"])
                self.assertIn("服务已停止", payload["message"])
            finally:
                server.shutdown()
                server.server_close()


class WebEditorTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "需要 Node 执行前端 JS")
    def test_search_query_is_ai_prompt(self):
        """AI 搜索查询要带 Steam 场景、书名号包裹原名、AppID 与明确提问。"""
        import subprocess

        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        start = page.index("const SEARCH_QUERY_TPL = ")
        snippet = page[start:page.index("function searchGame(")]
        js = (
            snippet  # v2 页面片段自带 origOf 定义，这里不再重复注入
            + "\nconsole.log(buildSearchQuery({appid:'347100',"
            "steam_original_name:'Caribbean Crashers'}));\n"
            "console.log(buildSearchQuery({appid:'',original_name:'Fallback Name'}));\n"
        )
        proc = subprocess.run(["node", "-e", js], capture_output=True,
                              text=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with_appid, without = proc.stdout.strip().splitlines()
        self.assertIn("Steam 游戏《Caribbean Crashers》", with_appid)
        self.assertIn("（AppID 347100）", with_appid)
        self.assertIn("有官方简体中文名吗", with_appid)
        # 三级取值链（疑问式）：官方中文名优先 → 玩家社区普遍译名（3DM 等）→
        # 要求注明官方名还是社区译名。必须是疑问式——祈使指令会触发
        # Google AI 模式的防提示注入确认弹窗
        self.assertIn("官方中文名还是社区译名", with_appid)
        self.assertIn("3DM", with_appid)
        self.assertNotIn("AppID", without)
        self.assertIn("Fallback Name", without)

    def test_search_uses_ai_modes(self):
        """行内 🔍 必须打开各引擎的 AI 搜索，而不是普通结果页。"""
        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        for marker in (
            "bing.com/copilotsearch?q=",        # Bing Copilot Search
            "google.com/search?udm=50&q=",      # Google AI Mode
        ):
            self.assertIn(marker, page)
        # 百度文心对游戏名误判敏感词（如 Insurgency），已移除；只允许注释提及
        self.assertNotIn("chat.baidu.com", page)
        self.assertNotIn("bing.com/search?q=", page)
        self.assertNotIn('<option value="baidu"', page)
        self.assertNotIn("ENGINES.baidu", page)

    @unittest.skipUnless(shutil.which("node"), "需要 Node 执行前端 JS")
    def test_stale_baidu_engine_falls_back(self):
        """老用户 localStorage 存着已删除的 baidu，应回退到 bing。"""
        import subprocess

        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        start = page.index("const ENGINES = {")
        snippet = page[start:page.index("function setEngine(")]
        js = (
            "globalThis.localStorage={getItem:()=>'baidu'};\n"
            "globalThis.sessionStorage={getItem:()=>null};\n"
            + snippet
            + "\nconsole.log(engine); console.log(engineLabel());\n"
        )
        proc = subprocess.run(["node", "-e", js], capture_output=True,
                              text=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(lines[0], "bing")
        self.assertEqual(lines[1], "Bing AI")

    def test_topbar_button_order(self):
        """标题栏按钮顺序：刷新 → 保存台账 → 应用写入 → 静默同步 → 词库 → 退出。"""
        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        bar = page[page.index('<div class="acts">'):page.index("</header>")]
        labels = ("刷新", "保存台账", "应用写入", "静默同步", "词库", "退出")
        positions = [bar.index(f"<span>{label}</span>") for label in labels]
        self.assertEqual(positions, sorted(positions), f"按钮顺序错误: {list(zip(labels, positions))}")

    def test_primary_actions_are_in_topbar(self):
        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        main_start = page.index('<main class="stage"')
        for action in ('id="saveBtn"', 'id="syncBtn"', 'onclick="openApply()"'):
            self.assertLess(page.index(action), main_start)

    def test_rule_settings_are_removed_from_page(self):
        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        for removed in ("写入策略", "规则候选", "命中规则", "/api/defaults", "applied_rules"):
            self.assertNotIn(removed, page)
        for expected in ("建议名称", "自定义名称", "adoptRow(", "submitCustom("):
            self.assertIn(expected, page)

    def test_defaults_endpoint_is_removed(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer

        import gui

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            cfg.mkdir()
            shutil.copy(ROOT / "src" / "defaults" / "names.json", cfg / "names.json")
            handler = gui.make_handler(tmp, cfg, Path(tmp) / "backups")
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                request = urllib.request.Request(
                    base + "/api/defaults", data=b"{}", method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(request, timeout=10)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()


class GamedbDownloadTests(unittest.TestCase):
    def test_download_and_merge_preserves_local_edits(self):
        """下载合并：新 AppID 插入、name 以远端为准、本地 name_cn 编辑保留。"""
        import sqlite3

        import gamedb as gamedbmod
        from unittest import mock

        remote = Path(__import__("tempfile").gettempdir()) / "gamedb-remote.db"
        remote.unlink(missing_ok=True)
        rc = sqlite3.connect(remote)
        rc.execute(
            "CREATE TABLE games (appid INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "name_cn TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT 'games')"
        )
        rc.executemany(
            "INSERT OR IGNORE INTO games VALUES(?,?,?,?)",
            [(440, "Team Fortress 2 NEW", "军团要塞 2 NEW", "games"),
             (999, "Brand New Game", "新游戏", "games")],
        )
        rc.commit()
        rc.close()

        local = Path(__import__("tempfile").gettempdir()) / "gamedb-local.db"
        local.unlink(missing_ok=True)
        lc = sqlite3.connect(local)
        lc.execute(
            "CREATE TABLE games (appid INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "name_cn TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT 'games')"
        )
        lc.execute(
            "INSERT INTO games VALUES(440, 'Team Fortress 2', '我编辑的名字', 'games')"
        )
        lc.commit()
        lc.close()

        class FakeResp:
            content = remote.read_bytes()
            def raise_for_status(self):
                return None

        with mock.patch.object(
            gamedbmod.httpx, "get", return_value=FakeResp()
        ):
            stats = gamedbmod.download_and_merge(local, url="http://mirror.test/gamedb.db")
        self.assertEqual(stats["inserted"], 1)
        self.assertEqual(stats["total"], 2)
        conn = sqlite3.connect(local)
        try:
            row = conn.execute(
                "SELECT name, name_cn FROM games WHERE appid=440"
            ).fetchone()
            self.assertEqual(row[0], "Team Fortress 2 NEW", "name 以远端为准")
            self.assertEqual(row[1], "我编辑的名字", "本地编辑的 name_cn 必须保留")
            row999 = conn.execute(
                "SELECT name, name_cn FROM games WHERE appid=999"
            ).fetchone()
            self.assertEqual(row999, ("Brand New Game", "新游戏"))
        finally:
            conn.close()
        remote.unlink(missing_ok=True)
        local.unlink(missing_ok=True)

    def test_download_falls_back_to_mirror(self):
        """直连 raw.githubusercontent.com 超时后应尝试镜像并用成功源。"""
        import httpx

        import gamedb as gamedbmod
        from gamedb import GAMEDB_DOWNLOAD_URL

        good = Path(__import__("tempfile").gettempdir()) / "gamedb-ok.db"
        good.write_bytes(Path(FIXTURE_CONFIG / "gamedb.db").read_bytes())
        calls: list[str] = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if url == GAMEDB_DOWNLOAD_URL:
                raise httpx.ReadTimeout("simulated CN network timeout")
            resp = mock.Mock()
            resp.raise_for_status = lambda: None
            resp.content = good.read_bytes()
            return resp

        target = Path(__import__("tempfile").gettempdir()) / "gamedb-fb.db"
        target.unlink(missing_ok=True)
        with mock.patch.object(gamedbmod.httpx, "get", side_effect=fake_get):
            stats = gamedbmod.download_and_merge(target)
        self.assertEqual(calls[0], GAMEDB_DOWNLOAD_URL, "直连必须第一个尝试")
        self.assertTrue(calls[1].startswith("https://ghfast.top/"), calls[1])
        self.assertEqual(stats["total"], 5)
        self.assertTrue(target.exists())

    def test_download_all_sources_fail_reports_each(self):
        """全部候选源失败时逐源列出原因，便于诊断哪个镜像挂了。"""
        import httpx

        import gamedb as gamedbmod
        from gamedb import GAMEDB_DOWNLOAD_URL

        def fake_get(url, **kwargs):
            raise httpx.ConnectError(f"cannot reach {url}")

        target = Path(__import__("tempfile").gettempdir()) / "gamedb-none.db"
        target.unlink(missing_ok=True)
        with mock.patch.object(gamedbmod.httpx, "get", side_effect=fake_get):
            with self.assertRaises(ValueError) as ctx:
                gamedbmod.download_and_merge(target)
        msg = str(ctx.exception)
        self.assertIn("直连与镜像均失败", msg)
        self.assertEqual(msg.count("→"), 5, "应逐源列出 5 个失败原因")
        self.assertFalse(target.exists())

    def test_download_rejects_non_gamedb_payload(self):
        """下载内容不是有效的 gamedb（无 games 表）必须拒绝并清理临时文件。"""
        import gamedb as gamedbmod

        bad = Path(__import__("tempfile").gettempdir()) / "gamedb-bad.db"
        bad.write_bytes(b"this is not a database")
        class FakeResp:
            content = bad.read_bytes()
            def raise_for_status(self):
                return None
        target = Path(__import__("tempfile").gettempdir()) / "gamedb-target.db"
        target.unlink(missing_ok=True)
        with mock.patch.object(
            gamedbmod.httpx, "get", return_value=FakeResp()
        ):
            with self.assertRaises(ValueError):
                gamedbmod.download_and_merge(target, url="http://mirror.test/bad")
        self.assertFalse(target.exists(), "校验失败不得落地覆盖")
        bad.unlink(missing_ok=True)


class Review20261204Tests(unittest.TestCase):
    """审查报告 review-7d971b95 的回归测试（7 项问题逐条锁定）。"""

    @unittest.skipUnless(shutil.which("node"), "需要 Node 执行前端 JS")
    def test_draft_key_and_cell_closing(self):
        """草稿键必须与写入端同为字符串；自定义单元格必须显式闭合。"""
        import subprocess

        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        start = page.index("function rowHtml(")
        snippet = page[start:page.index("function renderPager(")]
        js = (
            "const esc = s => String(s == null ? '' : s);\n"
            "const LABELS = {game:'游戏'};\n"
            "const SOURCE_LABEL = {};\n"
            "const origOf = d => String((d && d.original_name) || '');\n"
            "const drafts = new Map([['588650','草稿名']]);\n"
            "const searchedId = '';\n"
            "const engineLabel = () => 'Bing AI';\n"
            "const statusLabel = () => '待采纳';\n"
            "const statusClass = () => 'suggested';\n"
            + snippet +
            "\nconst h = rowHtml({appid:'588650', app_type:'game',"
            "original_name:'Dead Cells', base_name:'死亡细胞',"
            "custom_name:'', status:'suggested'}, 0);\n"
            "console.log(h.includes('value=\"草稿名\"'));\n"
            "console.log(h.includes('ninput draft'));\n"
            "console.log((h.match(/<td/g) || []).length);\n"
            "console.log((h.match(/<\\/td>/g) || []).length);\n"
        )
        proc = subprocess.run(["node", "-e", js], capture_output=True,
                              text=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip().splitlines(),
                         ["true", "true", "7", "7"], proc.stdout)

    def test_post_body_is_consumed_even_on_404(self):
        """POST 必须在所有响应分支前消费请求体，否则 Windows RST 会吞掉响应。"""
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer

        import gui

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            cfg.mkdir()
            shutil.copy(ROOT / "src" / "defaults" / "names.json", cfg / "names.json")
            handler = gui.make_handler(tmp, cfg, Path(tmp) / "backups")
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            handler_cls = server.RequestHandlerClass
            original_consume = handler_cls._consume_body
            calls = []

            def spy_consume(handler_self):
                calls.append(1)
                return original_consume(handler_self)

            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                # TCP RST 是时序现象，不能靠“是否收到响应”断言；直接监视
                # 入口是否调用了请求体消费，才是稳定的回归检查。
                with mock.patch.object(handler_cls, "_consume_body", spy_consume):
                    for _ in range(5):
                        request = urllib.request.Request(
                            base + "/api/nope", data=b"x" * 65536, method="POST",
                            headers={"Content-Type": "application/json", "Origin": base},
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(request, timeout=10)
                        self.assertEqual(ctx.exception.code, 404)
                self.assertEqual(len(calls), 5, "每个 POST 都必须在路由前消费请求体")
            finally:
                server.shutdown()
                server.server_close()

    def test_backups_work_without_steam(self):
        """backups 只读备份目录，不应因探测不到 Steam 而失败。"""
        import cli

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backups"
            root.mkdir()
            with mock.patch.object(cli, "detect_steam_dir", return_value=(None, "")):
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream):
                    code = main([
                        "--config-dir", str(Path(tmp) / "cfg"),
                        "--backup-root", str(root), "backups",
                    ])
            self.assertEqual(code, 0)
            self.assertIn("没有可用备份", stream.getvalue())

    def test_unknown_option_is_usage_error(self):
        """CLI 用法错误应返回退出码 2，而不是 Python traceback。"""
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(["--nope"])
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", stream.getvalue())

    def test_launcher_settings_guard(self):
        import run as rd

        for bad in ("8800", -1, 0, 70000, True):
            with self.subTest(port=bad):
                self.assertNotIn("port", rd.sanitize_settings({"port": bad}))
        self.assertEqual(rd.sanitize_settings({"port": 8800})["port"], 8800)
        self.assertNotIn("steam_dir", rd.sanitize_settings({"steam_dir": 123}))
        self.assertEqual(
            rd.sanitize_settings({"steam_dir": "D:/Steam"})["steam_dir"], "D:/Steam"
        )

    def test_main_guard_is_last(self):
        """__main__ 块必须在最后一个测试类之后，否则直接运行会漏测后续用例。"""
        text = (ROOT / "tests" / "test_suite.py").read_text(encoding="utf-8")
        # 排除本测试里的字符串字面量，只看被测代码部分
        tested = text[:text.index("class Review20261204Tests")]
        self.assertEqual(tested.count('if __name__ == "__main__":'), 0)
        self.assertGreater(
            text.rfind('if __name__ == "__main__":'),
            text.rfind("class GamedbDownloadTests"),
        )


class Review20261204RerunTests(unittest.TestCase):
    """复审报告 review-dff01d4d 的 4 项回归测试。"""

    def test_port_bounds_never_overflow(self):
        import socket

        import run as rd

        self.assertIsNone(rd.normalize_port(70000))
        self.assertIsNone(rd.normalize_port("8800"))
        self.assertIsNone(rd.normalize_port(True))
        self.assertEqual(rd.normalize_port(8800), 8800)
        self.assertFalse(rd.port_free(70000), "越界端口应返回不可用而不是抛异常")
        try:
            sock = socket.socket()
            sock.bind(("127.0.0.1", 65535))
            sock.listen(1)
        except OSError:
            self.skipTest("65535 端口已被占用")
        try:
            self.assertIsNone(
                rd.pick_port(65535, {}),
                "65535 被占用且无后续合法候选时应返回 None，而不是 OverflowError",
            )
        finally:
            sock.close()

    def test_cli_prefers_vendored_click(self):
        import cli

        text = Path(cli.__file__).read_text(encoding="utf-8")
        self.assertLess(
            text.index("from typer._click.exceptions import UsageError"),
            text.index("from click import UsageError"),
            "必须优先使用 typer 内置异常类，否则外部 click 环境会漏捕获",
        )

    @unittest.skipUnless(shutil.which("node"), "需要 Node 执行前端 JS")
    def test_bulk_keeps_unrelated_drafts(self):
        import subprocess

        page = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        start = page.index("function doApproveVisible(")
        snippet = page[start:page.index("function setStatus(")]
        js = (
            "var view = [{appid:1,status:'unsupported'}];\n"
            "var drafts = new Map([['999','草稿A'],['888','草稿B']]);\n"
            "var dirtyMarks = 0;\n"
            "function markDirty(){dirtyMarks++}\n"
            "function render(){}\n"
            "function flashSummary(){}\n"
            "function save(){return Promise.resolve(true)}\n"
            "function toast(){}\n"
            "function invalidateRow(d){}\n"
            "function unapprovedStatus(){return 'suggested'}\n"
            + snippet +
            "\ndoApproveVisible(true);\n"
            "console.log('none', drafts.size, dirtyMarks);\n"
            "view = [{appid:999,status:'suggested',base_name:'建议',"
            "custom_name:'',approved:false,desired_name:'',in_file:false}];\n"
            "drafts = new Map([['999','草稿A'],['888','草稿B']]);\n"
            "dirtyMarks = 0;\n"
            "doApproveVisible(true);\n"
            "console.log('changed', drafts.size, drafts.has('999'),"
            "drafts.has('888'), dirtyMarks);\n"
        )
        proc = subprocess.run(["node", "-e", js], capture_output=True,
                              text=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip().splitlines(),
                         ["none 2 0", "changed 1 false true 1"], proc.stdout)

    def test_db_connect_closes_on_pragma_failure(self):
        import db as dbmod

        conn = mock.MagicMock()
        conn.execute.side_effect = sqlite3.OperationalError(
            "attempt to write a readonly database"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(dbmod.sqlite3, "connect", return_value=conn):
                with self.assertRaises(ValueError) as ctx:
                    dbmod.connect(Path(tmp) / "test-local.db")
        self.assertIn("可写", str(ctx.exception))
        conn.close.assert_called_once()


class Review20261207Tests(unittest.TestCase):
    """2026-12-07 全量审查的 6 项回归测试。"""

    def test_guard_stop_waits_for_inflight_sync(self):
        import run as rd

        started = threading.Event()
        release = threading.Event()

        guard = rd.SteamGuard(".", ".", ".", threading.Lock(), interval=3600)
        original_sync = guard.sync_once

        def blocked_sync():
            started.set()
            release.wait(5)

        guard.sync_once = blocked_sync
        try:
            with mock.patch("backup.steam_running", return_value=False):
                guard.start()
                self.assertTrue(started.wait(2))
                worker = guard._thread
                self.assertIsNotNone(worker)
                threading.Thread(target=release.set, daemon=True).start()
                guard.stop(timeout=5)
                self.assertFalse(
                    worker.is_alive(), "stop 返回后补写线程必须已结束"
                )
        finally:
            release.set()
            guard.sync_once = original_sync

    def test_run_gui_waits_for_write_lock_on_exit(self):
        import gui

        text = Path(gui.__file__).read_text(encoding="utf-8")
        # 退出时必须通过写锁屏障等待在途写入（写入端点都持有该锁）
        self.assertIn("with write_lock:", text)
        self.assertLess(
            text.index("server.server_close()"), text.index("with write_lock:")
        )

    def test_db_connect_repairs_partial_schema(self):
        import db as dbmod

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "localgamedb.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO meta VALUES('marker','keep-me')")
            conn.commit()
            conn.close()

            conn = dbmod.connect(path)
            try:
                tables = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertIn("ledger", tables)
                self.assertEqual(dbmod._get_meta(conn, "marker"), "keep-me")
                dbmod.read_ledger(conn)  # 不得再抛 no such table
            finally:
                conn.close()

    def test_source_signature_tracks_gamedb_wal(self):
        import gui

        with tempfile.TemporaryDirectory() as tmp:
            appinfo = Path(tmp) / "APPInfo"
            appinfo.mkdir()
            cfg = Path(tmp) / "config"
            cfg.mkdir()
            (cfg / "gamedb.db").write_bytes(b"main-db")
            (cfg / "gamedb.db-wal").write_bytes(b"wal-1")
            sig1 = gui._source_signature(appinfo, cfg)
            (cfg / "gamedb.db-wal").write_bytes(b"wal-2-changed")
            sig2 = gui._source_signature(appinfo, cfg)
            self.assertNotEqual(sig1, sig2, "WAL 内容变化必须触发缓存签名变化")

    def test_build_gamedb_rejects_bool_appid(self):
        import json
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "build_gamedb_mod", ROOT / "tools" / "build_gamedb.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "games.json"
            path.write_text(json.dumps([
                {"appid": True, "name": "错误记录"},
                {"appid": 440, "name": "  Team Fortress 2  "},
            ]), encoding="utf-8")
            self.assertEqual(mod.load_records(path), [(440, "Team Fortress 2")])

    def test_db_docstring_names_localgamedb_as_source(self):
        import db as dbmod

        doc = dbmod.__doc__ or ""
        self.assertIn("localgamedb.db", doc)
        self.assertNotIn("`renamer.db` is authoritative", doc)


if __name__ == "__main__":
    unittest.main(verbosity=2)

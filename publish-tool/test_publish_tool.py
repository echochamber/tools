#!/usr/bin/env python3
"""Unit and integration tests for publish-tool."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent / "publish-tool"
INSTALL_SCRIPT = Path(__file__).resolve().parent / "install.sh"


def _load_publish_tool():
    name = "publish_tool_mod"
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pt = _load_publish_tool()


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_identity(repo: Path) -> None:
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")


def _clean_env(tmp_home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PUBLISH_TOOL_")
        and k not in {"NOSLOP_README_SCRIPT", "XDG_CONFIG_HOME"}
    }
    env["HOME"] = str(tmp_home)
    if extra:
        env.update(extra)
    return env


class TestInferGithubRepo(unittest.TestCase):
    def test_https_urls(self) -> None:
        self.assertEqual(
            pt.infer_github_repo("https://github.com/octocat/tools.git"),
            "octocat/tools",
        )
        self.assertEqual(
            pt.infer_github_repo("https://github.com/octocat/tools"),
            "octocat/tools",
        )
        self.assertEqual(
            pt.infer_github_repo("https://github.com/octocat/my.tools.git/"),
            "octocat/my.tools",
        )
        self.assertEqual(
            pt.infer_github_repo("https://token@github.com/octocat/tools.git"),
            "octocat/tools",
        )

    def test_ssh_urls(self) -> None:
        self.assertEqual(
            pt.infer_github_repo("git@github.com:octocat/tools.git"),
            "octocat/tools",
        )
        self.assertEqual(
            pt.infer_github_repo("git@github.com:octocat/tools"),
            "octocat/tools",
        )
        self.assertEqual(
            pt.infer_github_repo("ssh://git@github.com/octocat/tools.git"),
            "octocat/tools",
        )
        self.assertEqual(
            pt.infer_github_repo("ssh://git@github.com:22/octocat/tools"),
            "octocat/tools",
        )

    def test_non_github_returns_none(self) -> None:
        self.assertIsNone(pt.infer_github_repo(""))
        self.assertIsNone(pt.infer_github_repo("/tmp/bare/tools.git"))
        self.assertIsNone(pt.infer_github_repo("file:///tmp/bare/tools.git"))
        self.assertIsNone(pt.infer_github_repo("https://gitlab.com/octocat/tools.git"))
        self.assertIsNone(pt.infer_github_repo("git@gitlab.com:octocat/tools.git"))
        self.assertIsNone(pt.infer_github_repo("https://github.com/octocat"))
        self.assertIsNone(pt.infer_github_repo("https://github.com/octocat/tools/extra"))


class TestConfigResolution(unittest.TestCase):
    def test_precedence_cli_over_env_over_file_over_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            src_cfg = root / "src_cfg"
            src_env = root / "src_env"
            src_cli = root / "src_cli"
            dst_cfg = root / "dst_cfg"
            dst_env = root / "dst_env"
            for d in (src_cfg, src_env, src_cli, dst_cfg, dst_env):
                d.mkdir()

            xdg = root / "xdg"
            cfg_dir = xdg / "publish-tool"
            cfg_dir.mkdir(parents=True)
            cfg_file = cfg_dir / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "source_repo": str(src_cfg),
                        "target_repo": str(dst_cfg),
                        "github_repo": "cfg-org/tools",
                        "scan_dir": "cfg_scan",
                        "branch": "cfg-branch",
                        "remote": "cfg-remote",
                        "catalog_path": "cfg-catalog.jsonl",
                    }
                ),
                encoding="utf-8",
            )

            parser = pt.build_parser()
            env = _clean_env(
                home,
                {
                    "XDG_CONFIG_HOME": str(xdg),
                    "PUBLISH_TOOL_SOURCE_REPO": str(src_env),
                    "PUBLISH_TOOL_TARGET_REPO": str(dst_env),
                    "PUBLISH_TOOL_GITHUB_REPO": "env-org/tools",
                    "PUBLISH_TOOL_SCAN_DIR": "env_scan",
                    "PUBLISH_TOOL_BRANCH": "env-branch",
                    "PUBLISH_TOOL_REMOTE": "env-remote",
                    "PUBLISH_TOOL_CATALOG": "env-catalog.jsonl",
                },
            )
            args = parser.parse_args(
                ["--source", str(src_cli), "--branch", "cli-branch"]
            )
            cfg = pt.load_config(args, env=env)
            self.assertEqual(cfg.source_repo, src_cli.resolve())
            self.assertEqual(cfg.target_repo, dst_env.resolve())
            self.assertEqual(cfg.github_repo, "env-org/tools")
            self.assertEqual(cfg.scan_dir, "env_scan")
            self.assertEqual(cfg.branch, "cli-branch")
            self.assertEqual(cfg.remote, "env-remote")
            self.assertEqual(cfg.catalog_path, (src_cli / "env-catalog.jsonl").resolve())

            # Without CLI or env overrides, file values win over defaults.
            env_only_xdg = _clean_env(home, {"XDG_CONFIG_HOME": str(xdg)})
            cfg2 = pt.load_config(parser.parse_args([]), env=env_only_xdg)
            self.assertEqual(cfg2.source_repo, src_cfg.resolve())
            self.assertEqual(cfg2.target_repo, dst_cfg.resolve())
            self.assertEqual(cfg2.github_repo, "cfg-org/tools")
            self.assertEqual(cfg2.scan_dir, "cfg_scan")
            self.assertEqual(cfg2.branch, "cfg-branch")
            self.assertEqual(cfg2.remote, "cfg-remote")
            self.assertEqual(cfg2.catalog_path, (src_cfg / "cfg-catalog.jsonl").resolve())

    def test_tilde_expansion_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            src = home / "src"
            dst = home / "dst"
            src.mkdir(parents=True)
            dst.mkdir(parents=True)
            _git(dst, "init")
            _git(dst, "remote", "add", "origin", "git@github.com:demo/public-tools.git")

            parser = pt.build_parser()
            args = parser.parse_args(["--source", "~/src", "--target", "~/dst"])
            env = _clean_env(home)
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                cfg = pt.load_config(args, env=env)
            self.assertEqual(cfg.source_repo, src.resolve())
            self.assertEqual(cfg.target_repo, dst.resolve())
            self.assertEqual(cfg.github_repo, "demo/public-tools")
            self.assertEqual(cfg.scan_dir, ".")
            self.assertEqual(cfg.branch, "main")
            self.assertEqual(cfg.remote, "origin")
            self.assertIsNone(cfg.catalog_path)
            self.assertIsNone(cfg.noslop_readme_script)
            self.assertFalse(cfg.noslop_explicit)

    def test_malformed_json_and_missing_dirs_fail_loud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cfg_file = root / "bad.json"
            cfg_file.write_text("{not valid json", encoding="utf-8")
            parser = pt.build_parser()

            with self.assertRaises(pt.ConfigError):
                pt.load_config(
                    parser.parse_args(["--config", str(cfg_file)]),
                    env=_clean_env(home),
                )

            with self.assertRaises(pt.ConfigError) as ctx:
                pt.load_config(parser.parse_args([]), env=_clean_env(home))
            msg = str(ctx.exception)
            self.assertIn("~/.config/publish-tool/config.json", msg)
            self.assertIn("--source", msg)
            self.assertIn("--target", msg)

            missing_src = root / "missing_src"
            dst = root / "dst"
            dst.mkdir()
            with self.assertRaises(pt.ConfigError) as ctx2:
                pt.load_config(
                    parser.parse_args(["--source", str(missing_src), "--target", str(dst)]),
                    env=_clean_env(home),
                )
            self.assertIn("~/.config/publish-tool/config.json", str(ctx2.exception))
            self.assertIn("--source", str(ctx2.exception))


class TestManifestAndStaging(unittest.TestCase):
    def test_manifest_validation_and_duplicate_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            dst.mkdir()
            cfg = pt.Config(source_repo=src, target_repo=dst)

            # Invalid tool name
            bad_dir = src / "bad"
            bad_dir.mkdir()
            (bad_dir / "publish.json").write_text(
                json.dumps({"name": "../evil", "include": []}),
                encoding="utf-8",
            )
            with self.assertRaises(pt.ManifestError):
                pt.discover_tools(cfg)

            (bad_dir / "publish.json").write_text(
                json.dumps({"name": ".hidden", "include": []}),
                encoding="utf-8",
            )
            with self.assertRaises(pt.ManifestError):
                pt.discover_tools(cfg)

            # Invalid include type
            (bad_dir / "publish.json").write_text(
                json.dumps({"name": "good-name", "include": "not-a-list"}),
                encoding="utf-8",
            )
            with self.assertRaises(pt.ManifestError):
                pt.discover_tools(cfg)

            # Duplicate tool name across two manifests
            (bad_dir / "publish.json").write_text(
                json.dumps({"name": "dup-tool", "include": []}),
                encoding="utf-8",
            )
            other_dir = src / "other"
            other_dir.mkdir()
            (other_dir / "publish.json").write_text(
                json.dumps({"name": "dup-tool", "include": []}),
                encoding="utf-8",
            )
            with self.assertRaises(pt.ManifestError) as ctx:
                pt.discover_tools(cfg)
            self.assertIn(str(bad_dir / "publish.json"), str(ctx.exception))
            self.assertIn(str(other_dir / "publish.json"), str(ctx.exception))

    def test_path_traversal_rejected_in_include_and_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            stage = root / "stage"
            tool_dir = src / "mytool"
            tool_dir.mkdir(parents=True)
            dst.mkdir()
            (root / "secret.txt").write_text("secret", encoding="utf-8")
            cfg = pt.Config(source_repo=src, target_repo=dst)

            for bad_inc in ("/etc/passwd", "../secret.txt", "sub/../../secret.txt"):
                tool = pt.PublishableTool(
                    name="mytool",
                    description="",
                    source_dir=tool_dir,
                    rel_source_dir="mytool",
                    include=[bad_inc],
                    overlay=None,
                    exclude=list(pt.DEFAULT_EXCLUDES),
                )
                with self.assertRaises(pt.ManifestError):
                    pt.stage_tool(tool, stage, cfg)

            # Symlink pointing outside source_dir
            escape_link = tool_dir / "escape.txt"
            escape_link.symlink_to(root / "secret.txt")
            tool_sym = pt.PublishableTool(
                name="mytool",
                description="",
                source_dir=tool_dir,
                rel_source_dir="mytool",
                include=["escape.txt"],
                overlay=None,
                exclude=list(pt.DEFAULT_EXCLUDES),
            )
            with self.assertRaises(pt.ManifestError):
                pt.stage_tool(tool_sym, stage, cfg)

            for bad_overlay in ("../outside", "/tmp", "."):
                tool_ov = pt.PublishableTool(
                    name="mytool",
                    description="",
                    source_dir=tool_dir,
                    rel_source_dir="mytool",
                    include=[],
                    overlay=bad_overlay,
                    exclude=list(pt.DEFAULT_EXCLUDES),
                )
                with self.assertRaises(pt.ManifestError):
                    pt.stage_tool(tool_ov, stage, cfg)

    def test_overlay_auto_exclude_collisions_circular_symlinks_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = src / "nested-target"  # target_repo nested inside source_repo
            stage = root / "stage"
            tool_dir = src / "alpha"
            (tool_dir / "inc" / "sub").mkdir(parents=True)
            (tool_dir / "publish" / "item").mkdir(parents=True)
            (tool_dir / "publish" / "dir_to_file").mkdir(parents=True)
            (src / "node_modules" / "ignored").mkdir(parents=True)
            dst.mkdir(parents=True)

            # Publish.json inside pruned dir and nested target_repo must be ignored.
            (src / "node_modules" / "ignored" / "publish.json").write_text(
                json.dumps({"name": "ignored-nm", "include": []}),
                encoding="utf-8",
            )
            (dst / "already" / "publish.json").parent.mkdir(parents=True)
            (dst / "already" / "publish.json").write_text(
                json.dumps({"name": "ignored-target", "include": []}),
                encoding="utf-8",
            )

            # Tool files: include "." with overlay "publish", file-vs-dir collisions, and circular symlink.
            (tool_dir / "publish.json").write_text(
                json.dumps(
                    {
                        "name": "alpha",
                        "description": "Alpha tool",
                        "include": ["."],
                        "overlay": "publish",
                    }
                ),
                encoding="utf-8",
            )
            (tool_dir / "inc" / "keep.txt").write_text("base", encoding="utf-8")
            (tool_dir / "inc" / "sub" / "loop").symlink_to(tool_dir / "inc")
            # Collision 1: include has file 'item', overlay has dir 'item/nested.txt'
            (tool_dir / "item").write_text("file", encoding="utf-8")
            (tool_dir / "publish" / "item" / "nested.txt").write_text("dir-wins", encoding="utf-8")
            # Collision 2: include has dir 'dir_to_file/a.txt', overlay has file 'dir_to_file'
            (tool_dir / "dir_to_file").mkdir()
            (tool_dir / "dir_to_file" / "a.txt").write_text("old", encoding="utf-8")
            (tool_dir / "publish" / "dir_to_file").unlink() if (tool_dir / "publish" / "dir_to_file").is_file() else (tool_dir / "publish" / "dir_to_file").rmdir()
            (tool_dir / "publish" / "dir_to_file").write_text("file-wins", encoding="utf-8")

            cfg = pt.Config(source_repo=src, target_repo=dst)
            tools = pt.discover_tools(cfg)
            self.assertEqual([t.name for t in tools], ["alpha"])

            pt.stage_tool(tools[0], stage, cfg)
            self.assertFalse((stage / "publish").exists())
            self.assertFalse((stage / "publish.json").exists())
            self.assertEqual((stage / "inc" / "keep.txt").read_text(encoding="utf-8"), "base")
            self.assertEqual((stage / "item" / "nested.txt").read_text(encoding="utf-8"), "dir-wins")
            self.assertEqual((stage / "dir_to_file").read_text(encoding="utf-8"), "file-wins")

            # Verify mode change detection in files_equal / compute_delta
            target_alpha = dst / "alpha"
            target_alpha.mkdir(parents=True)
            (target_alpha / "inc" / "sub").mkdir(parents=True)
            (target_alpha / "inc" / "keep.txt").write_text("base", encoding="utf-8")
            (target_alpha / "item").mkdir()
            (target_alpha / "item" / "nested.txt").write_text("dir-wins", encoding="utf-8")
            (target_alpha / "dir_to_file").write_text("file-wins", encoding="utf-8")
            status, delta = pt.compute_delta(tools[0], stage, dst)
            self.assertEqual(status, "UP TO DATE")
            self.assertFalse(delta.has_changes)

            # Flip executable bit on staged file
            keep_staged = stage / "inc" / "keep.txt"
            keep_staged.chmod(keep_staged.stat().st_mode | stat.S_IXUSR)
            status2, delta2 = pt.compute_delta(tools[0], stage, dst)
            self.assertEqual(status2, "CHANGED")
            self.assertEqual(delta2.modified, ["inc/keep.txt"])


class TestNoslopAndReadme(unittest.TestCase):
    def test_noslop_optional_and_explicit_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            src = root / "src"
            dst = root / "dst"
            stage = root / "stage"
            tool_dir = src / "demo"
            tool_dir.mkdir(parents=True)
            dst.mkdir()

            plan_data = {"type": "readme", "name": "demo", "sections": [{"id": "tools", "blocks": [{"type": "table", "columns": ["Tool", "Description", "Download"], "rows": [["a", "b", "c"]]}]}]}
            (tool_dir / "README.noslop.json").write_text(json.dumps(plan_data), encoding="utf-8")
            (tool_dir / "README.md").write_text("# demo\n", encoding="utf-8")
            tool = pt.PublishableTool(
                name="demo",
                description="Demo",
                source_dir=tool_dir,
                rel_source_dir="demo",
                include=["README.noslop.json", "README.md"],
                overlay=None,
                exclude=list(pt.DEFAULT_EXCLUDES),
            )

            # Explicit missing script fails loud
            cfg_bad_explicit = pt.Config(
                source_repo=src,
                target_repo=dst,
                noslop_readme_script=root / "missing-noslop",
                noslop_explicit=True,
            )
            with self.assertRaises(RuntimeError):
                pt.stage_tool(tool, stage, cfg_bad_explicit)

            # Explicit failing script fails loud
            bad_script = root / "fail-noslop.sh"
            bad_script.write_text("#!/usr/bin/env bash\necho boom >&2\nexit 1\n", encoding="utf-8")
            bad_script.chmod(0o755)
            cfg_fail_script = pt.Config(
                source_repo=src,
                target_repo=dst,
                noslop_readme_script=bad_script,
                noslop_explicit=True,
            )
            with self.assertRaises(RuntimeError):
                pt.stage_tool(tool, stage, cfg_fail_script)

            # Target README.noslop.json must NOT be mutated before checking noslop availability
            target_plan = dst / "README.noslop.json"
            orig_target_plan = json.dumps(plan_data, indent=2) + "\n"
            target_plan.write_text(orig_target_plan, encoding="utf-8")
            (dst / "demo").mkdir()
            with self.assertRaises(RuntimeError):
                pt.update_target_readme(cfg_bad_explicit, [tool])
            self.assertEqual(target_plan.read_text(encoding="utf-8"), orig_target_plan)

            # Unconfigured absent noslop skips stage rebuild with stderr notice and falls back to markers
            target_readme = dst / "README.md"
            target_readme.write_text(
                "# Repo\n\n<!-- TOOLS_TABLE_START -->\nold\n<!-- TOOLS_TABLE_END -->\n",
                encoding="utf-8",
            )
            cfg_absent = pt.Config(
                source_repo=src,
                target_repo=dst,
                github_repo="owner/tools",
                noslop_readme_script=None,
                noslop_explicit=False,
            )
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf):
                    pt.stage_tool(tool, stage, cfg_absent)
                self.assertIn("skipping README.md rebuild", stderr_buf.getvalue())

                stderr_buf2 = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf2):
                    updated = pt.update_target_readme(cfg_absent, [tool])
                self.assertEqual(updated, ["README.md"])
                self.assertEqual(target_plan.read_text(encoding="utf-8"), orig_target_plan)
                self.assertIn("[demo](https://github.com/owner/tools/tree/main/demo)", target_readme.read_text(encoding="utf-8"))

    def test_readme_escaping_bad_markers_existing_desc_and_empty_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            dst.mkdir()
            cfg = pt.Config(source_repo=src, target_repo=dst, github_repo="org/repo")

            tool_pipe = pt.PublishableTool(
                name="piper",
                description="Line one\nLine two | with pipe",
                source_dir=src / "piper",
                rel_source_dir="piper",
                include=[],
                overlay=None,
                exclude=[],
            )
            (dst / "piper").mkdir()
            (dst / "legacy").mkdir()
            readme = dst / "README.md"
            readme.write_text(
                "# Tools\n\n<!-- TOOLS_TABLE_START -->\n"
                "| [legacy](https://github.com/org/repo/tree/main/legacy) | Keep this legacy desc | [legacy.zip](x) |\n"
                "<!-- TOOLS_TABLE_END -->\n",
                encoding="utf-8",
            )
            pt.update_target_readme(cfg, [tool_pipe])
            rendered = readme.read_text(encoding="utf-8")
            self.assertIn("Line one Line two \\| with pipe", rendered)
            self.assertIn("Keep this legacy desc", rendered)

            # Reversed markers are ignored without corrupting the file
            reversed_text = "<!-- TOOLS_TABLE_END -->\nkeep\n<!-- TOOLS_TABLE_START -->\n"
            readme.write_text(reversed_text, encoding="utf-8")
            self.assertEqual(pt.update_target_readme(cfg, [tool_pipe]), [])
            self.assertEqual(readme.read_text(encoding="utf-8"), reversed_text)

            # Empty rows guarded for README.noslop.json and marker mode
            empty_dst = root / "empty_dst"
            empty_dst.mkdir()
            empty_cfg = pt.Config(source_repo=src, target_repo=empty_dst, github_repo="org/repo")
            marker_readme = empty_dst / "README.md"
            marker_readme.write_text(
                "<!-- TOOLS_TABLE_START -->\n<!-- TOOLS_TABLE_END -->\n",
                encoding="utf-8",
            )
            pt.update_target_readme(empty_cfg, [])
            self.assertIn("_No tools published yet._", marker_readme.read_text(encoding="utf-8"))

            fake_noslop = root / "noslop.sh"
            fake_noslop.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            fake_noslop.chmod(0o755)
            plan_path = empty_dst / "README.noslop.json"
            plan_orig = '{"type": "readme", "sections": []}\n'
            plan_path.write_text(plan_orig, encoding="utf-8")
            empty_noslop_cfg = pt.Config(
                source_repo=src,
                target_repo=empty_dst,
                github_repo="org/repo",
                noslop_readme_script=fake_noslop,
                noslop_explicit=True,
            )
            self.assertEqual(pt.update_target_readme(empty_noslop_cfg, []), [])
            self.assertEqual(plan_path.read_text(encoding="utf-8"), plan_orig)


class TestCatalogAndGitPublish(unittest.TestCase):
    def test_catalog_prefix_collision_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            (src / "foo").mkdir(parents=True)
            (src / "foo-bar").mkdir(parents=True)
            (src / "other" / "foo").mkdir(parents=True)
            dst.mkdir()

            catalog = src / "catalog.jsonl"
            entries = [
                {"id": "foo-entry", "doc": "foo/README.md"},
                {"id": "foo-bar-entry", "doc": "foo-bar/README.md"},
                {"id": "other-foo-entry", "doc": "other/foo/README.md"},
                {"id": "foo-abs", "doc": str(src / "foo" / "docs" / "guide.md")},
            ]
            catalog.write_text(
                "\n".join(json.dumps(e) for e in entries) + "\n",
                encoding="utf-8",
            )
            cfg = pt.Config(
                source_repo=src,
                target_repo=dst,
                github_repo="owner/tools",
                catalog_path=catalog,
            )
            tool_foo = pt.PublishableTool(
                name="foo",
                description="Foo",
                source_dir=src / "foo",
                rel_source_dir="foo",
                include=[],
                overlay=None,
                exclude=[],
            )
            updated = pt.update_catalog(cfg, [tool_foo], "abc1234")
            self.assertEqual(updated, ["foo-entry", "foo-abs"])

            parsed = [json.loads(line) for line in catalog.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertIn("published", parsed[0])
            self.assertNotIn("published", parsed[1])
            self.assertNotIn("published", parsed[2])
            self.assertIn("published", parsed[3])
            self.assertEqual(parsed[0]["published"]["last_commit"], "abc1234")
            leftover_tmps = [p for p in src.iterdir() if p.name.startswith(".catalog.jsonl.")]
            self.assertEqual(leftover_tmps, [])

    def _setup_git_repos(self, root: Path):
        src = root / "src"
        bare = root / "remote.git"
        dst = root / "dst"
        other = root / "other"
        src.mkdir()
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare), str(dst)], check=True, capture_output=True)
        _init_git_identity(dst)
        _git(dst, "checkout", "-B", "main")
        (dst / "README.md").write_text(
            "# Public\n\n<!-- TOOLS_TABLE_START -->\n_No tools published yet._\n<!-- TOOLS_TABLE_END -->\n",
            encoding="utf-8",
        )
        _git(dst, "add", "README.md")
        _git(dst, "commit", "-m", "Initial commit")
        _git(dst, "push", "-u", "origin", "main")
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True)
        _init_git_identity(other)
        _git(other, "checkout", "main")
        return src, bare, dst, other

    def test_end_to_end_publish_pull_restage_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            src, bare, dst, other = self._setup_git_repos(root)

            # Create two tools in src: 'mytool' (valid) and 'broken' (missing include)
            tool_dir = src / "mytool"
            tool_dir.mkdir()
            (tool_dir / "publish.json").write_text(
                json.dumps(
                    {
                        "name": "mytool",
                        "description": "My test tool",
                        "include": ["run.sh"],
                    }
                ),
                encoding="utf-8",
            )
            (tool_dir / "run.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
            (tool_dir / "run.sh").chmod(0o755)

            broken_dir = src / "broken"
            broken_dir.mkdir()
            (broken_dir / "publish.json").write_text(
                json.dumps(
                    {
                        "name": "broken",
                        "description": "Broken tool",
                        "include": ["does-not-exist.txt"],
                    }
                ),
                encoding="utf-8",
            )

            # Unknown tool fails BEFORE staging unrelated broken tool!
            env = _clean_env(home)
            with mock.patch.dict(os.environ, env, clear=True):
                buf_err = io.StringIO()
                with contextlib.redirect_stderr(buf_err):
                    rc_unknown = pt.main(
                        ["--source", str(src), "--target", str(dst), "--diff", "no-such-tool"]
                    )
                self.assertEqual(rc_unknown, 1)
                self.assertIn("Unknown tool: no-such-tool", buf_err.getvalue())

                buf_err = io.StringIO()
                with contextlib.redirect_stderr(buf_err):
                    rc_unknown_pos = pt.main(
                        ["--source", str(src), "--target", str(dst), "no-such-tool"]
                    )
                self.assertEqual(rc_unknown_pos, 1)
                self.assertIn("Unknown tool(s): no-such-tool", buf_err.getvalue())

                # Dry-run on healthy tool does not touch target repo or fail on 'broken'
                buf_out = io.StringIO()
                with contextlib.redirect_stdout(buf_out):
                    rc_dry = pt.main(
                        ["--source", str(src), "--target", str(dst), "--dry-run", "mytool"]
                    )
                self.assertEqual(rc_dry, 0)
                self.assertIn("Dry run:", buf_out.getvalue())
                self.assertFalse((dst / "mytool").exists())

                # Dirty tree refusal
                (dst / "dirty.txt").write_text("uncommitted", encoding="utf-8")
                buf_err = io.StringIO()
                with contextlib.redirect_stderr(buf_err):
                    rc_dirty = pt.main(
                        ["--source", str(src), "--target", str(dst), "-y", "mytool"]
                    )
                self.assertEqual(rc_dirty, 1)
                self.assertIn("uncommitted changes", buf_err.getvalue())
                (dst / "dirty.txt").unlink()

                # Wrong branch refusal
                _git(dst, "checkout", "-b", "feature")
                buf_err = io.StringIO()
                with contextlib.redirect_stderr(buf_err):
                    rc_branch = pt.main(
                        ["--source", str(src), "--target", str(dst), "-y", "mytool"]
                    )
                self.assertEqual(rc_branch, 1)
                self.assertIn("expected 'main'", buf_err.getvalue())
                _git(dst, "checkout", "main")

                # EOFError during confirmation cancels cleanly
                buf_out = io.StringIO()
                with contextlib.redirect_stdout(buf_out), mock.patch("builtins.input", side_effect=EOFError):
                    rc_eof = pt.main(
                        ["--source", str(src), "--target", str(dst), "mytool"]
                    )
                self.assertEqual(rc_eof, 0)
                self.assertIn("Cancelled.", buf_out.getvalue())
                self.assertFalse((dst / "mytool").exists())

                # Remote advances before publish: pull moves HEAD and re-computes delta!
                (other / "mytool").mkdir()
                (other / "mytool" / "run.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
                (other / "mytool" / "run.sh").chmod(0o755)
                (other / "mytool" / "extra.txt").write_text("remote-only\n", encoding="utf-8")
                _git(other, "add", "mytool")
                _git(other, "commit", "-m", "Add mytool from elsewhere")
                _git(other, "push", "origin", "main")

                # Now publishing 'mytool' (with duplicate positional name!) pulls, re-stages/re-computes delta,
                # removes extra.txt, updates README.md, pushes, and updates catalog.
                catalog = src / "catalog.jsonl"
                catalog.write_text(
                    json.dumps({"id": "mytool", "doc": "mytool/README.md"}) + "\n",
                    encoding="utf-8",
                )
                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf):
                    rc_pub = pt.main(
                        [
                            "--source", str(src),
                            "--target", str(dst),
                            "--repo", "demo/tools",
                            "--catalog", str(catalog),
                            "-y",
                            "mytool",
                            "mytool",
                        ]
                    )
                self.assertEqual(rc_pub, 0)
                stdout_text = out_buf.getvalue()
                self.assertIn("- extra.txt", stdout_text)
                self.assertIn("[CHANGED: -1]", stdout_text)
                self.assertFalse((dst / "mytool" / "extra.txt").exists())
                self.assertIn("[mytool](https://github.com/demo/tools/tree/main/mytool)", (dst / "README.md").read_text(encoding="utf-8"))

                # Verify push reached bare remote
                _git(other, "pull", "--ff-only", "origin", "main")
                self.assertFalse((other / "mytool" / "extra.txt").exists())
                self.assertTrue((other / "mytool" / "run.sh").is_file())

                # Corrupted catalog after push still reports push success
                (tool_dir / "run.sh").write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
                catalog.write_text("{corrupt jsonl\n", encoding="utf-8")
                out_buf2 = io.StringIO()
                err_buf2 = io.StringIO()
                with contextlib.redirect_stdout(out_buf2), contextlib.redirect_stderr(err_buf2):
                    rc_pub2 = pt.main(
                        [
                            "--source", str(src),
                            "--target", str(dst),
                            "--repo", "demo/tools",
                            "--catalog", str(catalog),
                            "-y",
                            "mytool",
                        ]
                    )
                self.assertEqual(rc_pub2, 0)
                self.assertIn("Pushed.", out_buf2.getvalue())
                self.assertIn("Warning: push succeeded", err_buf2.getvalue())

                # Simulate pull failure with diverged local commit
                _git(other, "pull", "--ff-only", "origin", "main")
                (other / "mytool" / "run.sh").write_text("#!/bin/sh\necho remote-v3\n", encoding="utf-8")
                _git(other, "add", "mytool/run.sh")
                _git(other, "commit", "-m", "Remote advance")
                _git(other, "push", "origin", "main")
                (dst / "diverge.txt").write_text("x\n", encoding="utf-8")
                _git(dst, "add", "diverge.txt")
                _git(dst, "commit", "-m", "Local diverge")
                err_buf3 = io.StringIO()
                out_buf3 = io.StringIO()
                with contextlib.redirect_stdout(out_buf3), contextlib.redirect_stderr(err_buf3):
                    rc_diverge = pt.main(
                        [
                            "--source", str(src),
                            "--target", str(dst),
                            "--repo", "demo/tools",
                            "-y",
                            "mytool",
                        ]
                    )
                self.assertEqual(rc_diverge, 1)
                self.assertIn("Recovery:", err_buf3.getvalue())


class TestTuiViewportAndInstaller(unittest.TestCase):
    def test_compute_viewport(self) -> None:
        self.assertEqual(pt.compute_viewport(0, 0, 0, 5), 0)
        self.assertEqual(pt.compute_viewport(10, 3, 0, 0), 0)
        self.assertEqual(pt.compute_viewport(10, 0, 0, 5), 0)
        self.assertEqual(pt.compute_viewport(10, 4, 0, 5), 0)
        self.assertEqual(pt.compute_viewport(10, 5, 0, 5), 1)
        self.assertEqual(pt.compute_viewport(10, 9, 1, 5), 5)
        self.assertEqual(pt.compute_viewport(10, 2, 5, 5), 2)
        self.assertEqual(pt.compute_viewport(3, 2, 2, 5), 0)

    def test_safe_addnstr_guards_bounds(self) -> None:
        class FakeWin:
            def __init__(self, h: int, w: int) -> None:
                self.h = h
                self.w = w
                self.calls: list[tuple[int, int, str, int, int]] = []

            def getmaxyx(self) -> tuple[int, int]:
                return (self.h, self.w)

            def addnstr(self, y: int, x: int, text: str, limit: int, attr: int) -> None:
                self.calls.append((y, x, text, limit, attr))

        win = FakeWin(10, 20)
        pt._safe_addnstr(win, -1, 0, "skip", 10, 0)
        pt._safe_addnstr(win, 10, 0, "skip", 10, 0)
        pt._safe_addnstr(win, 0, 20, "skip", 10, 0)
        self.assertEqual(win.calls, [])

        # Bottom-right corner guard clips limit by 1 on last row
        pt._safe_addnstr(win, 9, 1, "help text", 19, 0)
        self.assertEqual(win.calls[-1], (9, 1, "help text", 18, 0))

    def test_installer_copy_in_place_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            env = {
                "HOME": str(fake_home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            # Default copy install
            res = subprocess.run(
                ["bash", str(INSTALL_SCRIPT)],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("~/.local/bin is not on your PATH", res.stdout)
            installed_bin = fake_home / ".local" / "bin" / "publish-tool"
            copied_script = fake_home / ".local" / "share" / "publish-tool" / "publish-tool"
            self.assertTrue(installed_bin.is_symlink())
            self.assertEqual(installed_bin.resolve(), copied_script.resolve())
            self.assertTrue((fake_home / ".local" / "share" / "publish-tool" / "templates" / "release.yml").is_file())

            # Uninstall
            subprocess.run(
                ["bash", str(INSTALL_SCRIPT), "--uninstall"],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertFalse(installed_bin.exists())
            self.assertFalse((fake_home / ".local" / "share" / "publish-tool").exists())

            # In-place install
            subprocess.run(
                ["bash", str(INSTALL_SCRIPT), "--in-place"],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertTrue(installed_bin.is_symlink())
            self.assertEqual(installed_bin.resolve(), SCRIPT_PATH.resolve())

    def test_grouped_noslop_readme_tables_and_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            dst.mkdir()

            fake_noslop = root / "fake-noslop.sh"
            fake_noslop.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_noslop.chmod(0o755)

            plan_data = {
                "type": "readme",
                "name": "tools",
                "sections": [
                    {
                        "id": "tools",
                        "blocks": [
                            {
                                "type": "table",
                                "columns": ["Tool", "Description", "Download"],
                                "rows": [],
                            }
                        ],
                    }
                ],
            }
            (dst / "README.noslop.json").write_text(json.dumps(plan_data), encoding="utf-8")
            for name in ("alpha", "beta", "gamma"):
                (dst / name).mkdir()

            tools = [
                pt.PublishableTool(
                    name="alpha",
                    description="Alpha tool",
                    source_dir=src / "alpha",
                    rel_source_dir="alpha",
                    include=[],
                    overlay=None,
                    exclude=[],
                    group="Security",
                ),
                pt.PublishableTool(
                    name="beta",
                    description="Beta tool",
                    source_dir=src / "beta",
                    rel_source_dir="beta",
                    include=[],
                    overlay=None,
                    exclude=[],
                    group="Workflows",
                ),
                pt.PublishableTool(
                    name="gamma",
                    description="Gamma tool",
                    source_dir=src / "gamma",
                    rel_source_dir="gamma",
                    include=[],
                    overlay=None,
                    exclude=[],
                    group=None,
                ),
            ]
            cfg = pt.Config(
                source_repo=src,
                target_repo=dst,
                github_repo="demo/tools",
                noslop_readme_script=fake_noslop,
                noslop_explicit=True,
            )
            updated = pt.update_target_readme(cfg, tools)
            self.assertIn("README.noslop.json", updated)

            updated_plan = json.loads((dst / "README.noslop.json").read_text(encoding="utf-8"))
            tbl = updated_plan["sections"][0]["blocks"][0]
            self.assertNotIn("rows", tbl)
            self.assertEqual([g["name"] for g in tbl["groups"]], ["Security", "Workflows", "Other"])
            self.assertEqual(len(tbl["groups"][0]["rows"]), 1)

            # Re-extracting descriptions and groups from grouped table preserves metadata
            descs, groups, order = pt.extract_existing_table_meta(dst)
            self.assertEqual(descs["alpha"], "Alpha tool")
            self.assertEqual(groups["alpha"], "Security")
            self.assertEqual(groups["beta"], "Workflows")
            self.assertEqual(order, ["Security", "Workflows", "Other"])

    def test_commit_and_push_catalog_isolates_unrelated_dirty_and_staged_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare_src = root / "src-remote.git"
            src = root / "src"
            dst = root / "dst"
            dst.mkdir()

            subprocess.run(["git", "init", "--bare", str(bare_src)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare_src), str(src)], check=True, capture_output=True)
            _init_git_identity(src)
            _git(src, "checkout", "-B", "main")
            catalog = src / "toolbox" / "catalog.jsonl"
            catalog.parent.mkdir(parents=True)
            catalog.write_text('{"id":"alpha","doc":"toolbox/alpha/README.md"}\n', encoding="utf-8")
            (src / "other.txt").write_text("v1\n", encoding="utf-8")
            _git(src, "add", "toolbox/catalog.jsonl", "other.txt")
            _git(src, "commit", "-m", "init")
            _git(src, "push", "-u", "origin", "main")

            # Leave an unrelated unstaged modification in src
            (src / "other.txt").write_text("dirty-unstaged\n", encoding="utf-8")
            catalog.write_text(
                '{"id":"alpha","doc":"toolbox/alpha/README.md","published":{"last_commit":"deadbee"}}\n',
                encoding="utf-8",
            )

            cfg = pt.Config(
                source_repo=src,
                target_repo=dst,
                github_repo="owner/tools",
                catalog_path=catalog,
                commit_catalog=True,
            )
            committed, note = pt.commit_and_push_catalog(cfg, ["alpha"], "deadbee")
            self.assertTrue(committed)
            self.assertIn("committed and pushed toolbox/catalog.jsonl", note)
            # Unrelated dirty file stays unstaged and untouched
            status = _git(src, "status", "--porcelain").strip()
            self.assertEqual(status, "M other.txt")
            # Remote has the catalog commit
            remote_msg = _git(bare_src, "log", "-1", "--pretty=%s", "main").strip()
            self.assertEqual(remote_msg, "catalog: record publish of alpha (deadbee)")

            # When another file IS staged, skip auto-commit rather than mixing commits
            _git(src, "add", "other.txt")
            catalog.write_text(
                '{"id":"alpha","doc":"toolbox/alpha/README.md","published":{"last_commit":"cafebab"}}\n',
                encoding="utf-8",
            )
            committed2, note2 = pt.commit_and_push_catalog(cfg, ["alpha"], "cafebab")
            self.assertFalse(committed2)
            self.assertIn("unrelated staged files: other.txt", note2)


if __name__ == "__main__":
    unittest.main()

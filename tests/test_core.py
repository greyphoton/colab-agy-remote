"""Automated verification suite for colab-agy-remote."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.agy_manager import detect_remote_control_command, merge_agy_settings  # noqa: E402
from lib.config import load_config, resolve_storage_backend  # noqa: E402
from lib.keyring_dbus import parse_keyring_output  # noqa: E402
from lib.rclone_storage import (  # noqa: E402
    build_exclude_args,
    decode_rclone_config,
    detect_remote_name,
    write_rclone_config,
)
from lib.state_sync import (  # noqa: E402
    backup_to_drive,
    create_snapshot,
    list_snapshots,
    restore_from_drive,
    restore_snapshot,
)


class TestConfigAndSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.workspace = self.base / "workspace"
        self.drive_mount = self.base / "drive" / "MyDrive"
        self.runtime = self.base / "run"

        self.home.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.drive_mount.mkdir(parents=True)
        self.runtime.mkdir(parents=True)

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "COLAB_AGY_HOME": str(self.home),
                "COLAB_AGY_WORKSPACE": str(self.workspace),
                "COLAB_AGY_DRIVE_MOUNT": str(self.drive_mount),
                "COLAB_AGY_DRIVE_FOLDER": "test-session",
                "COLAB_AGY_RUNTIME_DIR": str(self.runtime),
                "COLAB_AGY_SESSION_NAME": "unit-test-session",
                "COLAB_AGY_DEVICE_NAME": "unit-test-device",
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_load_config_and_env_file(self) -> None:
        cfg = load_config(repo_root=REPO_ROOT)
        self.assertEqual(cfg.session_name, "unit-test-session")
        self.assertEqual(cfg.device_name, "unit-test-device")
        self.assertEqual(cfg.paths.drive_root, self.drive_mount / "test-session")

        cfg.add_env_export("DBUS_SESSION_BUS_ADDRESS", "unix:path=/tmp/test.sock")
        cfg.write_env_file()
        cfg.install_shell_hooks()

        env_text = cfg.paths.env_file.read_text(encoding="utf-8")
        self.assertIn("DBUS_SESSION_BUS_ADDRESS=", env_text)
        self.assertIn("COLAB_AGY_SESSION_NAME=", env_text)

        bashrc = (self.home / ".bashrc").read_text(encoding="utf-8")
        self.assertIn("# colab-agy-remote runtime env", bashrc)

        # Idempotent shell hook install
        cfg.install_shell_hooks()
        self.assertEqual(
            (self.home / ".bashrc").read_text(encoding="utf-8").count("# colab-agy-remote runtime env"),
            1,
        )

    def test_backup_and_restore_roundtrip_respects_syncignore(self) -> None:
        cfg = load_config(repo_root=REPO_ROOT)

        # Populate $HOME state (~/.gemini conversations/brain/cache, keyring, .gitconfig)
        (self.home / ".gemini" / "antigravity-cli" / "cache").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity-cli" / "settings.json").write_text(
            '{"customFlag": true}\n', encoding="utf-8"
        )
        (self.home / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json").write_text(
            '{"/workspace": "conv-123"}\n', encoding="utf-8"
        )
        (self.home / ".gemini" / "antigravity" / "conversations").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity" / "conversations" / "conv-123.pb").write_bytes(b"conv-data")
        (self.home / ".gemini" / "antigravity" / "brain" / "conv-123").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity" / "brain" / "conv-123" / "transcript.jsonl").write_text(
            '{"role":"user","text":"hello"}\n', encoding="utf-8"
        )
        (self.home / ".gemini" / "antigravity" / "crashes").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity" / "crashes" / "dump.dmp").write_bytes(b"ignore")
        (self.home / ".local" / "share" / "keyrings").mkdir(parents=True)
        (self.home / ".local" / "share" / "keyrings" / "login.keyring").write_text(
            "mock-encrypted-keyring-data", encoding="utf-8"
        )
        (self.home / ".gitconfig").write_text("[user]\n\tname = Test\n", encoding="utf-8")

        # Populate /workspace including ignored folders
        (self.workspace / "app.py").write_text("print('hello colab')\n", encoding="utf-8")
        (self.workspace / "node_modules" / "pkg").mkdir(parents=True)
        (self.workspace / "node_modules" / "pkg" / "index.js").write_text("// ignore me", encoding="utf-8")
        (self.workspace / ".venv" / "bin").mkdir(parents=True)
        (self.workspace / ".venv" / "bin" / "python").write_text("binary", encoding="utf-8")

        # Backup to Drive
        b_res = backup_to_drive(cfg, reason="unit-test")
        self.assertTrue(b_res["ok"])
        self.assertTrue((cfg.paths.drive_workspace / "app.py").is_file())
        self.assertFalse((cfg.paths.drive_workspace / "node_modules").exists())
        self.assertFalse((cfg.paths.drive_workspace / ".venv").exists())
        self.assertTrue((cfg.paths.drive_metadata / "last_session.json").is_file())

        # Simulate brand-new Colab session with wiped local $HOME and /workspace
        for child in list(self.home.iterdir()):
            if child.is_dir():
                import shutil

                shutil.rmtree(child)
            else:
                child.unlink()
        for child in list(self.workspace.iterdir()):
            if child.is_dir():
                import shutil

                shutil.rmtree(child)
            else:
                child.unlink()

        # Restore from Drive
        r_res = restore_from_drive(cfg)
        self.assertTrue(r_res["ok"])
        self.assertEqual(
            (self.home / ".local" / "share" / "keyrings" / "login.keyring").read_text(encoding="utf-8"),
            "mock-encrypted-keyring-data",
        )
        self.assertIn(
            "customFlag",
            (self.home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "conv-123",
            (self.home / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json").read_text(
                encoding="utf-8"
            ),
        )
        self.assertEqual(
            (self.home / ".gemini" / "antigravity" / "conversations" / "conv-123.pb").read_bytes(),
            b"conv-data",
        )
        self.assertIn(
            "hello",
            (self.home / ".gemini" / "antigravity" / "brain" / "conv-123" / "transcript.jsonl").read_text(
                encoding="utf-8"
            ),
        )
        self.assertFalse((self.home / ".gemini" / "antigravity" / "crashes" / "dump.dmp").exists())
        self.assertEqual(
            (self.workspace / "app.py").read_text(encoding="utf-8"),
            "print('hello colab')\n",
        )

    def test_snapshots_create_prune_and_restore(self) -> None:
        cfg = load_config(repo_root=REPO_ROOT)
        cfg.raw["sync"]["max_snapshots"] = 2

        (self.home / ".gitconfig").write_text("[user]\n\tname = Original\n", encoding="utf-8")
        s1 = create_snapshot(cfg, label="v1")
        self.assertTrue(s1.is_file())

        (self.home / ".gitconfig").write_text("[user]\n\tname = Modified\n", encoding="utf-8")
        s2 = create_snapshot(cfg, label="v2")
        s3 = create_snapshot(cfg, label="v3")

        snaps = list_snapshots(cfg)
        self.assertLessEqual(len(snaps), 2)
        self.assertIn(s3, snaps)

        # Restore s2 and verify .gitconfig contents
        restored = restore_snapshot(cfg, s2)
        self.assertTrue(any(".gitconfig" in item for item in restored))
        self.assertIn("Modified", (self.home / ".gitconfig").read_text(encoding="utf-8"))

    def test_merge_agy_settings_preserves_user_edits(self) -> None:
        cfg = load_config(repo_root=REPO_ROOT)
        settings_dir = self.home / ".gemini" / "antigravity-cli"
        settings_dir.mkdir(parents=True)
        settings_file = settings_dir / "settings.json"
        settings_file.write_text(
            json.dumps(
                {
                    "allowNonWorkspaceAccess": False,
                    "trustedWorkspaces": ["/custom/path"],
                    "myPersonalSetting": 42,
                }
            ),
            encoding="utf-8",
        )

        merged_path = merge_agy_settings(cfg)
        merged = json.loads(merged_path.read_text(encoding="utf-8"))
        # User's explicit False must NOT be overwritten
        self.assertFalse(merged["allowNonWorkspaceAccess"])
        self.assertEqual(merged["myPersonalSetting"], 42)
        # Workspace & device name should be merged in cleanly
        self.assertIn("/custom/path", merged["trustedWorkspaces"])
        self.assertIn(str(self.workspace), merged["trustedWorkspaces"])
        self.assertEqual(merged["cliRemoteControlHostname"], "unit-test-device")

    def test_parse_keyring_output(self) -> None:
        sample = (
            "GNOME_KEYRING_CONTROL=/run/user/0/keyring\n"
            "SSH_AUTH_SOCK=/run/user/0/keyring/ssh\n"
            "IGNORED_LINE\n"
        )
        parsed = parse_keyring_output(sample)
        self.assertEqual(parsed["GNOME_KEYRING_CONTROL"], "/run/user/0/keyring")
        self.assertEqual(parsed["SSH_AUTH_SOCK"], "/run/user/0/keyring/ssh")
        self.assertNotIn("IGNORED_LINE", parsed)

    def test_detect_remote_control_command(self) -> None:
        fake_serve = subprocess.CompletedProcess(
            args=["agy"], returncode=0, stdout="Subcommands:\n  serve  Run foreground bridge\n", stderr=""
        )
        with mock.patch("subprocess.run", return_value=fake_serve):
            cmd = detect_remote_control_command("/usr/bin/agy", "my-colab")
            self.assertEqual(cmd, ["/usr/bin/agy", "remote-control", "serve", "--name", "my-colab"])

        fake_no_serve = subprocess.CompletedProcess(
            args=["agy"], returncode=0, stdout="Subcommands:\n  start\n  stop\n", stderr=""
        )
        fake_flag = subprocess.CompletedProcess(
            args=["agy"], returncode=0, stdout="Flags:\n  --remote-control  Enable remote\n", stderr=""
        )
        with mock.patch("subprocess.run", side_effect=[fake_no_serve, fake_flag]):
            cmd = detect_remote_control_command("/usr/bin/agy", "my-colab")
            self.assertEqual(cmd, ["/usr/bin/agy", "--remote-control"])

    def test_bootstrap_dry_run_cli(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "bootstrap.py"), "--dry-run"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("[dry-run] Session: unit-test-session", proc.stdout)
        status = json.loads((self.runtime / "status.json").read_text(encoding="utf-8"))
        self.assertTrue(status["dry_run"])

    def test_colab_notebook_valid_json_and_python_syntax(self) -> None:
        nb_path = REPO_ROOT / "notebooks" / "launch_session.ipynb"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        self.assertEqual(nb["nbformat"], 4)
        code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
        self.assertGreaterEqual(len(code_cells), 3)

        for idx, cell in enumerate(code_cells):
            lines = []
            for raw_line in cell["source"]:
                stripped = raw_line.lstrip()
                if stripped.startswith("!"):
                    # Replace Colab shell magic with a syntactically valid pass statement
                    indent = raw_line[: len(raw_line) - len(stripped)]
                    lines.append(f"{indent}pass\n")
                else:
                    lines.append(raw_line)
            ast.parse("".join(lines), filename=f"launch_session.ipynb#cell{idx}")

    def test_rclone_config_decode_and_backend_resolution(self) -> None:
        import base64

        sample_ini = "[my_personal_drive]\ntype = drive\nscope = drive.file\ntoken = {\"access_token\":\"x\"}\n"
        b64 = base64.b64encode(sample_ini.encode("utf-8")).decode("ascii")

        self.assertEqual(decode_rclone_config(b64), sample_ini)
        self.assertEqual(decode_rclone_config(sample_ini), sample_ini)
        self.assertEqual(detect_remote_name(sample_ini, preferred="gdrive"), "my_personal_drive")

        # Without RCLONE_CONFIG_B64, auto mode resolves to drive_mount
        cfg = load_config(repo_root=REPO_ROOT)
        self.assertEqual(resolve_storage_backend(cfg), "drive_mount")

        # With RCLONE_CONFIG_B64, auto mode resolves to rclone and writes runtime rclone.conf
        with mock.patch.dict(os.environ, {"RCLONE_CONFIG_B64": b64}):
            cfg2 = load_config(repo_root=REPO_ROOT)
            self.assertEqual(resolve_storage_backend(cfg2), "rclone")
            info = write_rclone_config(cfg2)
            self.assertTrue(info["ready"])
            self.assertEqual(info["remote_name"], "my_personal_drive")
            self.assertEqual(info["remote_type"], "drive")
            self.assertTrue(cfg2.paths.rclone_config_file.is_file())
            self.assertEqual(cfg2.env_exports["RCLONE_CONFIG"], str(cfg2.paths.rclone_config_file))

    def test_rclone_exclude_args_and_mocked_sync(self) -> None:
        import base64

        args = build_exclude_args(
            exclude_file=REPO_ROOT / ".syncignore",
            excludes=["*.sock"],
        )
        self.assertIn("--exclude", args)
        self.assertIn("node_modules/**", args)
        self.assertIn("**/.venv/**", args)
        self.assertIn("*.sock", args)

        sample_ini = "[gdrive]\ntype = drive\nscope = drive\n"
        b64 = base64.b64encode(sample_ini.encode("utf-8")).decode("ascii")
        (self.workspace / "hello.py").write_text("print('hi')\n", encoding="utf-8")
        (self.home / ".gitconfig").write_text("[user]\n\tname = Grey\n", encoding="utf-8")

        ok_proc = subprocess.CompletedProcess(args=["rclone"], returncode=0, stdout="state/\n", stderr="")
        with mock.patch.dict(os.environ, {"RCLONE_CONFIG_B64": b64}):
            cfg = load_config(repo_root=REPO_ROOT)
            with mock.patch("lib.rclone_storage.shutil.which", return_value="/usr/bin/rclone"), mock.patch(
                "lib.rclone_storage.subprocess.run", return_value=ok_proc
            ) as mocked_run:
                b_res = backup_to_drive(cfg, reason="unit-rclone")
                self.assertTrue(b_res["ok"])
                self.assertEqual(b_res["backend"], "rclone")
                self.assertTrue(mocked_run.called)

                r_res = restore_from_drive(cfg)
                self.assertTrue(r_res["ok"])
                self.assertEqual(r_res["backend"], "rclone")

    def test_seed_archive_applies_once_without_clobbering_newer_edits(self) -> None:
        import tarfile

        cfg = load_config(repo_root=REPO_ROOT)
        cfg.paths.ensure_drive_dirs()

        # Build a seed tar.gz containing a conversation file under home/.gemini/antigravity/
        src_file = self.base / "conv.pbtxt"
        src_file.write_text('title: "Roysa VPN"\n', encoding="utf-8")
        seed_arc = cfg.paths.drive_seed / "roysa-vpn.tar.gz"
        with tarfile.open(seed_arc, "w:gz") as tar:
            tar.add(src_file, arcname="home/.gemini/antigravity/annotations/test-id.pbtxt")

        # First restore unpacks the seed
        r1 = restore_from_drive(cfg)
        self.assertTrue(r1["ok"])
        self.assertIn("seed:roysa-vpn.tar.gz", r1["restored"])
        target = self.home / ".gemini" / "antigravity" / "annotations" / "test-id.pbtxt"
        self.assertEqual(target.read_text(encoding="utf-8"), 'title: "Roysa VPN"\n')

        # Newer edit in session should NOT be overwritten by the seed on subsequent restores
        target.write_text('title: "Roysa VPN Updated"\n', encoding="utf-8")
        backup_to_drive(cfg, reason="after-seed")
        r2 = restore_from_drive(cfg)
        self.assertTrue(r2["ok"])
        self.assertNotIn("seed:roysa-vpn.tar.gz", r2["restored"])
        self.assertEqual(target.read_text(encoding="utf-8"), 'title: "Roysa VPN Updated"\n')

    def test_legacy_restore_failure_reports_skipped_item(self) -> None:
        cfg = load_config(repo_root=REPO_ROOT)
        cfg.paths.ensure_drive_dirs()
        (cfg.paths.drive_state_home / ".gemini").mkdir(parents=True, exist_ok=True)

        with mock.patch(
            "lib.state_sync._sync_single_path",
            side_effect=subprocess.TimeoutExpired("rsync", 120),
        ):
            res = restore_from_drive(cfg)

        self.assertTrue(res["ok"])
        self.assertIn(".gemini", res.get("skipped", []))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for the vibe-sandbox script.

Standard library only. Run directly:

    python3 tests/test_vibe_sandbox.py
"""

import base64
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import os
import pty
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "vibe-sandbox"

_loader = importlib.machinery.SourceFileLoader("vibe_sandbox_under_test", str(SCRIPT))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
vs = importlib.util.module_from_spec(_spec)
_loader.exec_module(vs)

# RFC 8032, section 7.1, TEST 1: empty message.
RFC_PUB = bytes.fromhex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
)
RFC_SIG = bytes.fromhex(
    "e5564300c360ac729086e2cc806e828a"
    "84877f1eb8e5d974d873e06522490155"
    "5fb8821590a33bacc61e39701cf9b46b"
    "d25bf5f0595bbe24655141438e7a100b"
)


def stderr_silenced():
    return contextlib.redirect_stderr(io.StringIO())


class ValidationTests(unittest.TestCase):
    def test_cpus_accepts_fractions(self):
        self.assertEqual(vs.validate_cpus("1.5"), "1.5")
        self.assertEqual(vs.validate_cpus("4"), "4")

    def test_cpus_rejects(self):
        for bad in ("0", "-2", "abc", "1e3", ""):
            with self.assertRaises(vs.SandboxError):
                vs.validate_cpus(bad)

    def test_memory_accepts_units(self):
        for good in ("4G", "8g", "1.5g", "512m", "512", "1kib", "2GB"):
            self.assertEqual(vs.validate_memory(good), good)

    def test_memory_rejects(self):
        for bad in ("0g", "-1m", "4T", "abc", "g", "1.1.1"):
            with self.assertRaises(vs.SandboxError):
                vs.validate_memory(bad)


class VolumeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.dir = self.base / "data"
        self.dir.mkdir()
        self.file = self.base / "file.txt"
        self.file.write_text("x")

    def test_plain_directory_defaults_ro(self):
        self.assertEqual(vs.parse_volume(str(self.dir)), (self.dir, None, "ro"))

    def test_explicit_modes(self):
        self.assertEqual(vs.parse_volume(f"{self.dir}:ro"), (self.dir, None, "ro"))
        self.assertEqual(vs.parse_volume(f"{self.dir}:rw"), (self.dir, None, "rw"))

    def test_regular_file_allowed(self):
        self.assertEqual(vs.parse_volume(str(self.file)), (self.file, None, "ro"))

    def test_custom_destination(self):
        self.assertEqual(
            vs.parse_volume(f"{self.dir}:/etc/ldap"), (self.dir, "/etc/ldap", "ro")
        )
        self.assertEqual(
            vs.parse_volume(f"{self.dir}:/etc/ldap:ro"), (self.dir, "/etc/ldap", "ro")
        )
        self.assertEqual(
            vs.parse_volume(f"{self.dir}:/etc/ldap:rw"), (self.dir, "/etc/ldap", "rw")
        )

    def test_destination_normalised(self):
        self.assertEqual(
            vs.parse_volume(f"{self.dir}:/etc//ldap/"), (self.dir, "/etc/ldap", "ro")
        )

    def test_relative_destination_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume(f"{self.dir}:etc/ldap")

    def test_bad_mode_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume(f"{self.dir}:/etc/ldap:rx")

    def test_root_destination_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume(f"{self.dir}:/")
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume(f"{self.dir}:/etc/..")

    def test_forbidden_destination_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume(f"{self.dir}:/proc/1")

    def test_protected_destination_rejected(self):
        for destination in (
            "/etc",
            "/tmp",
            "/usr",
            "/usr/local/bin",
            "/workspace",
            "/home",
            "/home/vibe-user",
            "/home/vibe-user/.vibe",
        ):
            with self.assertRaises(vs.SandboxError):
                vs.parse_volume(f"{self.dir}:{destination}")

    def test_leading_slashes_not_a_bypass(self):
        # posixpath.normpath keeps exactly two leading slashes (POSIX), so
        # '//etc' must not slip past the '/' and '/etc' checks.
        for destination in (
            "//etc",
            "///etc",
            "//proc/self",
            "//home/vibe-user",
            "//",
        ):
            with self.assertRaises(vs.SandboxError):
                vs.parse_volume(f"{self.dir}:{destination}")

    def test_protected_destination_subdirectories_allowed(self):
        for destination in (
            "/etc/ldap",
            "/home/vibe-user/extra",
            "/home/vibe-user/.vibe/plugins",
            "/workspace/other",
        ):
            self.assertEqual(
                vs.parse_volume(f"{self.dir}:{destination}"),
                (self.dir, destination, "ro"),
            )

    def test_root_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume("/")

    def test_missing_path_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume(str(self.base / "missing"))

    def test_colon_in_path_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume("we:ird:path")

    def test_fifo_rejected(self):
        fifo = self.base / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(vs.SandboxError):
            vs.parse_volume(str(fifo))

    def test_docker_socket_rejected(self):
        fifo = self.base / "sock"
        os.mkfifo(fifo)
        with mock.patch.object(vs, "DOCKER_SOCKETS", frozenset({fifo})):
            with self.assertRaises(vs.SandboxError) as ctx:
                vs.parse_volume(str(fifo))
        self.assertIn("Docker socket", str(ctx.exception))


class MountPlanTests(unittest.TestCase):
    def test_bind_and_tmpfs_args(self):
        plan = vs.MountPlan()
        plan.bind(Path("/tmp/a"), "/workspace/a", "ro")
        plan.tmpfs("/workspace/b", "ro,size=1m")
        self.assertEqual(
            plan.args, ["-v", "/tmp/a:/workspace/a:ro", "--tmpfs", "/workspace/b:ro,size=1m"]
        )

    def test_duplicate_destination_rejected(self):
        plan = vs.MountPlan()
        plan.bind(Path("/tmp/a"), "/workspace/a", "ro")
        with self.assertRaises(vs.SandboxError):
            plan.bind(Path("/tmp/b"), "/workspace/a", "rw")

    def test_colon_in_source_rejected(self):
        plan = vs.MountPlan()
        with self.assertRaises(vs.SandboxError):
            plan.bind(Path("/we:ird"), "/workspace/a", "ro")


class BlacklistTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "proj"
        self.ws.mkdir()
        (self.ws / "node_modules").mkdir()
        (self.ws / "notes.txt").write_text("x")
        secret = Path(self._tmp.name) / "secret"
        secret.mkdir()
        (self.ws / "link").symlink_to(secret)

    def plan(self, spec):
        plan = vs.MountPlan()
        vs.add_blacklist_mounts(plan, self.ws, "/workspace/proj", [spec])
        return plan

    def test_valid_directory(self):
        plan = self.plan("node_modules")
        self.assertIn("--tmpfs", plan.args)
        self.assertEqual(plan.args[-1], "/workspace/proj/node_modules:ro,size=1m,mode=0555")

    def test_symlink_rejected(self):
        with self.assertRaises(vs.SandboxError):
            self.plan("link")

    def test_escape_rejected(self):
        with self.assertRaises(vs.SandboxError):
            self.plan("../secret")

    def test_absolute_rejected(self):
        with self.assertRaises(vs.SandboxError):
            self.plan("/etc")

    def test_workspace_root_rejected(self):
        with self.assertRaises(vs.SandboxError):
            self.plan(".")

    def test_file_rejected(self):
        with self.assertRaises(vs.SandboxError):
            self.plan("notes.txt")

    def test_missing_rejected(self):
        with self.assertRaises(vs.SandboxError):
            self.plan("nope")


class EnvArgsTests(unittest.TestCase):
    def test_key_value_forms(self):
        self.assertEqual(vs.add_env_args(["A=b", "A=b=c"]), ["-e", "A=b", "-e", "A=b=c"])

    def test_forward_from_environment(self):
        with mock.patch.dict(os.environ, {"VS_TEST_X": "1"}):
            self.assertEqual(vs.add_env_args(["VS_TEST_X"]), ["-e", "VS_TEST_X=1"])

    def test_missing_forward_skipped(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("VS_TEST_MISSING", None)
            with stderr_silenced():
                self.assertEqual(vs.add_env_args(["VS_TEST_MISSING"]), [])

    def test_invalid_name_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.add_env_args(["1BAD=x"])


class VoiceArgsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = Path(self._tmp.name)
        (self.runtime / "pulse").mkdir()

    def test_pulse_server_points_at_native_socket(self):
        # libpulse takes PULSE_SERVER as the socket *file* path; it does
        # not append "native" to a directory path.
        plan = vs.MountPlan()
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}):
            args = vs.add_voice_args(plan, 1000)
        self.assertIn("PULSE_SERVER=unix:/run/user/1000/pulse/native", args)
        self.assertIn(f"{self.runtime / 'pulse'}:/run/user/1000/pulse:rw", plan.args)
        self.assertIn("XDG_RUNTIME_DIR=/run/user/1000", args)
        self.assertIn("VIBE_VOICE_MODE_ENABLED=true", args)


class DockerArgsTests(unittest.TestCase):
    def test_shlex_split(self):
        self.assertEqual(
            vs.add_docker_args(["--shm-size 2g"]), ["--shm-size", "2g"]
        )

    def test_positional_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.add_docker_args(["bash"])

    def test_dashdash_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.add_docker_args(["--"])

    def test_weakening_flag_warns_but_passes(self):
        with stderr_silenced():
            self.assertEqual(vs.add_docker_args(["--privileged"]), ["--privileged"])


class JoinDockerArgsTests(unittest.TestCase):
    def test_short_form_merges(self):
        self.assertEqual(
            vs._join_docker_args(["-D", "--gpus=all", "--resume"]),
            ["--docker-arg=--gpus=all", "--resume"],
        )

    def test_equals_form_untouched(self):
        self.assertEqual(
            vs._join_docker_args(["--docker-arg=--gpus=all"]),
            ["--docker-arg=--gpus=all"],
        )

    def test_value_without_flag_untouched(self):
        self.assertEqual(vs._join_docker_args(["-D"]), ["-D"])


class ParseArgsTests(unittest.TestCase):
    def test_dashdash_is_stripped(self):
        args = vs.parse_args(["--", "--agent", "ask"])
        self.assertEqual(args.container_args, ["--agent", "ask"])

    def test_double_dashdash_forwards_one(self):
        args = vs.parse_args(["--", "--", "prompt text"])
        self.assertEqual(args.container_args, ["--", "prompt text"])

    def test_unknown_flags_forwarded(self):
        args = vs.parse_args(["--agent", "ask"])
        self.assertEqual(args.container_args, ["--agent", "ask"])

    def test_bash_aliases(self):
        args = vs.parse_args(["--cpu", "3", "--mem", "2g"])
        self.assertEqual(args.cpus, "3")
        self.assertEqual(args.memory, "2g")

    def test_defaults(self):
        args = vs.parse_args([])
        self.assertEqual(args.memory, "4G")
        self.assertEqual(args.cpus, "2.0")
        self.assertFalse(args.resume)
        self.assertFalse(args.gpus)
        self.assertFalse(args.acp)
        self.assertEqual(args.container_args, [])

    def test_acp_flag(self):
        self.assertTrue(vs.parse_args(["--acp"]).acp)


class Ed25519Tests(unittest.TestCase):
    def test_rfc8032_vector(self):
        self.assertTrue(vs._ed25519_verify(RFC_PUB, b"", RFC_SIG))

    def test_tampered_signature_rejected(self):
        bad = bytearray(RFC_SIG)
        bad[0] ^= 1
        self.assertFalse(vs._ed25519_verify(RFC_PUB, b"", bytes(bad)))

    def test_tampered_message_rejected(self):
        self.assertFalse(vs._ed25519_verify(RFC_PUB, b"x", RFC_SIG))

    def test_wrong_key_rejected(self):
        self.assertFalse(vs._ed25519_verify(b"\x01" * 32, b"", RFC_SIG))

    def test_malformed_inputs_rejected(self):
        self.assertFalse(vs._ed25519_verify(RFC_PUB[:31], b"", RFC_SIG))
        self.assertFalse(vs._ed25519_verify(RFC_PUB, b"", RFC_SIG[:63]))


class SignatureTests(unittest.TestCase):
    def test_parse_skips_comments(self):
        text = "# vibe-sandbox 2.1.0\n" + base64.b64encode(RFC_SIG).decode() + "\n"
        self.assertEqual(vs._parse_signature(text), RFC_SIG)

    def test_parse_rejects_short_signature(self):
        with self.assertRaises(vs.SandboxError):
            vs._parse_signature(base64.b64encode(b"short").decode())

    def test_parse_rejects_empty(self):
        with self.assertRaises(vs.SandboxError):
            vs._parse_signature("# only comments\n")

    def test_verify_release_fail_closed_without_keys(self):
        with mock.patch.object(vs, "RELEASE_KEYS", ()):
            with self.assertRaises(vs.SandboxError):
                vs._verify_release(b"", RFC_SIG)

    def test_verify_release_with_pinned_key(self):
        pinned = (base64.b64encode(RFC_PUB).decode(),)
        with mock.patch.object(vs, "RELEASE_KEYS", pinned):
            fingerprint = vs._verify_release(b"", RFC_SIG)
        self.assertEqual(fingerprint, "SHA256:" + hashlib.sha256(RFC_PUB).hexdigest())

    def test_verify_release_rejects_foreign_signature(self):
        pinned = (base64.b64encode(RFC_PUB).decode(),)
        with mock.patch.object(vs, "RELEASE_KEYS", pinned):
            with self.assertRaises(vs.SandboxError):
                vs._verify_release(b"tampered", RFC_SIG)


class VersionTests(unittest.TestCase):
    def test_version_tuple_numeric(self):
        self.assertEqual(vs._version_tuple("2.10.0"), (2, 10, 0))
        self.assertGreater(vs._version_tuple("2.10.0"), vs._version_tuple("2.9.1"))
        self.assertGreater(vs._version_tuple("2.1.0"), vs._version_tuple("2.0.9"))

    def test_version_tuple_rejects_non_numeric(self):
        with self.assertRaises(vs.SandboxError):
            vs._version_tuple("2.1.0-beta")

    def test_extract_version(self):
        source = 'SCRIPT_VERSION = "9.9.9"\n'
        self.assertEqual(vs._extract_version(source), "9.9.9")
        self.assertIsNone(vs._extract_version("no version here"))


class ValidatePythonScriptTests(unittest.TestCase):
    def test_accepts_python_310_script(self):
        vs._validate_python_script('#!/usr/bin/env python3\nprint("ok")\n')

    def test_rejects_non_python_shebang(self):
        with self.assertRaises(vs.SandboxError):
            vs._validate_python_script("#!/bin/sh\necho hi\n")

    def test_rejects_syntax_error(self):
        with self.assertRaises(vs.SandboxError):
            vs._validate_python_script("#!/usr/bin/env python3\ndef (:\n")

    def test_rejects_newer_grammar(self):
        # `type` alias statements need Python 3.12; the script promises 3.10.
        with self.assertRaises(vs.SandboxError):
            vs._validate_python_script("#!/usr/bin/env python3\ntype X = int\n")


class ConfigDirTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_creates_missing_dir_with_0700(self):
        config = vs.resolve_config_dir(str(self.base / "fresh"))
        self.assertTrue(config.is_dir())
        mode = stat.S_IMODE(config.stat().st_mode)
        self.assertEqual(mode, 0o700)

    def test_rejects_proc(self):
        with self.assertRaises(vs.SandboxError):
            vs.resolve_config_dir("/proc")

    def test_empty_path_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.resolve_config_dir("")

    def test_world_readable_warns_but_passes(self):
        config = self.base / "open"
        config.mkdir(mode=0o777)
        with stderr_silenced():
            resolved = vs.resolve_config_dir(str(config))
        self.assertEqual(resolved, config)


class WorkspaceTests(unittest.TestCase):
    def test_empty_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.resolve_workspace("")

    def test_missing_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.resolve_workspace("/does/not/exist")

    def test_root_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.resolve_workspace("/")

    def test_proc_rejected(self):
        with self.assertRaises(vs.SandboxError):
            vs.resolve_workspace("/proc")


class BuildDockerCommandTests(unittest.TestCase):
    IMAGE = "nachtsieb/vibe-sandbox:latest"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.ws = self.base / "proj"
        self.ws.mkdir()
        (self.ws / "node_modules").mkdir()
        self.cfg = self.base / "cfg"

    def build(self, argv, stdin_tty=False, stdout_tty=False):
        args = vs.parse_args(argv)
        stdin = mock.Mock(**{"isatty.return_value": stdin_tty})
        stdout = mock.Mock(**{"isatty.return_value": stdout_tty})
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(
            sys, "stdout", stdout
        ), stderr_silenced():
            return vs.build_docker_command(args, bridge=None)

    def test_init_flag_present(self):
        cmd = self.build(["--workspace", str(self.ws), "--config-dir", str(self.cfg)])
        self.assertIn("--init", cmd)
        self.assertIn("--rm", cmd)
        self.assertIn("--security-opt", cmd)
        self.assertIn("no-new-privileges=true", cmd)

    def test_tty_needs_stdin_and_stdout(self):
        both = self.build(
            ["--workspace", str(self.ws), "--config-dir", str(self.cfg)],
            stdin_tty=True,
            stdout_tty=True,
        )
        self.assertIn("-t", both)
        piped = self.build(
            ["--workspace", str(self.ws), "--config-dir", str(self.cfg)],
            stdin_tty=True,
            stdout_tty=False,
        )
        self.assertNotIn("-t", piped)
        headless = self.build(
            ["--workspace", str(self.ws), "--config-dir", str(self.cfg)],
            stdin_tty=False,
            stdout_tty=True,
        )
        self.assertIn("-i", headless)
        self.assertNotIn("-t", headless)

    def test_workdir_directly_after_image(self):
        cmd = self.build(["--workspace", str(self.ws), "--config-dir", str(self.cfg)])
        after = cmd[cmd.index(self.IMAGE) + 1 :]
        self.assertEqual(after[:2], ["--workdir", "/workspace"])

    def test_resume_and_container_args_after_image(self):
        cmd = self.build(
            [
                "--workspace",
                str(self.ws),
                "--config-dir",
                str(self.cfg),
                "--resume",
                "--",
                "--agent",
                "ask",
            ]
        )
        after = cmd[cmd.index(self.IMAGE) + 1 :]
        self.assertEqual(after, ["--workdir", "/workspace", "--continue", "--agent", "ask"])

    def test_acp_mode_entrypoint_and_command(self):
        cmd = self.build(
            ["--acp", "--workspace", str(self.ws), "--config-dir", str(self.cfg)]
        )
        self.assertEqual(cmd[cmd.index("--entrypoint") + 1], "/usr/local/bin/entrypoint.sh")
        after = cmd[cmd.index(self.IMAGE) + 1 :]
        self.assertEqual(after, ["vibe-acp"])
        self.assertNotIn("--workdir", cmd)

    def test_acp_mode_workspace_at_host_path(self):
        cmd = self.build(
            ["--acp", "--workspace", str(self.ws), "--config-dir", str(self.cfg)]
        )
        self.assertIn(f"{self.ws}:/workspace/proj:rw", cmd)
        self.assertIn(f"{self.ws}:{self.ws}:rw", cmd)

    def test_acp_mode_never_allocates_tty(self):
        cmd = self.build(
            ["--acp", "--workspace", str(self.ws), "--config-dir", str(self.cfg)],
            stdin_tty=True,
            stdout_tty=True,
        )
        self.assertIn("-i", cmd)
        self.assertNotIn("-t", cmd)

    def test_acp_mode_rejects_resume(self):
        with self.assertRaises(vs.SandboxError):
            self.build(
                [
                    "--acp",
                    "--resume",
                    "--workspace",
                    str(self.ws),
                    "--config-dir",
                    str(self.cfg),
                ]
            )

    def test_acp_mode_rejects_container_args(self):
        with self.assertRaises(vs.SandboxError):
            self.build(
                [
                    "--acp",
                    "--workspace",
                    str(self.ws),
                    "--config-dir",
                    str(self.cfg),
                    "--",
                    "--agent",
                    "ask",
                ]
            )

    def test_acp_mode_blacklist_both_paths(self):
        cmd = self.build(
            [
                "--acp",
                "--workspace",
                str(self.ws),
                "--config-dir",
                str(self.cfg),
                "--blacklist",
                "node_modules",
            ]
        )
        self.assertIn("/workspace/proj/node_modules:ro,size=1m,mode=0555", cmd)
        self.assertIn(f"{self.ws}/node_modules:ro,size=1m,mode=0555", cmd)

    def test_pull_default_and_no_pull(self):
        argv = ["--workspace", str(self.ws), "--config-dir", str(self.cfg)]
        self.assertIn("--pull", self.build(argv))
        self.assertIn("always", self.build(argv))
        cmd = self.build(argv + ["--no-pull"])
        self.assertNotIn("--pull", cmd)

    def test_host_uid_gid_env(self):
        cmd = self.build(["--workspace", str(self.ws), "--config-dir", str(self.cfg)])
        self.assertIn(f"HOST_UID={os.getuid()}", cmd)
        self.assertIn(f"HOST_GID={os.getgid()}", cmd)

    def test_model_env(self):
        cmd = self.build(
            [
                "--workspace",
                str(self.ws),
                "--config-dir",
                str(self.cfg),
                "--model",
                "mistral-medium-3.5",
            ]
        )
        self.assertIn("VIBE_ACTIVE_MODEL=mistral-medium-3.5", cmd)

    def test_blacklist_tmpfs(self):
        cmd = self.build(
            [
                "--workspace",
                str(self.ws),
                "--config-dir",
                str(self.cfg),
                "--blacklist",
                "node_modules",
            ]
        )
        self.assertIn("--tmpfs", cmd)
        self.assertIn("/workspace/proj/node_modules:ro,size=1m,mode=0555", cmd)

    def test_docker_args_after_builtins_before_image(self):
        cmd = self.build(
            [
                "--workspace",
                str(self.ws),
                "--config-dir",
                str(self.cfg),
                "--docker-arg=--label=x",
            ]
        )
        self.assertLess(cmd.index("--label=x"), cmd.index(self.IMAGE))
        self.assertGreater(cmd.index("--label=x"), cmd.index("--security-opt"))

    def test_volume_mount(self):
        other = self.base / "other"
        other.mkdir()
        cmd = self.build(
            [
                "--workspace",
                str(self.ws),
                "--config-dir",
                str(self.cfg),
                "--volume",
                f"{other}:rw",
            ]
        )
        self.assertIn(f"{other}:/workspace/other:rw", cmd)

    def test_volume_custom_destination(self):
        other = self.base / "ldap"
        other.mkdir()
        cmd = self.build(
            [
                "--workspace",
                str(self.ws),
                "--config-dir",
                str(self.cfg),
                "--volume",
                f"{other}:/etc/ldap:ro",
            ]
        )
        self.assertIn(f"{other}:/etc/ldap:ro", cmd)

    def test_volume_destination_workspace_taken(self):
        other = self.base / "other"
        other.mkdir()
        with self.assertRaises(vs.SandboxError):
            self.build(
                [
                    "--workspace",
                    str(self.ws),
                    "--config-dir",
                    str(self.cfg),
                    "--volume",
                    f"{other}:/workspace/proj",
                ]
            )

    def test_gpus_shorthand(self):
        cmd = self.build(
            ["--workspace", str(self.ws), "--config-dir", str(self.cfg), "--gpus"]
        )
        self.assertIn("--gpus=all", cmd)


class ExitStatusTests(unittest.TestCase):
    def test_signal_codes(self):
        self.assertEqual(vs._exit_status(0), 0)
        self.assertEqual(vs._exit_status(137), 137)
        self.assertEqual(vs._exit_status(-signal.SIGTERM), 128 + signal.SIGTERM)
        self.assertEqual(vs._exit_status(-signal.SIGKILL), 128 + signal.SIGKILL)


class ClipboardBridgeTests(unittest.TestCase):
    def test_mounts_env_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            bridge = vs.ClipboardBridge("xclip", run_dir, "/dev/null")
            bridge._listen()
            try:
                self.assertTrue((run_dir / "vibe-paste").is_file())
                self.assertTrue((run_dir / "wl-paste").is_file())
                destinations = {dst: src for src, dst in bridge.docker_mounts()}
                self.assertIn("/tmp/vibe-clipboard", destinations)
                self.assertIn("/usr/local/bin/vibe-paste", destinations)
                self.assertIn("/usr/local/bin/wl-paste", destinations)
                env = bridge.docker_env("/workspace/vibe-pasted-images")
                self.assertIn(
                    "VIBE_CLIPBOARD_SOCKET=/tmp/vibe-clipboard/clip.sock", env
                )
                self.assertIn("VIBE_PASTE_DIR=/workspace/vibe-pasted-images", env)
                self.assertIn("WAYLAND_DISPLAY=wayland-0", env)
            finally:
                bridge.close()
            self.assertFalse(run_dir.exists())


class WlPasteShimTests(unittest.TestCase):
    """The embedded wl-paste stub against a fake bridge socket."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.sock_path = self.base / "bridge.sock"
        self.shim = self.base / "wl-paste"
        self.shim.write_text(vs.VIBE_CLIP_SOURCE, encoding="utf-8")
        self.shim.chmod(0o755)
        self.replies = None

    @contextlib.contextmanager
    def fake_bridge(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.sock_path))
        server.listen(4)
        thread = threading.Thread(target=self._serve, args=(server,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.close()
            thread.join(timeout=5)

    def _serve(self, server):
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            request = b""
            while b"\n" not in request:
                chunk = conn.recv(256)
                if not chunk:
                    return
                request += chunk
            target = request.split(b"\n")[0].decode()
            status, payload = self.replies(target)
            conn.sendall(status + b"\n" + payload)

    def run_shim(self, *args):
        return subprocess.run(
            [sys.executable, str(self.shim), *args],
            env={**os.environ, "VIBE_CLIPBOARD_SOCKET": str(self.sock_path)},
            capture_output=True,
            timeout=30,
        )

    def test_list_types(self):
        self.replies = lambda target: (b"OK", b"image/png\nimage/jpeg\n")
        with self.fake_bridge():
            result = self.run_shim("--list-types")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"image/png\nimage/jpeg\n")

    def test_xclip_style_targets(self):
        self.replies = lambda target: (b"OK", b"image/png\n")
        with self.fake_bridge():
            result = self.run_shim("-selection", "clipboard", "-t", "TARGETS", "-o")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"image/png\n")

    def test_read_image(self):
        self.replies = lambda target: (b"OK", b"\x89PNG-fake-bytes")
        with self.fake_bridge():
            result = self.run_shim("--type", "image/png")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"\x89PNG-fake-bytes")

    def test_text_target_refused(self):
        self.replies = lambda target: (b"OK", b"secret")
        result = self.run_shim("--type", "text/plain")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")

    def test_default_text_mode_refused(self):
        result = self.run_shim()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")

    def test_bridge_refusal(self):
        self.replies = lambda target: (b"ERR", b"")
        with self.fake_bridge():
            result = self.run_shim("--type", "image/png")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")

    def test_oversize_refused(self):
        self.replies = lambda target: (b"BIG", b"")
        with self.fake_bridge():
            result = self.run_shim("--type", "image/png")
        self.assertEqual(result.returncode, 1)

    def test_unreachable_bridge(self):
        result = self.run_shim("--type", "image/png")
        self.assertEqual(result.returncode, 1)


@unittest.skipUnless(hasattr(pty, "openpty"), "needs a pty")
class TerminalInputGateTests(unittest.TestCase):
    """The inotify gate must open on terminal reads and close after the window."""

    def test_gate_tracks_tty_reads(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        tty_path = os.ttyname(slave)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(vs, "CLIPBOARD_RECENT_INPUT_SECONDS", 0.5):
                bridge = vs.ClipboardBridge("xclip", Path(tmp), tty_path)
                bridge._listen()
                self.addCleanup(bridge.close)
                self.assertIsNotNone(bridge._watch_fd)

                def wait_for(expected, timeout=5.0):
                    deadline = time.monotonic() + timeout
                    while bridge._recently_used() is not expected:
                        if time.monotonic() > deadline:
                            self.fail(f"gate did not become {expected}")
                        time.sleep(0.05)

                # The start baseline expires: idle terminal closes the gate.
                # (Writes need the newline: the pty line discipline is in
                # canonical mode and delivers only complete lines.)
                wait_for(False)
                os.write(master, b"x\n")
                os.read(slave, 8)
                wait_for(True)
                # No further reads: the gate closes again.
                wait_for(False)
                # Reading again re-opens it.
                os.write(master, b"y\n")
                os.read(slave, 8)
                wait_for(True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

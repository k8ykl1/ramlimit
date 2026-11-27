"""Tests for the CLI and the Linux cgroup backend (no privileges required)."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_loader = importlib.machinery.SourceFileLoader("ramlimit_cli", str(ROOT / "ramlimit"))
_spec = importlib.util.spec_from_loader("ramlimit_cli", _loader)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

import ramlimit_core as core  # noqa: E402


class FakeCgroupTree(unittest.TestCase):
    """Patch the Linux backend to use a regular directory as a cgroup tree."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.root = self.tmp / "cgroup"
        self.root.mkdir()
        (self.root / "cgroup.controllers").write_text("cpu memory pids\n")
        (self.root / "cgroup.subtree_control").write_text("cpu\n")

        self.original_find = core.find_cgroup_root
        self.original_remove = core.Cgroup.remove
        core.find_cgroup_root = lambda: self.root

        def remove(self):
            if self.created and self.path.exists():
                shutil.rmtree(self.path)

        core.Cgroup.remove = remove

    def tearDown(self) -> None:
        core.find_cgroup_root = self.original_find
        core.Cgroup.remove = self.original_remove
        shutil.rmtree(self.tmp, ignore_errors=True)


class ParseSizeTests(unittest.TestCase):
    def test_known_formats(self) -> None:
        cases = {
            "512M": 512 * 1024 ** 2,
            "1G": 1024 ** 3,
            "256Mi": 256 * 1024 ** 2,
            "1.5g": int(1.5 * 1024 ** 3),
            "2048": 2048,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(core.parse_size(text), want)

    def test_invalid_and_zero(self) -> None:
        for text in ("0", "-1", "abc", "10X"):
            with self.subTest(text=text):
                with self.assertRaises(Exception):
                    core.parse_size(text)
        self.assertEqual(core.parse_swap_size("0"), 0)


class CliTests(FakeCgroupTree):
    def test_launch_sets_limits_and_places_pid(self) -> None:
        out = self.tmp / "out.txt"
        cg = self.root / "ramlimit-test"
        script = (
            f"echo pid=$$ > {out}; "
            f"echo $(cat {cg}/cgroup.procs) >> {out}; "
            f"echo $(cat {cg}/memory.max) >> {out}; "
            f"echo $(cat {cg}/memory.high) >> {out}; "
            f"echo $(cat {cg}/memory.swap.max) >> {out}; "
            f"echo $(cat {cg}/memory.oom.group) >> {out}"
        )
        code = cli.main([
            "--root", str(self.root), "--name", "ramlimit-test",
            "--high", "400M", "--swap", "0", "--oom-group",
            "512M", "/bin/sh", "-c", script,
        ])
        self.assertEqual(code, 0)
        values = out.read_text().splitlines()
        self.assertEqual(values[0].split("=")[1], values[1])  # child PID in cgroup
        self.assertEqual(values[2], str(512 * 1024 ** 2))
        self.assertEqual(values[3], str(400 * 1024 ** 2))
        self.assertEqual(values[4], "0")
        self.assertEqual(values[5], "1")
        self.assertFalse((self.root / "ramlimit-test").exists())

    def test_pids_cap(self) -> None:
        code = cli.main(["--root", str(self.root), "--name", "pids-test",
                         "--pids", "64", "512M", "/bin/true"])
        self.assertEqual(code, 0)
        self.assertFalse((self.root / "pids-test").exists())

    def test_attach_mode(self) -> None:
        code = cli.main(["--root", str(self.root), "--name", "attached",
                         "--attach", "4242", "128M"])
        self.assertEqual(code, 0)
        cgroup = self.root / "attached"
        self.assertEqual((cgroup / "cgroup.procs").read_text(), "4242")
        self.assertTrue(cgroup.is_dir())  # attach mode keeps the cgroup

    def test_invalid_formats(self) -> None:
        for argv in (["--high", "1G", "512M", "true"],
                     ["--attach", "1", "512M", "true"], ["512M"]):
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit) as ctx:
                    cli.main(["--root", str(self.root)] + argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_bad_root_returns_error_status(self) -> None:
        code = cli.main(["--root", str(self.tmp / "nope"), "512M", "true"])
        self.assertEqual(code, 1)


class SessionTests(FakeCgroupTree):
    def test_usage_and_events(self) -> None:
        session = core.create_session(["/bin/sh", "-c", "sleep 30"], 128 * 1024 ** 2,
                                      root=self.root, name="session-test")
        try:
            proc = session.start()
            self.assertIsNone(proc.poll())  # still running
            cg = session.cg
            assert cg is not None
            (cg.path / "memory.current").write_text("12345")
            (cg.path / "memory.events").write_text("low 0\nhigh 3\nmax 1\noom_kill 1\n")
            self.assertEqual(session.usage(), 12345)
            self.assertEqual(session.events(), {"low": 0, "high": 3, "max": 1, "oom_kill": 1})
        finally:
            session.close()

    def test_pids_and_pressure(self) -> None:
        session = core.create_session(["/bin/sh", "-c", "sleep 30"], 64 * 1024 ** 2,
                                      root=self.root, name="pids-pressure", pids_max=32)
        try:
            session.start()
            cg = session.cg
            assert cg is not None
            self.assertEqual((cg.path / "pids.max").read_text(), "32")
            (cg.path / "memory.current").write_text("12345")
            (cg.path / "memory.pressure").write_text(
                "some avg10=7.50 avg60=1.00 avg300=0.10 total=0\n"
            )
            sample = session.sample()
            assert sample is not None
            self.assertEqual(sample["pressure"], 7.5)
        finally:
            session.close()

    def test_describe(self) -> None:
        session = core.create_session(["true"], 128 * 1024 ** 2,
                                      root=self.root, name="describe-test")
        try:
            session.start()
            text = "\n".join(session.describe())
            self.assertIn("memory.max", text)
            self.assertIn(str(128 * 1024 ** 2), text)
        finally:
            session.close()


class CliParityTests(FakeCgroupTree):
    """Profiles, presets, list/stop and attach-tree."""

    def setUp(self) -> None:
        super().setUp()
        self.old_profile = os.environ.get("RAMLIMIT_PROFILES")
        self.old_runtime = os.environ.get("RAMLIMIT_RUNTIME_DIR")
        os.environ["RAMLIMIT_PROFILES"] = str(self.tmp / "profiles.json")
        os.environ["RAMLIMIT_RUNTIME_DIR"] = str(self.tmp / "state")

    def tearDown(self) -> None:
        for key, value in (("RAMLIMIT_PROFILES", self.old_profile),
                           ("RAMLIMIT_RUNTIME_DIR", self.old_runtime)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        super().tearDown()

    def test_list_profiles(self) -> None:
        core.write_profiles({"browser": {}, "server": {}})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--list"])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().split(), ["browser", "server"])

    def test_profile_supplies_command_and_size(self) -> None:
        out = self.tmp / "profile-out.txt"
        core.write_profiles({
            "demo": {
                "command": f"/bin/sh -c 'echo ran > {out}'",
                "memory_mib": 128,
                "soft_enabled": False,
                "swap_mib": 0,
                "oom_group": False,
            }
        })
        code = cli.main(["--profile", "demo", "--root", str(self.root)])
        self.assertEqual(code, 0)
        self.assertEqual(out.read_text().strip(), "ran")
        self.assertFalse((self.root / f"ramlimit-{os.getpid()}").exists())

    def test_presets_fill_unset_options(self) -> None:
        parser = cli.build_parser()
        gentle = parser.parse_args(["--preset", "gentle", "512M", "true"])
        cli.apply_preset(gentle)
        self.assertEqual(gentle.high, int(512 * 1024 ** 2 * 0.85))
        self.assertEqual(gentle.swap, 1024 * 1024 ** 2)
        self.assertFalse(gentle.oom_group)

        hard = parser.parse_args(["--preset", "hard", "512M", "true"])
        cli.apply_preset(hard)
        self.assertIsNone(hard.high)
        self.assertEqual(hard.swap, 0)
        self.assertTrue(hard.oom_group)

    def test_attach_tree_moves_children(self) -> None:
        parent = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & sleep 30"])
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not core.find_descendants(parent.pid):
                time.sleep(0.05)
            children = core.find_descendants(parent.pid)
            self.assertTrue(children, "expected a child process")

            code = cli.main(["--root", str(self.root), "--name", "tree-test",
                             "--attach-tree", str(parent.pid), "64M"])
            self.assertEqual(code, 0)
            moved = (self.root / "tree-test" / "cgroup.procs").read_text().split()
            self.assertIn(str(parent.pid), moved)
            for child in children:
                self.assertIn(str(child), moved)
        finally:
            parent.terminate()
            parent.wait(timeout=5)

    def test_stop_session_state(self) -> None:
        proc = subprocess.Popen(["/bin/sh", "-c", "sleep 30"])
        core.write_session_state("demo", {"pid": proc.pid})
        code = cli.main(["--stop", "demo"])
        self.assertEqual(code, 0)
        self.assertFalse(core.list_session_states())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        self.assertIsNotNone(proc.poll())


class DelegationTests(unittest.TestCase):
    def test_env_root_is_chosen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("RAMLIMIT_ROOT")
            os.environ["RAMLIMIT_ROOT"] = tmp
            try:
                self.assertEqual(core.choose_root(), pathlib.Path(tmp))
                self.assertTrue(core.can_run_unprivileged())
            finally:
                if old is None:
                    os.environ.pop("RAMLIMIT_ROOT", None)
                else:
                    os.environ["RAMLIMIT_ROOT"] = old


class AutostartTests(unittest.TestCase):
    def test_runit_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            os.environ["RAMLIMIT_PROFILES"] = str(root / "profiles.json")
            core.write_profiles({"demo": {"command": "/bin/true", "memory_mib": 128}})
            try:
                with mock.patch("ramlimit_core.user_home", return_value=root), \
                     mock.patch("ramlimit_core.shutil.which", return_value=None):
                    path, note = core.install_autostart("demo")
                self.assertEqual(path.name, "run")
                self.assertIn("ramlimit", path.read_text())
                self.assertIn("ln -s", note)
            finally:
                os.environ.pop("RAMLIMIT_PROFILES", None)


class SuggestTests(unittest.TestCase):
    def test_steady_workload(self) -> None:
        values = [512 * 1024 ** 2] * 100
        result = core.suggest_limits(values, 4 * 1024 ** 3, 16 * 1024 ** 3)
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["hard"], 512 * 1024 ** 2)
        self.assertLess(result["soft"], result["hard"])
        self.assertFalse(result["rising"])

    def test_growing_workload(self) -> None:
        values = [int((100 + i * 4) * 1024 ** 2) for i in range(100)]
        result = core.suggest_limits(values, 8 * 1024 ** 3, 32 * 1024 ** 3)
        self.assertTrue(result["ok"])
        self.assertTrue(result["rising"])

    def test_insufficient_samples(self) -> None:
        result = core.suggest_limits([1024] * 5, 1024 ** 3)
        self.assertFalse(result["ok"])

    def test_budget_clamp(self) -> None:
        values = [512 * 1024 ** 2] * 100
        result = core.suggest_limits(values, 256 * 1024 ** 2, 16 * 1024 ** 3)
        self.assertLessEqual(result["hard"], 256 * 1024 ** 2)


if __name__ == "__main__":
    unittest.main()

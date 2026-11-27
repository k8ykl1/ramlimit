"""GUI tests. Skipped when blenderui is not installed."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import blenderui  # noqa: F401
    HAS_BUI = True
except ImportError:
    HAS_BUI = False

import ramlimit_core as core  # noqa: E402


@unittest.skipUnless(HAS_BUI, "blenderui is not installed")
class GuiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.profiles = self.tmp / "profiles.json"
        os.environ["RAMLIMIT_PROFILES"] = str(self.profiles)
        os.environ["RAMLIMIT_RUNTIME_DIR"] = str(self.tmp / "state")
        if "ramlimit_gui" in sys.modules:
            del sys.modules["ramlimit_gui"]
        import ramlimit_gui  # noqa: PLC0415

        self.gui_module = ramlimit_gui
        self.ui = ramlimit_gui.RamLimitGUI()

        self.cgroup_root = self.tmp / "cgroup"
        self.cgroup_root.mkdir()
        (self.cgroup_root / "cgroup.controllers").write_text("memory\n")
        (self.cgroup_root / "cgroup.subtree_control").write_text("")

        self.original_find = core.find_cgroup_root
        self.original_remove = core.Cgroup.remove
        core.find_cgroup_root = lambda: self.cgroup_root

        def remove(self):
            if self.created and self.path.exists():
                shutil.rmtree(self.path)

        core.Cgroup.remove = remove

        self.timer_calls = []

        class StubWindow:
            def after(_self, ms, fn):
                self.timer_calls.append((ms, fn))

        self.ui.window = StubWindow()

    def tearDown(self) -> None:
        core.find_cgroup_root = self.original_find
        core.Cgroup.remove = self.original_remove
        os.environ.pop("RAMLIMIT_PROFILES", None)
        os.environ.pop("RAMLIMIT_RUNTIME_DIR", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_renders_and_presets(self) -> None:
        self.assertEqual(self.ui.app.render_raster(500, 760).size, (500, 760))
        self.assertTrue(self.ui.soft_enabled.value)
        self.assertEqual(self.ui.swap.value, 1024)
        self.assertFalse(self.ui.oom_group.value)

        self.ui.apply_preset("hard")
        self.assertFalse(self.ui.soft_enabled.value)
        self.assertEqual(self.ui.swap.value, 0)
        self.assertTrue(self.ui.oom_group.value)

        self.ui.apply_preset("gentle")
        self.assertTrue(self.ui.soft_enabled.value)
        self.assertLess(self.ui.soft.value, self.ui.memory.value)

    def test_profile_roundtrip(self) -> None:
        self.ui.apply_preset("hard")
        self.ui.app_field.value = "/bin/sh -c 'sleep 30'"
        self.ui.profile_name.value = "browser"
        self.ui.save_profile()

        profiles = json.loads(self.profiles.read_text())
        self.assertIn("browser", profiles)
        self.assertFalse(profiles["browser"]["soft_enabled"])

        self.ui.apply_preset("gentle")
        self.ui.profile_choices.set_value("browser", notify=False)
        self.ui.load_profile()
        self.assertEqual(self.ui.app_field.value, "/bin/sh -c 'sleep 30'")
        self.assertFalse(self.ui.soft_enabled.value)

        self.ui.delete_profile()
        self.assertEqual(self.ui.load_profiles(), {})

    def test_multiple_apps(self) -> None:
        for name in ("one", "two"):
            self.ui.app_field.value = "/bin/sh -c 'sleep 30'"
            self.ui.profile_name.value = name
            self.ui.start()

        self.assertEqual(set(self.ui.sessions), {"one", "two"})
        self.assertEqual(set(self.ui.running_choices.items), {"one", "two"})

        self.ui.poll()
        self.assertIn("Usage:", self.ui.usage.text)
        self.assertTrue(self.timer_calls)

        self.ui.running_choices.set_value("one", notify=False)
        self.ui.stop_selected()
        self.assertEqual(set(self.ui.sessions), {"two"})

        self.assertTrue(self.ui.on_close())
        self.assertEqual(self.ui.sessions, {})


    def test_state_files_for_cli_stop(self) -> None:
        self.ui.app_field.value = "/bin/sh -c 'sleep 30'"
        self.ui.profile_name.value = "stateful"
        self.ui.start()
        self.assertIn("stateful", core.list_session_states())

        self.ui.on_close()
        self.assertNotIn("stateful", core.list_session_states())

    def test_graph_peak_and_notification(self) -> None:
        self.ui.app_field.value = "/bin/sh -c 'sleep 30'"
        self.ui.profile_name.value = "graph"
        self.ui.start()

        session = self.ui.sessions["graph"]
        cg = session.cg
        assert cg is not None
        (cg.path / "memory.current").write_text(str(64 * 1024 ** 2))
        (cg.path / "memory.events").write_text("oom_kill 1\nmax 1\n")

        self.ui.poll()
        self.assertEqual(len(self.ui.history), 1)
        self.assertIn("Peak:", self.ui.peak_label.text)
        self.assertIn("oom_kill", self.ui.events.text)

        log = self.tmp / "state" / "notifications.log"
        self.assertTrue(log.exists())
        self.assertIn("OOM", log.read_text())
        self.ui.on_close()

    def test_attach_tree(self) -> None:
        parent = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & sleep 30"])
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not core.find_descendants(parent.pid):
                time.sleep(0.05)
            self.ui.attach_pid.value = str(parent.pid)
            self.ui.attach_tree()
            key = f"pid-{parent.pid}"
            self.assertIn(key, self.ui.sessions)
            cg = self.ui.sessions[key].cg
            assert cg is not None
            moved = (cg.path / "cgroup.procs").read_text().split()
            self.assertIn(str(parent.pid), moved)
            self.ui.on_close()
        finally:
            parent.terminate()
            parent.wait(timeout=5)


    def test_learn_and_apply_suggestion(self) -> None:
        self.ui.app_field.value = "/bin/sh -c 'sleep 30'"
        self.ui.learn_minutes.set_value(1, notify=False)
        self.ui.start_calibration()
        self.assertIsNotNone(self.ui.calibration)

        session = self.ui.calibration["session"]
        cg = session.cg
        assert cg is not None
        (cg.path / "memory.current").write_text(str(256 * 1024 ** 2))
        (cg.path / "memory.stat").write_text("anon 268435456\nfile 0\n")

        for _ in range(12):
            self.ui.poll()
        self.ui.finish_calibration()
        self.assertIsNone(self.ui.calibration)
        self.assertTrue(self.ui.suggestion["ok"])
        self.assertIn("Suggestion:", self.ui.suggestion_label.text)

        before = self.ui.memory.value
        self.ui.apply_suggestion()
        self.assertLessEqual(self.ui.memory.value, before)
        self.ui.on_close()


if __name__ == "__main__":
    unittest.main()

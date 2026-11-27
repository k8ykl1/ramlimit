"""GUI tests. Skipped when blenderui is not installed."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()

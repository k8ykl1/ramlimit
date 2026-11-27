"""Opt-in integration test: a real cgroup v2 mount in a user namespace.

Run with:  RAMLIMIT_TEST_UNSHARE=1 python3 -m unittest discover -s tests
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True


@unittest.skipUnless(os.environ.get("RAMLIMIT_TEST_UNSHARE") == "1",
                     "set RAMLIMIT_TEST_UNSHARE=1 to enable")
class UnshareTests(unittest.TestCase):
    def test_cli_with_real_cgroup_in_user_namespace(self) -> None:
        if not subprocess.run(["which", "unshare"], capture_output=True).returncode == 0:
            self.skipTest("unshare not available")

        with tempfile.TemporaryDirectory() as tmp:
            mount = pathlib.Path(tmp) / "cgroup"
            mount.mkdir()
            script = (
                f"set -e; "
                f"mount -t cgroup2 none {mount}; "
                f"grep -q memory {mount}/cgroup.controllers || exit 77; "
                f"{sys.executable} {ROOT / 'ramlimit'} --root {mount} "
                f"64M /bin/true"
            )
            result = subprocess.run(
                ["unshare", "-U", "--map-root-user", "-Cm", "sh", "-c", script],
                capture_output=True, text=True, timeout=60,
            )
            output = result.stdout + result.stderr
            if result.returncode == 77:
                self.skipTest("memory controller unavailable in user namespace")
            if "Permission denied" in output or "cannot enable" in output:
                self.skipTest("kernel did not delegate the memory controller: " + output.strip())
            self.assertEqual(result.returncode, 0, output)


if __name__ == "__main__":
    unittest.main()

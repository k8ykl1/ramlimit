#!/usr/bin/env python3
"""A small BUI (Blender UI) GUI for ramlimit.

Run it as root so it can create cgroups, while the app itself runs as your
normal user:

    sudo -E python3 ramlimit_gui.py

Requires: pip install blenderui   (Python 3.11+)
"""

from __future__ import annotations

import getpass
import os
import pwd
import shlex
import sys

try:
    from blenderui.components import (
        App, Button, Checkbox, Label, NumberField, Panel, TextField,
    )
    from blenderui import host
except ImportError:
    sys.exit(
        "ramlimit-gui needs BUI. Install it with:\n"
        "  python3 -m pip install blenderui"
    )

import ramlimit_core as core

MIB = 1024 ** 2
MAX_MIB = 262144


class RamLimitGUI:
    def __init__(self) -> None:
        self.session: core.Session | None = None
        self.closed = False

        self.app_field = TextField(
            "App", "/usr/bin/helium-browser",
            placeholder="command and arguments, e.g. /usr/bin/helium-browser",
            description="The program to launch. All of its child processes are limited too.",
        )
        self.memory = NumberField(
            "Memory (MiB)", 3072, min=64, max=MAX_MIB, integer=True, suffix=" MiB",
            description="Hard limit (memory.max). Exceeding it triggers an OOM kill in this cgroup.",
        )
        self.soft_enabled = Checkbox(
            "Soft limit", False,
            description="Throttle the app above this amount instead of letting it hit the hard limit.",
        )
        self.soft = NumberField(
            "Soft (MiB)", 2560, min=1, max=MAX_MIB, integer=True, suffix=" MiB",
            description="Soft limit (memory.high). Must be <= the hard limit.",
        )
        self.swap = NumberField(
            "Swap (MiB)", 0, min=0, max=MAX_MIB, integer=True, suffix=" MiB",
            description="Swap limit (memory.swap.max). 0 disables swap for this app.",
        )
        self.oom_group = Checkbox(
            "Kill whole group on OOM", True,
            description="When the limit is hit, kill the whole app at once instead of one tab/process.",
        )
        self.run_as = TextField(
            "Run as", os.environ.get("SUDO_USER") or getpass.getuser(),
            description="Launch the app as this user. The cgroup is still created by root.",
        )

        self.start_button = Button("Start", on_click=self.start)
        self.stop_button = Button("Stop", on_click=self.stop)
        self.stop_button.enabled = False

        self.status = Label("Ready. Set a limit and press Start.")
        self.usage = Label("Usage: —")

        if core.IS_WINDOWS:
            # Windows Job Objects only support the hard limit.
            self.soft_enabled.value = False
            for widget in (self.soft_enabled, self.soft, self.swap,
                           self.oom_group, self.run_as):
                widget.enabled = False
            self.status.text = "Windows: hard limit only. Set Memory and press Start."

        self.app = App(
            "ramlimit", (470, 560),
            Label("Cap an app's RAM with cgroup v2."),
            Panel(
                "App",
                self.app_field,
                self.run_as,
            ),
            Panel(
                "Memory limit",
                self.memory,
                self.soft_enabled,
                self.soft,
                self.swap,
                self.oom_group,
            ),
            self.start_button,
            self.stop_button,
            Panel("Status", self.status, self.usage),
        )

    # -- actions ----------------------------------------------------------------
    def start(self) -> None:
        """Validate the form, create the cgroup and launch the app in it."""
        if self.session is not None:
            self.stop()

        try:
            command = shlex.split(self.app_field.value)
        except ValueError as exc:
            self.status.text = f"Bad command: {exc}"
            return
        if not command:
            self.status.text = "Enter a command to run."
            return

        memory = int(self.memory.value) * MIB
        high = int(self.soft.value) * MIB if self.soft_enabled.value else None
        if high is not None and high >= memory:
            self.status.text = "Soft limit must be smaller than the hard limit."
            return
        swap = int(self.swap.value) * MIB

        user = self.run_as.value.strip() or None
        if user:
            try:
                if pwd.getpwnam(user).pw_uid == os.geteuid():
                    user = None  # already running as this user, no privilege drop needed
            except KeyError:
                self.status.text = f"Unknown user: {user}"
                return

        session = core.create_session(
            command, memory,
            high=high,
            swap=swap,
            oom_group=self.oom_group.value,
            user=user,
        )
        try:
            proc = session.start()
        except Exception as exc:
            self.status.text = f"Error: {exc}"
            return

        self.session = session
        self.start_button.enabled = False
        self.stop_button.enabled = True
        self.status.text = (
            f"Running PID {proc.pid} ({session.backend_name})"
        )
        self.usage.text = "Usage: —"

    def stop(self) -> None:
        """Terminate the app and delete its cgroup."""
        self.session.close()
        self.session = None
        self.start_button.enabled = True
        self.stop_button.enabled = False
        self.status.text = "Stopped. Cgroup removed."
        self.usage.text = "Usage: —"

    def on_close(self) -> bool:
        """BUI vetoes a close when this returns a falsy value."""
        self.closed = True
        if self.session is not None:
            self.stop()
        return True

    def poll(self) -> None:
        """Refresh usage once a second and notice when the app exits."""
        if self.closed:
            return
        try:
            if self.session is not None:
                used = self.session.usage()
                label = self.session.usage_label
                self.usage.text = (
                    f"{label}: {core.human_bytes(used)} / {core.human_bytes(self.session.memory)}"
                    if used is not None else f"{label}: —"
                )
                kills = self.session.events().get("oom_kill", 0)
                if kills:
                    self.status.text = f"OOM killed {kills} process(es) in this cgroup"

                code = self.session.poll()
                if code is not None:
                    self.session.close()
                    self.session = None
                    self.start_button.enabled = True
                    self.stop_button.enabled = False
                    self.status.text = f"App exited with status {code}. Cgroup removed."
        finally:
            if not self.closed:
                self.window.after(1000, self.poll)

    def run(self) -> None:
        # Force BUI's native X11 host. On Linux BUI sometimes falls back to
        # its Tk host, which fails on systems without libtk8.6; the native
        # host needs only libX11/libGL and supports the `after` timer too.
        self.window = self.app.open(native=True)
        self.window.on_close = self.on_close
        self.window.after(1000, self.poll)
        host.run()


if __name__ == "__main__":
    RamLimitGUI().run()

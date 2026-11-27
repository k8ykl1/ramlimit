#!/usr/bin/env python3
"""A BUI (Blender UI) GUI for ramlimit.

Windows:  python ramlimit_gui.py
Linux:    sudo -E python ramlimit_gui.py   (or ./run_gui.sh / nix run .#gui)

Requires: pip install blenderui   (Python 3.11+)
"""

from __future__ import annotations

import getpass
import os
import pwd
import re
import shlex
import sys
import time
from pathlib import Path

try:
    from blenderui.components import (
        App, Button, Checkbox, Dropdown, Histogram, Label, NumberField, Panel,
        Row, TextField,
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
NONE = "(none)"

class RamLimitGUI:
    def __init__(self) -> None:
        self.sessions: dict[str, core.Session] = {}
        self.calibration: dict | None = None
        self.suggestion: dict | None = None
        self.closed = False
        self.history: list[float] = []
        self.peak = 0
        self.last_events: dict[str, int] = {}

        self.app_field = TextField(
            "App", "/usr/bin/helium-browser",
            placeholder="command and arguments, e.g. /usr/bin/helium-browser",
            description="The program to launch. Its child processes are limited too.",
        )
        self.run_as = TextField(
            "Run as", os.environ.get("SUDO_USER") or getpass.getuser(),
            description="Linux only: launch the app as this user; the cgroup stays owned by root.",
        )
        self.memory = NumberField(
            "Hard cap (MiB)", 3072, min=64, max=MAX_MIB, integer=True, suffix=" MiB",
            description="Hard limit. Exceeding it kills a process in the cgroup (or the whole job on Windows).",
        )
        self.soft_enabled = Checkbox(
            "Soft limit", True,
            description="Throttles above this amount instead of killing immediately. Needs swap to be effective.",
        )
        self.soft = NumberField(
            "Soft (MiB)", 2560, min=1, max=MAX_MIB, integer=True, suffix=" MiB",
            description="Soft limit. Must be below the hard cap.",
        )
        self.swap = NumberField(
            "Swap (MiB)", 1024, min=0, max=MAX_MIB, integer=True, suffix=" MiB",
            description="0 disables swap. Allow swap so the soft limit can reclaim anonymous memory.",
        )
        self.pids_max = NumberField(
            "Max processes", 0, min=0, max=4096, integer=True,
            description="0 = unlimited. Linux pids.max cap; ignored on Windows.",
        )
        self.oom_group = Checkbox(
            "Kill whole group on OOM", False,
            description="Off: usually one process/tab dies. On: the whole app dies together.",
        )

        self.gentle_button = Button("Gentle", on_click=lambda: self.apply_preset("gentle"))
        self.hard_button = Button("Hard cap", on_click=lambda: self.apply_preset("hard"))

        self.profile_name = TextField("Name", "", placeholder="name for these settings")
        self.profile_choices = Dropdown("Saved", [NONE])
        self.save_button = Button("Save", on_click=self.save_profile)
        self.load_button = Button("Load", on_click=self.load_profile)
        self.delete_button = Button("Delete", on_click=self.delete_profile)
        self.autostart_button = Button("Autostart", on_click=self.install_autostart)

        self.running_choices = Dropdown("Apps", [NONE])
        self.stop_button = Button("Stop", on_click=self.stop_selected)
        self.stop_all_button = Button("Stop all", on_click=self.stop_all)

        self.attach_pid = TextField("Attach PID", "", placeholder="PID of an already-running app")
        self.attach_button = Button("Attach tree", on_click=self.attach_tree)

        self.learn_minutes = NumberField(
            "Learn for (min)", 5, min=1, max=60, integer=True, suffix=" min",
            description="Observe the app under the current hard cap before suggesting limits.",
        )
        self.learn_button = Button("Learn limits", on_click=self.start_calibration)
        self.finish_learn_button = Button("Finish learning", on_click=self.finish_calibration)
        self.suggestion_label = Label("Suggestion: —")
        self.apply_suggestion_button = Button("Apply suggestion", on_click=self.apply_suggestion)

        self.status = Label("Ready. Set a limit and press Start.")
        self.usage = Label("Usage: —")
        self.peak_label = Label("Peak: —")
        self.events = Label("Events: —")
        self.pressure_label = Label("Pressure: —")
        self.graph = Histogram([], height=3.0)
        self.start_button = Button("Start", on_click=self.start)

        self.app = App(
            "ramlimit", (500, 760),
            Label("Cap an app's RAM. Gentle throttles; Hard cap kills on overflow."),
            Row(self.gentle_button, self.hard_button),
            Panel("App", self.app_field, self.run_as,
                  self.attach_pid, self.attach_button),
            Panel(
                "Memory limit", self.memory, self.soft_enabled, self.soft,
                self.swap, self.pids_max, self.oom_group,
            ),
            Panel(
                "Profiles", self.profile_name, self.profile_choices,
                Row(self.save_button, self.load_button, self.delete_button,
                    self.autostart_button),
            ),
            Panel(
                "Auto limits", self.learn_minutes,
                Row(self.learn_button, self.finish_learn_button),
                self.suggestion_label, self.apply_suggestion_button,
            ),
            Panel(
                "Running", self.running_choices,
                Row(self.start_button, self.stop_button, self.stop_all_button),
            ),
            Panel("Status", self.status, self.usage, self.peak_label,
                  self.events, self.pressure_label, self.graph),
        )

        if core.IS_WINDOWS:
            # Windows Job Objects only support the hard limit.
            for widget in (self.gentle_button, self.hard_button, self.soft_enabled,
                           self.soft, self.swap, self.pids_max, self.oom_group, self.run_as,
                           self.attach_pid, self.attach_button):
                widget.enabled = False
            self.status.text = "Windows: hard limit only. Set the cap and press Start."
        else:
            self.apply_preset("gentle")
        self.refresh_profile_choices()

    # -- presets ----------------------------------------------------------------
    def apply_preset(self, mode: str) -> None:
        """Apply a Gentle or Hard-cap set of limits."""
        memory_mib = int(self.memory.value)
        if mode == "gentle":
            soft_on, soft_mib, swap_mib, oom = True, max(1, int(memory_mib * 0.85)), 1024, False
            note = "Gentle preset: soft limit + swap, single-process OOM."
        else:
            soft_on, soft_mib, swap_mib, oom = False, max(1, int(memory_mib * 0.85)), 0, True
            note = "Hard cap preset: no swap, kill whole app on OOM."
        self.soft_enabled.set_value(soft_on, notify=False)
        self.soft.set_value(soft_mib, notify=False)
        self.swap.set_value(swap_mib, notify=False)
        self.oom_group.set_value(oom, notify=False)
        self.status.text = note

    # -- profiles ---------------------------------------------------------------
    def load_profiles(self) -> dict:
        return core.load_profiles()

    def write_profiles(self, profiles: dict) -> None:
        core.write_profiles(profiles)

    def refresh_profile_choices(self) -> None:
        names = sorted(self.load_profiles())
        self.profile_choices.items = names or [NONE]

    def current_settings(self) -> dict:
        return {
            "command": self.app_field.value,
            "memory_mib": int(self.memory.value),
            "soft_enabled": bool(self.soft_enabled.value),
            "soft_mib": int(self.soft.value),
            "swap_mib": int(self.swap.value),
            "oom_group": bool(self.oom_group.value),
            "run_as": self.run_as.value,
        }

    def apply_settings(self, settings: dict) -> None:
        self.app_field.set_value(settings.get("command", ""), notify=False)
        self.memory.set_value(settings.get("memory_mib", 3072), notify=False)
        self.soft_enabled.set_value(bool(settings.get("soft_enabled", False)), notify=False)
        self.soft.set_value(settings.get("soft_mib", 2560), notify=False)
        self.swap.set_value(settings.get("swap_mib", 0), notify=False)
        self.oom_group.set_value(bool(settings.get("oom_group", False)), notify=False)
        self.run_as.set_value(settings.get("run_as", ""), notify=False)

    def save_profile(self) -> None:
        name = self.profile_name.value.strip()
        if not name:
            self.status.text = "Enter a profile name first."
            return
        profiles = self.load_profiles()
        profiles[name] = self.current_settings()
        self.write_profiles(profiles)
        self.refresh_profile_choices()
        self.profile_choices.set_value(name, notify=False)
        self.status.text = f"Saved profile '{name}'."

    def load_profile(self) -> None:
        name = self.profile_choices.value
        profiles = self.load_profiles()
        if not name or name == NONE or name not in profiles:
            self.status.text = "Choose a saved profile to load."
            return
        self.apply_settings(profiles[name])
        self.profile_name.set_value(name, notify=False)
        self.status.text = f"Loaded profile '{name}'."

    def delete_profile(self) -> None:
        name = self.profile_choices.value
        profiles = self.load_profiles()
        if not name or name == NONE or name not in profiles:
            self.status.text = "Choose a saved profile to delete."
            return
        del profiles[name]
        self.write_profiles(profiles)
        self.refresh_profile_choices()
        self.status.text = f"Deleted profile '{name}'."

    def install_autostart(self) -> None:
        name = (self.profile_name.value.strip() or self.profile_choices.value)
        if not name or name == NONE:
            self.status.text = "Choose a saved profile first."
            return
        try:
            path, note = core.install_autostart(name)
        except RuntimeError as exc:
            self.status.text = f"Autostart failed: {exc}"
            return
        self.status.text = f"Autostart: {path}. {note}"

    # -- running apps -----------------------------------------------------------
    def refresh_running_choices(self) -> None:
        names = sorted(self.sessions) or [NONE]
        current = self.running_choices.value
        self.running_choices.items = names
        if current in names:
            self.running_choices.set_value(current, notify=False)
        else:
            self.running_choices.set_value(names[0], notify=False)

    def start(self) -> None:
        """Validate the form, create the limit container and launch the app."""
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
            self.status.text = "Soft limit must be smaller than the hard cap."
            return
        swap = int(self.swap.value) * MIB

        user = self.run_as.value.strip() or None
        if user:
            try:
                if pwd.getpwnam(user).pw_uid == os.geteuid():
                    user = None  # already this user; no privilege drop needed
            except KeyError:
                self.status.text = f"Unknown user: {user}"
                return

        key = self.profile_name.value.strip() or Path(command[0]).name
        if key in self.sessions:
            self.sessions.pop(key).close()

        # Each GUI session needs its own cgroup; the CLI can use the PID.
        safe_key = re.sub(r"[^A-Za-z0-9_-]", "_", key)
        cg_name = f"ramlimit-{os.getpid()}-{safe_key}"
        session = core.create_session(
            command, memory,
            high=high,
            swap=swap,
            oom_group=self.oom_group.value,
            pids_max=int(self.pids_max.value) or None,
            user=user,
            name=cg_name,
        )
        try:
            proc = session.start()
        except Exception as exc:
            self.status.text = f"Error: {exc}"
            return

        self.sessions[key] = session
        self.remember(key, session, proc.pid)
        self.refresh_running_choices()
        self.status.text = f"Running '{key}' (PID {proc.pid}, {session.backend_name})."

    def remember(self, key: str, session, pid: int) -> None:
        """Publish this session so `ramlimit --stop KEY` can find it."""
        data = {"pid": pid, "command": session.command}
        if session.cg is not None:
            data["cgroup"] = str(session.cg.path)
        core.write_session_state(key, data)

    def forget(self, key: str) -> None:
        core.remove_session_state(key)

    def attach_tree(self) -> None:
        """Move an already-running process and its children into a cgroup."""
        if core.IS_WINDOWS:
            self.status.text = "Attach is only supported on Linux."
            return
        text = self.attach_pid.value.strip()
        try:
            pid = int(text)
        except ValueError:
            self.status.text = "Enter a numeric PID to attach."
            return

        key = f"pid-{pid}"
        if key in self.sessions:
            self.sessions.pop(key).close()
            self.forget(key)

        memory = int(self.memory.value) * MIB
        high = int(self.soft.value) * MIB if self.soft_enabled.value else None
        session = core.create_session(
            ["<attached>"], memory,
            high=high,
            swap=int(self.swap.value) * MIB,
            oom_group=self.oom_group.value,
            pids_max=int(self.pids_max.value) or None,
            name=f"ramlimit-{os.getpid()}-pid-{pid}",
        )
        try:
            pids = session.attach(pid)
        except Exception as exc:
            self.status.text = f"Attach failed: {exc}"
            return

        self.sessions[key] = session
        self.remember(key, session, pid)
        self.refresh_running_choices()
        self.status.text = f"Attached {len(pids)} processes of PID {pid} to a {memory // MIB} MiB cap."

    def start_calibration(self) -> None:
        """Launch under the budget cap and collect samples; nothing is applied."""
        if self.calibration is not None:
            self.status.text = "A calibration is already running."
            return
        try:
            command = shlex.split(self.app_field.value)
        except ValueError as exc:
            self.status.text = f"Bad command: {exc}"
            return
        if not command:
            self.status.text = "Enter a command to calibrate."
            return

        minutes = max(1, int(self.learn_minutes.value))
        session = core.create_session(
            command, int(self.memory.value) * MIB,
            name=f"ramlimit-learn-{os.getpid()}",
        )
        try:
            proc = session.start()
        except Exception as exc:
            self.status.text = f"Calibration failed: {exc}"
            return

        key = "learn"
        self.sessions[key] = session
        self.remember(key, session, proc.pid)
        self.calibration = {
            "key": key, "session": session, "samples": [],
            "deadline": time.monotonic() + minutes * 60, "minutes": minutes,
        }
        self.refresh_running_choices()
        self.status.text = f"Learning for {minutes} min. Exercise the app, then finish."

    def finish_calibration(self) -> None:
        """Compute a suggestion and stop the calibration session."""
        if self.calibration is None:
            self.status.text = "No calibration is running."
            return
        info = self.calibration
        self.calibration = None
        session = info["session"]
        key = info["key"]
        result = core.suggest_limits(info["samples"], session.memory, min_samples=10)
        session.close()
        self.sessions.pop(key, None)
        self.forget(key)
        self.refresh_running_choices()
        self.suggestion = result

        if not result.get("ok"):
            self.suggestion_label.text = f"Suggestion: {result['reason']}"
            self.status.text = "Not enough data to suggest limits."
            return
        text = (f"Suggestion: hard {result['hard'] // MIB} MiB, "
                f"soft {result['soft'] // MIB} MiB, swap {result['swap'] // MIB} MiB")
        if result.get("rising"):
            text += " (still growing — possible leak)"
        if result.get("pressure", 0) > 5:
            text += f" (pressure {result['pressure']:.1f}% — app thrashing)"
        self.suggestion_label.text = text
        self.status.text = "Suggestion ready. Apply it or adjust manually."

    def apply_suggestion(self) -> None:
        if not self.suggestion or not self.suggestion.get("ok"):
            self.status.text = "Run Learn limits first."
            return
        self.memory.set_value(self.suggestion["hard"] // MIB, notify=False)
        self.soft.set_value(self.suggestion["soft"] // MIB, notify=False)
        self.swap.set_value(self.suggestion["swap"] // MIB, notify=False)
        self.soft_enabled.set_value(True, notify=False)
        self.status.text = "Applied suggested limits. Press Start to use them."

    def stop_selected(self) -> None:
        key = self.running_choices.value
        if not key or key == NONE or key not in self.sessions:
            self.status.text = "No running app selected."
            return
        self.sessions.pop(key).close()
        self.forget(key)
        if key == "learn":
            self.calibration = None
        self.refresh_running_choices()
        self.status.text = f"Stopped '{key}'."

    def stop_all(self) -> None:
        self.calibration = None
        for session in self.sessions.values():
            session.close()
        for key in self.sessions:
            self.forget(key)
        count = len(self.sessions)
        self.sessions.clear()
        self.refresh_running_choices()
        self.status.text = f"Stopped {count} app(s)."

    def on_close(self) -> bool:
        """BUI vetoes a close when this returns a falsy value."""
        self.closed = True
        self.stop_all()
        return True

    def poll(self) -> None:
        """Refresh usage/events once a second and reap exited apps."""
        if self.closed:
            return
        try:
            if self.calibration is not None:
                sample = self.calibration["session"].sample()
                if sample is not None:
                    self.calibration["samples"].append(sample)
                if time.monotonic() >= self.calibration["deadline"]:
                    self.finish_calibration()

            total = 0
            cap = 0
            pressure = 0.0
            events: dict[str, int] = {}
            for key, session in list(self.sessions.items()):
                cap += session.memory
                info = session.sample()
                used = info["current"] if info else session.usage()
                if info:
                    pressure = max(pressure, info.get("pressure", 0))
                if used is not None:
                    total += used
                if hasattr(session, "check_warning") and session.check_warning():
                    core.notify("ramlimit", "Windows job nearing its soft memory limit")
                for name, value in session.events().items():
                    events[name] = events.get(name, 0) + value
                code = session.poll()
                if code is not None:
                    session.close()
                    self.sessions.pop(key)
                    self.forget(key)
                    self.status.text = f"'{key}' exited with status {code}."

            self.refresh_running_choices()
            sample = next(iter(self.sessions.values())) if self.sessions else None
            label = sample.usage_label if sample else "Usage"
            self.peak = max(self.peak, total)
            self.usage.text = f"{label}: {core.human_bytes(total)} across {len(self.sessions)} app(s)"
            self.peak_label.text = f"Peak: {core.human_bytes(self.peak)}"

            # Normalised history for the little bar graph.
            fraction = min(1.0, total / cap) if cap else 0.0
            self.history.append(fraction)
            self.history = self.history[-40:]
            self.graph.set_bins(self.history)

            self.events.text = (
                "Events: " + ", ".join(f"{k}={v}" for k, v in sorted(events.items()))
                if events else "Events: —"
            )
            self.pressure_label.text = f"Pressure: some avg10={pressure:.2f}%"
            for name, text in (("oom_kill", "process killed by OOM"),
                               ("max", "hard limit reached")):
                delta = events.get(name, 0) - self.last_events.get(name, 0)
                if delta > 0:
                    core.notify("ramlimit", f"{text} ({delta} time(s))")
            self.last_events = events
        finally:
            if not self.closed:
                self.window.after(1000, self.poll)

    def run(self) -> None:
        # Force BUI's native host: the Tk fallback needs libtk8.6.so, which is
        # absent on many systems. The native host supports `after` too.
        self.window = self.app.open(native=True)
        self.window.on_close = self.on_close
        self.window.after(1000, self.poll)
        host.run()


if __name__ == "__main__":
    RamLimitGUI().run()

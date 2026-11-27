"""Shared cgroup v2 helpers for ramlimit's CLI and GUI.

This module contains the parts that actually talk to cgroup v2: finding the
mount point, parsing sizes, creating the leaf cgroup, setting limits and
launching a process into it.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import pwd
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

IS_WINDOWS = platform.system() == "Windows"
MIB = 1024 ** 2


def delegated_root() -> Path | None:
    """A cgroup subtree this user can write to without root."""
    if IS_WINDOWS:
        return None
    candidates = []
    env_root = os.environ.get("RAMLIMIT_ROOT")
    if env_root:
        candidates.append(Path(env_root))
    try:
        uid = os.getuid()
        candidates.append(Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service"))
        candidates.append(Path(f"/sys/fs/cgroup/ramlimit-{pwd.getpwuid(uid).pw_name}"))
    except KeyError:
        pass
    for path in candidates:
        if path.is_dir() and os.access(path, os.W_OK):
            return path
    return None


def can_run_unprivileged() -> bool:
    return not IS_WINDOWS and delegated_root() is not None


def choose_root(explicit: Path | None = None) -> Path:
    """Explicit > delegated > system root."""
    if explicit is not None:
        return explicit
    return delegated_root() or find_cgroup_root()


def user_home() -> Path:
    """The real user's home, even when the GUI was started with sudo."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and os.geteuid() == 0:
        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except KeyError:
            pass
    return Path.home()


# Paths are resolved at call time so tests can override them with env vars and
# so `sudo` uses the invoking user's home, not /root.
def profile_path() -> Path:
    return Path(os.environ.get("RAMLIMIT_PROFILES")
                or user_home() / ".config" / "ramlimit" / "profiles.json")


def runtime_dir() -> Path:
    return Path(os.environ.get("RAMLIMIT_RUNTIME_DIR")
                or user_home() / ".local" / "state" / "ramlimit")


# -- profiles -------------------------------------------------------------------
def load_profiles() -> dict:
    try:
        data = json.loads(profile_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_profiles(profiles: dict) -> None:
    path = profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profiles, indent=2), encoding="utf-8")


# -- running-session state (shared between GUI and CLI) -------------------------
def write_session_state(key: str, data: dict) -> None:
    directory = runtime_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{key}.json").write_text(json.dumps(data, indent=2), encoding="utf-8")


def remove_session_state(key: str) -> None:
    (runtime_dir() / f"{key}.json").unlink(missing_ok=True)


def list_session_states() -> dict[str, dict]:
    states = {}
    directory = runtime_dir()
    if not directory.exists():
        return states
    for path in directory.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                states[path.stem] = data
        except (OSError, ValueError):
            continue
    return states


def stop_session_state(key: str) -> bool:
    """Stop a session recorded by the GUI. Returns False if it is unknown."""
    states = list_session_states()
    if key not in states:
        return False
    data = states[key]
    pid = data.get("pid")

    if IS_WINDOWS:
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=30)
    elif pid:
        pids = find_descendants(pid) + [pid]
        for victim in pids:
            try:
                os.kill(victim, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not any(_pid_alive(p) for p in pids):
                break
            time.sleep(0.1)
        for victim in pids:
            if _pid_alive(victim):
                try:
                    os.kill(victim, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

    cgroup = data.get("cgroup")
    if cgroup:
        try:
            Path(cgroup).rmdir()
        except OSError:
            pass
    remove_session_state(key)
    return True


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def notify(title: str, message: str) -> None:
    """Best-effort desktop notification; always also append to a log file."""
    try:
        log = runtime_dir() / "notifications.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {title}: {message}\n")
    except OSError:
        pass
    if not IS_WINDOWS and shutil.which("notify-send"):
        try:
            subprocess.run(["notify-send", title, message],
                           capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass

DEFAULT_ROOT = Path("/sys/fs/cgroup")

UNIT_MULTIPLIERS = {
    "": 1,
    "k": 1024 ** 1,
    "m": 1024 ** 2,
    "g": 1024 ** 3,
    "t": 1024 ** 4,
    "p": 1024 ** 5,
}


def find_cgroup_root() -> Path:
    """Locate the cgroup v2 mount point via /proc/mounts."""
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 3 and parts[2] == "cgroup2":
                    return Path(parts[1])
    except OSError:
        pass

    if (DEFAULT_ROOT / "cgroup.controllers").exists():
        return DEFAULT_ROOT

    raise RuntimeError(
        "No cgroup v2 filesystem found. Mount one with:\n"
        "  sudo mount -t cgroup2 none /sys/fs/cgroup"
    )


def check_memory_controller(root: Path) -> None:
    """Fail early if this is not a cgroup v2 tree or has no memory controller."""
    controllers_file = root / "cgroup.controllers"
    if not controllers_file.exists():
        raise RuntimeError(f"{root} does not look like a cgroup v2 mount point")
    if "memory" not in controllers_file.read_text().split():
        raise RuntimeError(f"the memory controller is not available in {controllers_file}")


def parse_size(text: str, allow_zero: bool = False) -> int:
    """Parse a human-readable size into bytes (512M, 1GiB, 2048, ...)."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgtp]?)(?:i?)b?\s*", text, re.IGNORECASE)
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid size {text!r}; use e.g. 512M, 1G, 256Mi, or a byte count"
        )
    value = float(match.group(1)) * UNIT_MULTIPLIERS[match.group(2).lower()]
    if value == 0 and allow_zero:
        return 0
    if value < 1:
        raise argparse.ArgumentTypeError("size must be at least 1 byte")
    return int(value)


def parse_swap_size(text: str) -> int:
    """Like parse_size, but 0 is allowed to disable swap entirely."""
    return parse_size(text, allow_zero=True)


def human_bytes(value: int) -> str:
    """Render a byte count as a short human-readable string."""
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


class Cgroup:
    """A thin wrapper around a single cgroup v2 leaf directory."""

    def __init__(self, root: Path, name: str):
        self.root = root
        self.path = root / name
        self.created = False

    def enable_controller(self, name: str) -> None:
        """Enable one controller for children of the root cgroup."""
        subtree_control = self.root / "cgroup.subtree_control"
        try:
            enabled = set(subtree_control.read_text().split())
        except OSError as exc:
            raise RuntimeError(f"cannot read {subtree_control}: {exc}") from exc

        if name not in enabled:
            try:
                subtree_control.write_text(f"+{name}")
            except OSError as exc:
                raise RuntimeError(
                    f"cannot enable the {name} controller in {subtree_control}: {exc}\n"
                    "Tip: run as root (sudo)."
                ) from exc

    def enable_memory_controller(self) -> None:
        self.enable_controller("memory")

    def create(self) -> None:
        try:
            self.path.mkdir()
        except FileExistsError as exc:
            raise RuntimeError(f"cgroup {self.path} already exists") from exc
        except OSError as exc:
            raise RuntimeError(
                f"cannot create cgroup {self.path}: {exc}\nTip: run as root (sudo)."
            ) from exc
        self.created = True

    def write(self, attr: str, value) -> None:
        target = self.path / attr
        try:
            target.write_text(str(value))
        except OSError as exc:
            raise RuntimeError(f"cannot set {target} to {value}: {exc}") from exc

    def read(self, attr: str) -> str:
        try:
            return (self.path / attr).read_text().strip()
        except OSError:
            return "n/a"

    def read_int(self, attr: str) -> int | None:
        """Read a numeric cgroup file; None when unavailable or 'max'."""
        text = self.read(attr)
        if text in ("n/a", "max", ""):
            return None
        try:
            return int(text)
        except ValueError:
            return None

    def remove(self) -> None:
        if not self.created:
            return
        try:
            self.path.rmdir()
        except OSError as exc:
            print(
                f"ramlimit: warning: could not remove {self.path}: {exc}\n"
                "          (a process or child cgroup may still be inside it)",
                file=sys.stderr,
            )


def _proc_children(pid: int) -> list[int]:
    """Direct children of *pid*, via /proc (Linux)."""
    children_file = Path("/proc") / str(pid) / "task" / str(pid) / "children"
    try:
        return [int(value) for value in children_file.read_text().split()]
    except (OSError, ValueError):
        # Fallback for systems without the `children` file.
        result = []
        for entry in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = entry.read_text().rsplit(")", 1)[1].split()
                if int(fields[1]) == pid:
                    result.append(int(entry.parent.name))
            except (OSError, ValueError, IndexError):
                continue
        return result


def find_descendants(pid: int) -> list[int]:
    """All descendants of *pid* (Linux only)."""
    if IS_WINDOWS or not (Path("/proc") / str(pid)).exists():
        raise RuntimeError(f"process {pid} does not exist")
    seen: set[int] = set()
    stack = [pid]
    while stack:
        parent = stack.pop()
        for child in _proc_children(parent):
            if child != pid and child not in seen:
                seen.add(child)
                stack.append(child)
    return sorted(seen)


def attach_tree(pid: int, cg: Cgroup) -> list[int]:
    """Move a process and all of its existing descendants into *cg*."""
    if IS_WINDOWS:
        raise RuntimeError("attach-tree is only supported on Linux")
    if not (Path("/proc") / str(pid)).exists():
        raise RuntimeError(f"process {pid} does not exist")
    pids = find_descendants(pid) + [pid]
    cg.write("cgroup.procs", " ".join(str(p) for p in pids))
    # A child may have been spawned between enumeration and the move.
    extra = [p for p in find_descendants(pid) if p not in pids]
    if extra:
        cg.write("cgroup.procs", " ".join(str(p) for p in extra))
        pids += extra
    return sorted(set(pids))


def spawn(cg: Cgroup, command: list[str], user: str | None = None) -> subprocess.Popen:
    """Start *command* inside *cg*.

    The child writes its own PID to cgroup.procs after fork but before exec,
    so there is no window in which it runs outside the cgroup. If *user* is
    given, privileges are dropped after that write (the cgroup stays owned by
    root, which is fine: the process only needs to be *in* it).
    """
    procs_path = str(cg.path / "cgroup.procs")

    def place_in_cgroup() -> None:
        with open(procs_path, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        if user:
            account = pwd.getpwnam(user)
            os.initgroups(user, account.pw_gid)
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)
            os.environ.update(USER=user, LOGNAME=user, HOME=account.pw_dir)

    try:
        return subprocess.Popen(command, preexec_fn=place_in_cgroup)
    except Exception:
        cg.remove()
        raise


def stop_process(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """Terminate a process, escalating to SIGKILL if it will not exit."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class Session:
    """One limited cgroup plus the process launched into it.

    Used by the GUI, where the process must outlive the call that started it.
    """

    backend_name = "cgroup v2"
    usage_label = "Usage"

    def __init__(
        self,
        command: list[str],
        memory: int,
        *,
        high: int | None = None,
        swap: int | None = None,
        oom_group: bool = False,
        pids_max: int | None = None,
        user: str | None = None,
        name: str | None = None,
        root: Path | None = None,
    ):
        self.command = command
        self.memory = memory
        self.high = high
        self.swap = swap
        self.oom_group = oom_group
        self.pids_max = pids_max
        self.user = user
        self.name = name or f"ramlimit-{os.getpid()}"
        self.root = root
        self.cg: Cgroup | None = None
        self.proc: subprocess.Popen | None = None
        self.attached_pids: list[int] = []

    def ensure_cgroup(self) -> Cgroup:
        """Create the cgroup and write its limits (idempotent)."""
        if self.cg is not None:
            return self.cg
        root = choose_root(self.root)
        check_memory_controller(root)

        self.cg = Cgroup(root, self.name)
        self.cg.enable_memory_controller()
        self.cg.create()
        self.cg.write("memory.max", self.memory)
        if self.high is not None:
            self.cg.write("memory.high", self.high)
        if self.swap is not None:
            self.cg.write("memory.swap.max", self.swap)
        if self.oom_group:
            self.cg.write("memory.oom.group", 1)
        if self.pids_max is not None:
            self.cg.enable_controller("pids")
            self.cg.write("pids.max", self.pids_max)
        return self.cg

    def start(self) -> subprocess.Popen:
        self.ensure_cgroup()
        self.proc = spawn(self.cg, self.command, self.user)
        return self.proc

    def attach(self, pid: int) -> list[int]:
        """Move an existing process tree into this cgroup (Linux only)."""
        self.attached_pids = attach_tree(pid, self.ensure_cgroup())
        return self.attached_pids

    def poll(self) -> int | None:
        """Return the exit code, or None while the process is still running."""
        return self.proc.poll() if self.proc else None

    def usage(self) -> int | None:
        """Current memory charged to this cgroup, in bytes."""
        return self.cg.read_int("memory.current") if self.cg else None

    def describe(self) -> list[str]:
        lines = [f"cgroup     : {self.cg.path if self.cg else '?'}"]
        if self.cg:
            for attr, label in (("memory.max", "memory.max "),
                                ("memory.high", "memory.high"),
                                ("memory.swap.max", "swap.max   ")):
                value = self.cg.read(attr)
                if value != "n/a":
                    lines.append(f"{label}: {value} bytes")
        return lines

    def sample(self) -> dict | None:
        """One calibration sample; working set excludes most reclaimable cache."""
        if not self.cg:
            return None
        current = self.cg.read_int("memory.current")
        if current is None:
            return None
        stat = {}
        for line in self.cg.read("memory.stat").splitlines():
            key, _, value = line.partition(" ")
            if value.strip().isdigit():
                stat[key] = int(value)
        working = current
        if stat:
            estimate = sum(stat.get(key, 0) for key in ("anon", "shmem", "slab", "file_mapped"))
            if estimate:
                working = min(current, estimate)
        peak = self.cg.read_int("memory.peak")
        if peak is None or peak < current:
            peak = current
        pressure = 0.0
        for line in self.cg.read("memory.pressure").splitlines():
            if line.startswith("some "):
                match = re.search(r"avg10=([\d.]+)", line)
                if match:
                    pressure = float(match.group(1))
                break
        return {
            "current": current,
            "working": working,
            "peak": peak,
            "swap": self.cg.read_int("memory.swap.current") or 0,
            "pressure": pressure,
            "stat": stat,
        }

    def events(self) -> dict[str, int]:
        """Cgroup memory events (oom_kill, max, high, ...)."""
        if not self.cg:
            return {}
        raw = self.cg.read("memory.events")
        events = {}
        for line in raw.splitlines():
            key, _, value = line.partition(" ")
            if value.strip().isdigit():
                events[key] = int(value)
        return events

    def stop(self) -> None:
        if self.proc:
            stop_process(self.proc)

    def close(self) -> None:
        """Stop the process and remove the cgroup."""
        self.stop()
        if self.cg:
            self.cg.remove()
            self.cg = None


def create_session(
    command: list[str],
    memory: int,
    *,
    high: int | None = None,
    swap: int | None = None,
    oom_group: bool = False,
    pids_max: int | None = None,
    user: str | None = None,
    name: str | None = None,
    root: Path | None = None,
):
    """Return a Session for the current platform."""
    if IS_WINDOWS:
        from ramlimit_win import WindowsSession

        return WindowsSession(
            command, memory, high=high, swap=swap, oom_group=oom_group, user=user
        )
    return Session(
        command, memory, high=high, swap=swap, oom_group=oom_group,
        pids_max=pids_max, user=user, name=name, root=root,
    )


# -- autostart -------------------------------------------------------------------
def install_autostart(name: str) -> tuple[Path, str]:
    """Install a login autostart entry for a saved profile. No root needed."""
    profiles = load_profiles()
    if name not in profiles:
        raise RuntimeError(f"unknown profile {name!r} (save it first)")
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", name)
    cli = Path(__file__).resolve().parent / "ramlimit"
    command = [sys.executable, str(cli), "--profile", name]
    quoted = " ".join(shlex.quote(part) for part in command)

    if IS_WINDOWS:
        startup = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" \
            / "Start Menu" / "Programs" / "Startup"
        startup.mkdir(parents=True, exist_ok=True)
        path = startup / f"ramlimit-{safe}.bat"
        path.write_text(f"@echo off\n{quoted}\n", encoding="utf-8")
        return path, "Windows Startup entry installed."

    if shutil.which("systemctl"):
        directory = user_home() / ".config" / "systemd" / "user"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"ramlimit-{safe}.service"
        path.write_text(
            "[Unit]\nDescription=ramlimit profile " + name + "\n"
            "[Service]\nType=simple\nExecStart=" + quoted + "\nRestart=on-failure\n"
            "[Install]\nWantedBy=default.target\n",
            encoding="utf-8",
        )
        try:
            subprocess.run(["systemctl", "--user", "daemon-reload"],
                           capture_output=True, timeout=10)
            subprocess.run(["systemctl", "--user", "enable", "--now", path.name],
                           capture_output=True, timeout=10)
            return path, "systemd user unit enabled."
        except (OSError, subprocess.SubprocessError):
            return path, f"Run: systemctl --user enable --now {path.name}"

    directory = user_home() / ".config" / "ramlimit" / "runit" / safe
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "run"
    path.write_text(f"#!/bin/sh\nexec {quoted}\n", encoding="utf-8")
    path.chmod(0o755)
    return path, f"Runit template. As root: ln -s {path.parent} /etc/sv/ramlimit-{safe}"


# -- automatic limit suggestions -------------------------------------------------
def percentile(values: list[int], fraction: float) -> int:
    """Linear-interpolated percentile of a non-empty list of byte counts."""
    if not values:
        return 0
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return int(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower))


def round_up(value: int, unit: int) -> int:
    return ((int(value) + unit - 1) // unit) * unit


def available_memory() -> int | None:
    """Bytes of memory available to new workloads, or None if unknown."""
    if IS_WINDOWS:
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(status)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return int(status.ullAvailPhys)
        except Exception:
            return None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def suggest_limits(
    samples: list,
    budget: int,
    available: int | None = None,
    reserve: int | None = None,
    min_samples: int = 60,
) -> dict:
    """Turn calibration samples into hard/soft/swap limits.

    *samples* may be byte counts or sample dicts from ``Session.sample()``.
    The result is a suggestion only — never applied automatically.
    """
    values = [s.get("working", s.get("current", 0)) if isinstance(s, dict) else s
              for s in samples]
    values = [int(v) for v in values if v is not None]
    if len(values) < min_samples:
        return {
            "ok": False,
            "reason": f"need at least {min_samples} samples (got {len(values)})",
            "samples": len(values),
        }

    peak = max(values)
    p99 = percentile(values, 0.99)
    p95 = percentile(values, 0.95)
    p90 = percentile(values, 0.90)
    hard = round_up(max(int(p99 * 1.15), int(peak * 1.05)) + 128 * MIB, 64 * MIB)

    available = available if available is not None else available_memory()
    if available:
        default_reserve = max(512 * MIB, int(available * 0.10))
        hard = min(hard, max(0, available - (reserve if reserve is not None else default_reserve)))
    hard = min(hard, budget)
    hard = max(round_up(64 * MIB, 64 * MIB), hard)

    soft = min(p90, int(hard * 0.85))
    soft = max(MIB, soft)
    if soft >= hard:
        soft = int(hard * 0.85)
    swap = min(max(peak - soft, 0), 1024 * MIB)
    pressure = max((s.get("pressure", 0) if isinstance(s, dict) else 0)
                   for s in samples) if samples else 0

    third = max(1, len(values) // 3)
    early = sum(values[:third]) / third
    late = sum(values[-third:]) / third
    rising = late > early * 1.15 and late - early > 64 * MIB

    return {
        "ok": True,
        "hard": int(hard),
        "soft": int(soft),
        "swap": int(swap),
        "peak": int(peak),
        "p95": int(p95),
        "p90": int(p90),
        "samples": len(values),
        "rising": bool(rising),
        "pressure": float(pressure),
        "platform": "windows-peak" if IS_WINDOWS else "linux-workingset",
    }

# ramlimit

A small utility that uses **cgroup v2** to cap how much RAM a process (or
service) can use. When the process exceeds the limit, the kernel's OOM killer
takes it down instead of letting it starve the rest of the system.

There are two front ends over the same core:

- `ramlimit` — a command-line tool.
- `ramlimit_gui.py` — a small native GUI built with
  [BUI](https://github.com/ppmpreetham/BUI) (Blender's UI toolkit).

Linux uses cgroup v2; Windows uses Job Objects. macOS is not supported.

## Requirements

- Linux with cgroup v2 mounted (usually `/sys/fs/cgroup`; check
  `stat -fc %T /sys/fs/cgroup` — it should say `cgroup2`), plus root
  privileges (or delegated cgroup permissions); **or**
- Windows 10+ (Job Objects need no elevation).
- Python 3.11+ for the GUI, plus the `blenderui` package.

## Install

```sh
chmod +x ramlimit
sudo cp ramlimit ramlimit_core.py /usr/local/bin/   # optional; keep both files together
```

## GUI with Nix

`blenderui` is not in nixpkgs, so `flake.nix` packages the upstream CPython
3.14 wheel. Everything (Python, BUI, X11/GL libraries) comes from Nix:

```sh
nix develop          # enters a shell with python314 + blenderui
./run_gui.sh         # launcher sees BUI and skips the venv entirely
```

Or run it without entering the shell:

```sh
nix run .#gui
```

The launcher forces BUI's **native X11 host** (`BUI_HOST=native`), so it never
falls back to the Tk host (which fails without `libtk8.6.so`). It also locates
your Xauthority file and forwards it to root, and uses the system setuid
`sudo` (a `sudo` from the Nix store is not setuid and cannot elevate). The
flake also sets `LD_LIBRARY_PATH` so BUI's compiled extension finds
`libstdc++` and the X11/GL libraries after sudo resets the environment.

### Build a Linux binary (AppImage)

```sh
./build_appimage.sh        # produces ramlimit-gui.AppImage
./ramlimit-gui.AppImage
```

This bundles Python, BUI and the libraries into a self-contained AppImage
(~99 MB). It is still Linux-only and still needs sudo/root, X11 and cgroup v2
at runtime. Running AppImages normally needs FUSE; if unavailable, use
`./ramlimit-gui.AppImage --appimage-extract` and run the extracted `AppRun`.

### Build a Windows binary (.exe)

In a Windows Command Prompt with Python 3.11+:

```bat
build_windows.bat
```

This installs PyInstaller + BUI and produces `dist\ramlimit-gui.exe`, a single
file needing no Python install. No admin rights are needed (the Windows
backend uses Job Objects). If the window fails silently, rebuild without
`--noconsole` to see the error.

### Without Nix

On PEP 668 systems such as Arch, do not `pip install` system-wide. The same
launcher falls back to a local venv:

```sh
./run_gui.sh         # creates .venv, installs blenderui there, runs as root
```

Set **App** (command plus arguments) and a hard cap, then press **Start**.
Two presets are provided: **Gentle** (soft limit at 85% of the cap, 1 GiB
swap, OOM-group off) and **Hard cap** (no swap, kill the whole app on OOM).
The GUI starts in Gentle mode. Profiles can be saved/loaded/deleted as JSON in
`~/.config/ramlimit/profiles.json`, and several apps can run at once from the
**Running** list. Usage, a small memory-history graph, peak usage and memory
events, PSI memory pressure (`some avg10`) and an optional process cap refresh
once a second; OOM events also produce a desktop notification
and are logged to `~/.local/state/ramlimit/notifications.log`. Running sessions
are published there too, so `ramlimit --stop KEY` works from the CLI. The
**Attach PID** / **Attach tree** button caps an already-running Linux app.

- `run_gui.sh` forwards `DISPLAY`/`XAUTHORITY` explicitly. If the desktop has
  no Xauthority file, it temporarily grants root access with
  `xhost +si:localuser:root` and revokes it automatically when the GUI exits
  (`xhost` comes from the flake).
- **Run as** defaults to `SUDO_USER`, so the browser runs as your normal user
  instead of root. The cgroup is still created by root; the app is placed in
  it before privileges are dropped. This matters for Chromium-based browsers,
  which refuse to run as root.
- **Kill whole group on OOM** maps to `memory.oom.group`, so hitting the cap
  kills the whole app instead of a single renderer process.

## No-root Linux

If cgroup v2 delegation exists, ramlimit runs unprivileged: no sudo, no xhost.

- **systemd**: the user manager already delegates a memory controller subtree at
  `/sys/fs/cgroup/user.slice/user-<uid>.slice/user@<uid>.service`. Nothing to
  install; `run_gui.sh` detects it and starts the GUI as you.
- **runit**: enable the supplied service once as root:

  ```sh
  sudo ln -s "$PWD/contrib/runit/ramlimit" /etc/sv/ramlimit
  sudo mkdir -p /etc/sv/ramlimit/env
  printf 'RAMLIMIT_USER=%s\n' "$USER" | sudo tee /etc/sv/ramlimit/env/RAMLIMIT_USER
  sudo ln -s /etc/sv/ramlimit /var/service/ramlimit
  ```

  It creates and chowns `/sys/fs/cgroup/ramlimit-<user>` at boot. After that,
  the GUI and CLI run as you. Override the path with `RAMLIMIT_ROOT`.

Without delegation, the old root path is used automatically.

## Windows

```sh
python -m pip install blenderui
python ramlimit_gui.py
```

or from the command line:

```sh
python ramlimit 3G C:\path\to\app.exe
```

No sudo, X11 or Nix is needed. The Windows backend creates a **Job Object**
with a job-wide committed-memory limit and places the app (and its children)
in it. Only the hard limit exists on Windows: soft limit, swap and "Run as"
are ignored in the GUI. `--attach` is Linux-only. The Windows backend is
written against documented Win32 APIs but is **untested on Windows** in this
repository.

The AppImage build below is Linux-only; on Windows, run the Python files
directly.

## CLI usage

```sh
# Hard-limit a server to 512 MiB
sudo ./ramlimit 512M ./my-server --port 8080

# Hard limit 1 GiB, start throttling at 800 MiB, no swap
sudo ./ramlimit --high 800M --swap 0 1G python3 app.py

# Move an already-running process (and its children) into a 256 MiB cgroup
sudo ./ramlimit --attach-tree 1234 256M

# Launch as your normal user, with whole-group OOM behavior
sudo ./ramlimit --user "$USER" --oom-group 3G /usr/bin/helium-browser

# Use a GUI preset, or a profile saved in the GUI
sudo ./ramlimit --preset gentle 3G /usr/bin/helium-browser
sudo ./ramlimit --profile browser

# List saved profiles, and stop a session started by the GUI
./ramlimit --list
./ramlimit --stop browser
```

`ramlimit`'s own options must appear **before** the size. Everything after the
size is passed verbatim to the command, so the wrapped app can use its own
flags freely.

### Options

| Option | Meaning |
| --- | --- |
| `SIZE` | Hard limit (`memory.max`). Accepts `512M`, `1G`, `256Mi`, `1.5g`, or raw bytes. |
| `--high SIZE` | Soft limit (`memory.high`). Above this, the kernel throttles the process instead of killing it immediately. Must be <= `SIZE`. |
| `--swap SIZE` | Swap limit (`memory.swap.max`). `0` disables swap for the cgroup. |
| `--attach PID` | Move an existing process instead of launching a new one. The cgroup is left in place for you to clean up. |
| `--attach-tree PID` | Move an existing process **and all its descendants** into the cgroup (Linux only). |
| `--user USER` | Drop privileges to `USER` after placing the child in the cgroup (cgroup creation still needs root). |
| `--oom-group` | Set `memory.oom.group=1`: kill the whole cgroup on OOM instead of one process. |
| `--preset gentle\|hard` | Apply the same defaults as the GUI presets. |
| `--profile NAME` | Use a command/limit profile saved by the GUI (SIZE and command become optional). |
| `--pids N` | Cap process count via `pids.max` (Linux). |
| `--autostart NAME` | Install a login autostart entry for a saved profile. |
| `--calibrate MINUTES` | Sample the app and print suggested limits. |
| `--list` | List saved profile names. |
| `--stop KEY` | Stop a session started by the GUI, using its name/key. |
| `--name NAME` | Explicit cgroup name (default: `ramlimit-<pid>`). |
| `--root PATH` | Override the cgroup v2 mount point. |

## How it works

1. Finds the cgroup v2 mount from `/proc/mounts`.
2. Enables the `memory` controller in the root's `cgroup.subtree_control`.
3. Creates a leaf cgroup (`ramlimit-<pid>`) and writes:
   - `memory.max` — the hard limit; exceeding it triggers an OOM kill
     scoped to this cgroup only.
   - `memory.high` (optional) — soft limit that throttles reclaim-heavy
     workloads before they hit the hard limit.
   - `memory.swap.max` (optional) — maximum swap the cgroup may use.
   - `memory.oom.group` (optional) — kill the whole cgroup together on OOM.
4. Launches the command into the cgroup using a `preexec_fn` hook, so the
   process is placed in the cgroup *before* `exec` — there is no window where
   it runs unconstrained. With `--user`, privileges are dropped after that
   step. Ctrl-C/SIGTERM is forwarded to the child.
5. Removes the cgroup when the child exits (CLI), or when you press Stop or
   close the GUI window.

## Learning limits automatically

Use **Learn limits** in the GUI (or `--calibrate MINUTES` on the CLI) to run an
app under the current hard cap while sampling `memory.current` and the
`memory.stat` working-set breakdown once a second:

```sh
sudo ./ramlimit --calibrate 5 3G /usr/bin/helium-browser
```

The algorithm estimates working set as `anon + shmem + slab + file_mapped`
(excluding most reclaimable cache), then suggests:

- hard cap = round up `max(p99 × 1.15, peak × 1.05) + 128 MiB`
- soft limit = `p90`, capped at 85% of the hard limit
- swap = `peak − soft`, capped at 1 GiB

The suggestion is clamped to your budget and to available system memory minus
a 10% reserve, and flagged if memory is still rising. It is **only a
suggestion** — you must click **Apply suggestion** or copy the printed flags.
Fewer than 10 samples produces "not enough data". Windows Job Objects only
expose peak memory, so calibration there is less precise.

## Release binaries

`.github/workflows/release.yml` builds both binaries on a published release
(also runnable manually with `workflow_dispatch`): the Linux AppImage via Nix,
and the Windows `.exe` via PyInstaller. Release builds are attached to the
GitHub release and also uploaded as workflow artifacts.

## Tests

```sh
./run_tests.sh
```

The suite covers size parsing, the CLI, the Linux backend (using a simulated
cgroup tree, so no root is needed) and the GUI when `blenderui` is installed.
An opt-in integration test mounts a real cgroup v2 in a user namespace:

```sh
RAMLIMIT_TEST_UNSHARE=1 ./run_tests.sh
```

## Notes and caveats

- **Permissions:** use the no-root section above when available; otherwise root.
- **OOM:** only processes in this cgroup die. See `memory.events` for `oom_kill`.
- **Attach:** attach mode leaves the cgroup behind. Remove it with `rmdir`
  once processes exit. Use `--attach-tree` for existing process trees.
- **Single-instance apps:** if the browser is already running, a second launch
  may just hand the URL to the existing process and exit, leaving that process
  outside the cgroup. Close the browser first, or use the GUI/CLI to launch it.
- **What is not counted:** cgroups do not track GPU/VRAM usage, and swapping is
  unbounded unless you pass `--swap 0` (or set swap to 0 in the GUI).
- **`preexec_fn`:** used intentionally here to avoid a launch race. It is safe
  in this single-threaded CLI but should not be copied into a multithreaded
  program.

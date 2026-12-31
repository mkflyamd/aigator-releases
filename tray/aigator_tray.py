"""AI Gator system tray launcher.

Run this instead of watchdog.py directly.
Starts the server hidden, shows a tray icon, opens the browser.

Usage:
  python tray/aigator_tray.py          (dev, shows console)
  pythonw tray/aigator_tray.py         (silent, no console)
  double-click AIGator.exe             (packaged installer)
"""

import json as _json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path


def _is_compiled():
    """Detect if running as a compiled executable (PyInstaller)."""
    return getattr(sys, "frozen", False) or "__compiled__" in globals()


if _is_compiled():
    # Running as compiled AIGator.exe — use embedded Python from install dir
    INSTALL_DIR = Path(sys.executable).parent
    PYTHON = INSTALL_DIR / "python" / "python.exe"
    ROOT = INSTALL_DIR / "app"
else:
    # Running as plain script in dev mode
    INSTALL_DIR = Path(__file__).parent.parent
    PYTHON = sys.executable
    ROOT = Path(__file__).parent.parent

WATCHDOG = ROOT / "web" / "watchdog.py"
LOG_DIR = Path.home() / "AppData" / "Local" / "AIGator" / "logs"
LOG_FILE = LOG_DIR / "aigator.log"
PID_FILE = Path.home() / "AppData" / "Local" / "AIGator" / "watchdog.pid"
TRAY_LOCK = Path.home() / "AppData" / "Local" / "AIGator" / "tray.lock"
DEV_CONSOLE = Path(__file__).parent / "aigator_dev_console.py"
UNINSTALL_SCRIPT = ROOT / "Uninstall-AIGator.ps1"

# Electron shell — AI Gator's UI runs inside Electron (shell/main.js) so it can
# host the native Slack/Teams/Outlook panes (a browser tab cannot). Both the
# source track (WakeGator) and the installer track lay these out beside the app:
#   source:    <project>/shell, <project>/electron  (INSTALL_DIR == project dir)
#   installer: {app}\shell,     {app}\electron       (INSTALL_DIR == {app})
# The portable Electron binary is the launch target; it runs shell/ with
# GATOR_URL=http://localhost:8000 so it ATTACHES to the tray-managed backend
# rather than spawning its own (see shell/main.js SPAWN_BACKEND gate).
SHELL_DIR = INSTALL_DIR / "shell"
if sys.platform == "darwin":
    ELECTRON_BIN = (
        INSTALL_DIR / "electron" / "Electron.app" / "Contents" / "MacOS" / "Electron"
    )
elif sys.platform == "win32":
    # WakeGator no longer renames electron.exe -> "AI Gator.exe". Renaming
    # created a duplicate Start Menu entry (Windows auto-indexes the exe),
    # which caused AppUserModelID resolution confusion and the wrong taskbar
    # icon. The embedded icon (brand_icon.py) + app.setName('AI Gator')
    # handle branding; the process name stays "electron".
    ELECTRON_BIN = INSTALL_DIR / "electron" / "electron.exe"
else:
    ELECTRON_BIN = INSTALL_DIR / "electron" / "electron"

_watchdog_proc = None
_electron_proc = None

_tray_state: dict = {"running_count": 0, "recent": []}
_summary_win = None


def _poll_task_summary():
    _consecutive_failures = 0
    while True:
        try:
            with urllib.request.urlopen(
                "http://localhost:8000/api/tasks/summary", timeout=3
            ) as resp:
                _tray_state.update(_json.loads(resp.read()))
                _consecutive_failures = 0
        except Exception:
            _consecutive_failures += 1
            # If the backend has been down for 3 consecutive polls (~90s) and
            # the Electron shell is not running, the user likely X-closed the
            # app. Quit the tray to avoid leaving orphan processes.
            if (
                _consecutive_failures >= 3
                and _electron_proc is not None
                and _electron_proc.poll() is not None
            ):
                _log("Backend down and Electron closed — quitting tray")
                try:
                    urllib.request.urlopen(
                        "http://localhost:8001/quit", data=b"", timeout=2
                    )
                except Exception:
                    pass
                if _watchdog_proc:
                    try:
                        _watchdog_proc.terminate()
                    except Exception:
                        pass
                PID_FILE.unlink(missing_ok=True)
                TRAY_LOCK.unlink(missing_ok=True)
                # Can't call icon.stop() from a daemon thread safely on all
                # platforms — use os._exit as a last resort.
                import os as _os

                _os._exit(0)
        time.sleep(30)


def _log(msg):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [tray] {msg}\n")
    except Exception:
        pass


# A process is "a gator" if its command line invokes one of our entry points.
# Matching by identity (not just port) evicts prior instances even when they
# grabbed a different port — the twin-tray case that port-only kill misses.
#
# The Electron shell is included too: it's launched as `<electron> <SHELL_DIR>`,
# so its command line contains our shell directory. We match on that path so we
# ONLY sweep OUR Electron (running our shell/), never some other Electron app the
# user may have. Without this, an orphaned Electron (backend gone but the window
# lingered) is never cleaned and can keep holding the single-instance lock, so
# the next launch focuses a stale/dead window.
#
# This string is interpolated into a PowerShell `-match` (a .NET regex), so every
# regex metachar in the concrete SHELL_DIR path — notably `\` — must be escaped
# for .NET regex. `re.escape` produces exactly that backslash-escaping, which is
# compatible with .NET regex here (it over-escapes safe chars, which is fine).
_SHELL_DIR_RE = re.escape(str(SHELL_DIR))
_GATOR_CMDLINE_RE = r"aigator_tray\.py|watchdog\.py|web\.app:app|" + _SHELL_DIR_RE


def _ancestor_pids():
    """PIDs of this process's ancestors (parent, grandparent, ...).

    The venv launcher (.venv\\Scripts\\pythonw.exe) does not run our code itself —
    it re-execs the base interpreter as a *child*. So the real tray's parent is a
    stub whose command line still contains "aigator_tray.py" and thus matches the
    identity sweep. Killing it with `taskkill /T` would take down this process
    too, so every ancestor must be excluded from the sweep.
    """
    _no_win = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        r = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-Command",
                "Get-CimInstance Win32_Process | "
                'ForEach-Object { "$($_.ProcessId)`t$($_.ParentProcessId)" }',
            ],
            capture_output=True,
            text=True,
            creationflags=_no_win,
        )
    except Exception:
        return set()
    parent = {}
    for line in r.stdout.splitlines():
        line = line.strip()
        if "\t" not in line:
            continue
        a, b = line.split("\t", 1)
        try:
            parent[int(a)] = int(b)
        except ValueError:
            continue
    chain, cur, seen = set(), os.getpid(), set()
    while cur in parent and cur not in seen:
        seen.add(cur)
        cur = parent[cur]
        if cur == 0:
            break
        chain.add(cur)
    return chain


def _kill_gator_instances():
    """Identity sweep: kill every other gator process, on any port.

    Uses the command line (via CIM) rather than the listening port, so a stale
    tray/watchdog/uvicorn that bound a non-default port is still evicted. The
    current process and its ancestors (notably the venv launcher stub, whose
    command line also matches our entry points) are left alone.
    """
    protected = {os.getpid()} | _ancestor_pids()
    ps = (
        "Get-CimInstance Win32_Process | "
        f"Where-Object {{ $_.CommandLine -match '{_GATOR_CMDLINE_RE}' }} | "
        'ForEach-Object { "$($_.ProcessId)`t$($_.CommandLine)" }'
    )
    _no_win = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            capture_output=True,
            text=True,
            creationflags=_no_win,
        )
    except Exception as e:
        _log(f"identity sweep skipped (powershell unavailable): {e}")
        return
    killed = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line or "\t" not in line:
            continue
        pid_str, cmdline = line.split("\t", 1)
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        if pid in protected:
            continue
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F", "/T"],
            capture_output=True,
            creationflags=_no_win,
        )
        time.sleep(1)


def _kill_orphaned_opencode_helpers():
    """Kill OpenCode helper processes (ripgrep, etc.) whose parent already
    died without cleaning them up.

    Real leak found via user report: OpenCode downloads a pinned rg.exe once
    into ~/.cache/opencode/bin/ and every project's session reuses that same
    binary. When its parent opencode.exe is killed (e.g. during a server
    restart) mid-scan, the child can be left behind - one was found hung for
    10+ hours at 0% CPU (a classic pipe-buffer-full deadlock: it filled
    stdout and nothing was left to read it). Scoped to that one cache path
    rather than any process opencode might spawn, so this can't reach past
    what we know is safe to kill.
    """
    _no_win = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    ps = (
        "Get-CimInstance Win32_Process | "
        'ForEach-Object { "$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.CommandLine)" }'
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            capture_output=True,
            text=True,
            creationflags=_no_win,
        )
    except Exception as e:
        _log(f"orphan opencode-helper sweep skipped (powershell unavailable): {e}")
        return
    live_pids = set()
    candidates = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.count("\t") < 2:
            continue
        pid_str, ppid_str, cmdline = line.split("\t", 2)
        try:
            pid, ppid = int(pid_str), int(ppid_str)
        except ValueError:
            continue
        live_pids.add(pid)
        if "\\.cache\\opencode\\bin\\" in cmdline:
            candidates.append((pid, ppid, cmdline))
    killed = []
    for pid, ppid, cmdline in candidates:
        if ppid in live_pids:
            continue  # parent still alive - not an orphan, leave it running
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F", "/T"],
            capture_output=True,
            creationflags=_no_win,
        )
        killed.append((pid, cmdline.strip()))
    if killed:
        for pid, cmdline in killed:
            _log(f"orphan opencode-helper sweep killed PID {pid}: {cmdline}")


def _listening_pids(*ports):
    """Map each PID listening on one of the ports to the port it holds."""
    _no_win = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    r = subprocess.run(
        ["netstat", "-ano"],
        capture_output=True,
        text=True,
        creationflags=_no_win,
    )
    listeners = {}
    for line in r.stdout.splitlines():
        for port in ports:
            if f":{port}" in line and "LISTEN" in line:
                pid = line.strip().split()[-1]
                if pid.isdigit():
                    listeners.setdefault(int(pid), port)
    return listeners


def _gator_pids():
    """PIDs whose command line is an AI Gator entry point; None if unreadable."""
    _no_win = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    ps = (
        "Get-CimInstance Win32_Process | "
        f"Where-Object {{ $_.CommandLine -match '{_GATOR_CMDLINE_RE}' }} | "
        "ForEach-Object { $_.ProcessId }"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            capture_output=True,
            text=True,
            creationflags=_no_win,
        )
    except Exception:
        return None
    return {int(p) for p in r.stdout.split() if p.isdigit()}


def _process_name(pid):
    _no_win = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        tr = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            creationflags=_no_win,
        )
        first = tr.stdout.strip().splitlines()[:1]
        if first:
            return first[0].split(",")[0].strip('"')
    except Exception:
        pass
    return "unknown"


def _kill_ports(*ports):
    """Port backstop: stop AI Gator listeners on the given ports, refuse the rest.

    A listener is stopped only when its command line is an AI Gator entry point.
    Any other process holding the port is left running and logged by name and
    PID, so a foreign app is never killed just for using 8000 or 8001. If the
    command lines cannot be read, nothing is stopped.
    """
    listeners = _listening_pids(*ports)
    if not listeners:
        return
    gator = _gator_pids()
    stopped = False
    for pid, port in listeners.items():
        name = _process_name(pid)
        if gator is None or pid not in gator:
            _log(f"refused to stop PID {pid} ({name}) on port {port}: not AI Gator")
            continue
        # /T kills the whole tree: the venv launcher re-execs the real server as
        # a child, so the listening PID alone would orphan it.
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        _log(f"port backstop stopped AI Gator PID {pid} ({name}) on port {port}")
        stopped = True
    if stopped:
        time.sleep(1)


def _evict_old_watchdog():
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    _kill_gator_instances()
    _kill_ports(8000, 8001)
    try:
        _kill_orphaned_opencode_helpers()
    except Exception as e:
        _log(f"orphan opencode-helper sweep failed (non-fatal): {e}")


def _secure_store():
    """AI Gator's per-user encrypted store, imported late so a compiled tray without `web/` on sys.path still starts."""
    for candidate in (ROOT / "web", ROOT / "app" / "web"):
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
    import secure_store

    return secure_store


def _electron_consent_key_file() -> Path | None:
    """The encrypted consent key file the Electron shell keeps (safeStorage/DPAPI, same user), or None.

    shell/main.js scopes its profile by backend port (`%APPDATA%\\gator-shell-<port>`), so the file is not at one fixed
    path. The stable app — the installer build and the tray's own attached shell — uses 8000, so prefer that one; fall
    back to any other profile (a dev shell) rather than give up."""
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    name = Path("mcp-consent") / "mcp-host-consent-key.bin"
    try:
        profiles = sorted(roaming.glob("gator*/"), key=lambda p: (p.name != "gator-shell-8000", p.name))
    except OSError:
        profiles = []
    for profile in profiles:
        candidate = profile / name
        if candidate.is_file():
            return candidate
    return None


def _ensure_channel_keys() -> tuple[str, str]:
    """The key pair the backend verifies: (shell key, consent key). Created once and kept encrypted at rest, so an
    approval stored in one launch still verifies in the next. The consent key is adopted from the installer track's
    Electron store first, so switching between tracks never invalidates a saved host approval. If the OS store is
    unusable, fresh keys are used for this launch only."""
    import secrets

    store = _secure_store()
    try:
        shell_key = store.get("tray/shell-key")
        consent_key = store.get("tray/consent-key")
        if not shell_key:
            shell_key = secrets.token_hex(32)
            store.set("tray/shell-key", shell_key)
        if not consent_key:
            electron_key = _electron_consent_key_file()
            if electron_key and store.store_at("tray/consent-key", None, electron_key):
                consent_key = store.get("tray/consent-key")
            if not consent_key:
                consent_key = secrets.token_hex(32)
                store.set("tray/consent-key", consent_key)
        return shell_key, consent_key
    except Exception as exc:  # a vault that is unavailable must not stop the app from starting
        _log(f"channel keys unavailable, using this-launch keys: {exc}")
        return secrets.token_hex(32), secrets.token_hex(32)


def _channel_env() -> dict:
    """The environment additions every backend-owning child gets, so the shell key and the native host-consent channel
    exist on this launch path exactly as they do in the installer track."""
    shell_key, consent_key = _ensure_channel_keys()
    return {"AIGATOR_SHELL_KEY": shell_key, "AIGATOR_CONSENT_KEY": consent_key}


def _start_watchdog():
    global _watchdog_proc
    try:
        _evict_old_watchdog()
    except Exception as e:
        _log(f"evict skipped (non-fatal): {e}")
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    flags = (
        subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        if sys.platform == "win32"
        else 0
    )
    try:
        log_fh = open(LOG_FILE, "a")
    except OSError:
        log_fh = subprocess.DEVNULL
    child_env = {**os.environ, **_channel_env()}
    _watchdog_proc = subprocess.Popen(
        [PYTHON, str(WATCHDOG)],
        cwd=str(ROOT),
        creationflags=flags,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        env=child_env,
    )
    try:
        PID_FILE.write_text(str(_watchdog_proc.pid))
    except OSError as e:
        _log(f"PID file write failed (non-fatal): {e}")


_LOADING_HTML = """\
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>AI Gator \u2014 Starting...</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: #0a0f1a; color: #e2e8f0;
      font-family: system-ui, -apple-system, sans-serif;
      display: flex; flex-direction: column;
      align-items: center; justify-content: center;
      height: 100vh; gap: 28px;
    }
    .logo { font-size: 96px; animation: chomp 0.8s ease-in-out infinite alternate; }
    @keyframes chomp {
      from { transform: scaleY(1) rotate(-5deg); }
      to   { transform: scaleY(0.8) rotate(5deg); }
    }
    .title { font-size: 28px; font-weight: 700; color: #4ade80; }
    .msg { font-size: 15px; color: #94a3b8; transition: opacity 0.4s; }
    .bar { width: 320px; height: 4px; background: #1e293b; border-radius: 2px; overflow: hidden; }
    .fill {
      height: 100%;
      background: linear-gradient(90deg, #4ade80, #22d3ee);
      border-radius: 2px;
      animation: pulse-bar 2s ease-in-out infinite;
    }
    @keyframes pulse-bar {
      0%   { width: 20%; margin-left: 0%; }
      50%  { width: 60%; margin-left: 20%; }
      100% { width: 20%; margin-left: 60%; }
    }
  </style>
</head>
<body>
  <div class="logo">\U0001f40a</div>
  <div class="title">AI Gator</div>
  <div class="msg" id="msg">Waking up the gator...</div>
  <div class="bar"><div class="fill"></div></div>
  <script>
    const msgs = [
      "Waking up the gator...",
      "Sharpening those teeth...",
      "Loading your workspace tools...",
      "Connecting to Microsoft 365...",
      "Almost ready to chomp..."
    ];
    let i = 0;
    const el = document.getElementById('msg');
    setInterval(() => {
      el.style.opacity = '0';
      setTimeout(() => { i = (i + 1) % msgs.length; el.textContent = msgs[i]; el.style.opacity = '1'; }, 400);
    }, 2200);
    function poll() {
      fetch('http://localhost:8001/ready')
        .then(r => r.json())
        .then(d => {
          if (d.ready) { window.location.replace('http://localhost:8000'); return; }
          if (d.error) {
            document.getElementById('msg').textContent = '⚠️ ' + d.error;
            document.getElementById('msg').style.color = '#f87171';
          }
        })
        .catch(() => {});
    }
    setInterval(poll, 500);
  </script>
</body>
</html>"""


def _electron_available():
    return ELECTRON_BIN.exists() and SHELL_DIR.exists()


def _spawn_electron():
    """Launch the Electron shell against the tray-managed backend on :8000.

    GATOR_URL is set so shell/main.js's SPAWN_BACKEND gate stays false — Electron
    ATTACHES to the backend the tray/watchdog already started, and never spawns
    its own. Returns the Popen, or None if Electron isn't bundled.
    """
    global _electron_proc
    if not _electron_available():
        return None
    # Reuse a live window instead of opening a second one. shell/main.js takes a
    # single-instance lock (scoped per GATOR_URL port); a second launch just
    # focuses the existing window and exits, so this is safe either way — but
    # skipping the spawn avoids a flash of a second process.
    if _electron_proc is not None and _electron_proc.poll() is None:
        return _electron_proc
    env = dict(os.environ)
    env["GATOR_URL"] = "http://localhost:8000"
    # The same keys the watchdog gave the backend: the page's requests carry the shell key and the native host-consent
    # dialog can be drawn, exactly as in the installer track where Electron makes these itself.
    env.update(_channel_env())
    # Marks this Electron process as the owner of the tray-managed watchdog.
    # Other Electron/dev instances may attach to a backend but must never stop
    # the global stable watchdog when their own window closes.
    env["GATOR_WATCHDOG_OWNER"] = "1"
    flags = (
        subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        if sys.platform == "win32"
        else 0
    )
    try:
        _electron_proc = subprocess.Popen(
            [str(ELECTRON_BIN), str(SHELL_DIR)],
            cwd=str(INSTALL_DIR),
            env=env,
            creationflags=flags,
        )
        return _electron_proc
    except Exception as e:
        _log(f"electron launch failed: {e}")
        return None


def _electron_missing_error():
    # Electron is REQUIRED — AI Gator's UI (and its native Slack/Teams/Outlook
    # panes) only run inside the Electron shell; there is deliberately NO browser
    # fallback. If the runtime isn't bundled (e.g. its download failed), fail
    # LOUDLY so the user knows to fix it rather than silently running a degraded,
    # pane-less browser session. Re-running WakeGator repairs the Electron bundle.
    msg = (
        "AI Gator could not start its app window.\n\n"
        "The Electron runtime is missing. Re-run WakeGator (or the installer) "
        "to finish setting it up, then try again.\n\n"
        f"Expected at: {ELECTRON_BIN}"
    )
    _log(f"Electron runtime missing at {ELECTRON_BIN} — cannot launch app window.")
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                0, msg, "AI Gator — Electron missing", 0x10
            )
            return
        except Exception:
            pass
    print(msg, file=sys.stderr)


def _open_loading():
    # Launch the Electron app window the instant the watchdog HTTP server is
    # alive (/status, ~1s after the new watchdog spawns). Electron loads
    # :8001/loading (the chomping-gator page) which polls /ready and redirects
    # itself to the full app on :8000 — so the window appears early and the user
    # watches the loading animation during startup instead of a blank frame.
    #
    # Small initial delay so eviction has begun killing the OLD watchdog before
    # we poll — otherwise we could connect to the soon-to-be-killed old :8001.
    #
    # Electron is REQUIRED (native panes can't run in a browser) — there is NO
    # browser fallback. If Electron isn't bundled we surface a clear error.
    def _wait_and_open():
        time.sleep(0.8)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                urllib.request.urlopen("http://localhost:8001/status", timeout=1)
                if _spawn_electron() is None:
                    _electron_missing_error()
                return
            except Exception:
                time.sleep(0.2)
        # Watchdog never answered in time — try to launch anyway (Electron's own
        # loading page will keep polling), or surface the missing-runtime error.
        if _spawn_electron() is None:
            _electron_missing_error()

    threading.Thread(target=_wait_and_open, daemon=True).start()


def _open_browser(icon=None, item=None):
    # Tray "Open AI Gator": bring back the Electron window (or relaunch it).
    # No browser fallback — Electron is required; surface an error if missing.
    if _spawn_electron() is None:
        _electron_missing_error()


def _show_summary_panel(icon=None, item=None):
    global _summary_win
    import tkinter as tk

    if _summary_win is not None:
        try:
            _summary_win.lift()
            _summary_win.focus_force()
            return
        except tk.TclError:
            _summary_win = None  # destroyed already, fall through

    win = tk.Tk()
    _summary_win = win
    win.title("AI Gator")
    win.geometry("290x210")
    win.resizable(False, False)
    win.attributes("-topmost", True)

    def _on_close():
        global _summary_win
        _summary_win = None
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", _on_close)

    tk.Label(win, text="AI Gator", font=("Segoe UI", 13, "bold"), anchor="w").pack(
        fill="x", padx=12, pady=(10, 4)
    )
    tk.Frame(win, height=1, bg="#334155").pack(fill="x", padx=12)

    count = _tray_state.get("running_count", 0)
    if count:
        tk.Label(
            win,
            text=f"\u26a1 {count} task(s) running",
            font=("Segoe UI", 10),
            anchor="w",
            fg="#4ade80",
        ).pack(fill="x", padx=12, pady=4)

    for t in _tray_state.get("recent", [])[:4]:
        ch = "\u2705" if t.get("status") == "done" else "\u26a0\ufe0f"
        preview = (t.get("result_preview") or "")[:45]
        tk.Label(
            win, text=f"{ch} {preview}", font=("Segoe UI", 9), anchor="w", fg="#94a3b8"
        ).pack(fill="x", padx=12, pady=1)

    tk.Frame(win, height=1, bg="#334155").pack(fill="x", padx=12, pady=4)
    tk.Button(
        win,
        text="Open AI Gator",
        command=lambda: (_open_browser(), _on_close()),
        font=("Segoe UI", 10),
        relief="flat",
        bg="#166534",
        fg="white",
        padx=8,
        pady=4,
    ).pack(fill="x", padx=12, pady=4)

    win.mainloop()
    _summary_win = None


def _restart_server(icon=None, item=None):
    try:
        urllib.request.urlopen("http://localhost:8001/restart", data=b"", timeout=3)
    except Exception:
        pass


def _open_dev_console(icon=None, item=None):
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    subprocess.Popen([PYTHON, str(DEV_CONSOLE)], creationflags=flags)


def _uninstall(icon=None, item=None):
    # Launch the detached uninstaller. It shows its own Yes/No confirm dialog, so
    # cancelling there leaves the running gator untouched. Only on confirm does it
    # stop gator (its identity sweep kills this tray) and delete the install dir.
    # We do NOT icon.stop() here — that would kill the gator even if the user cancels.
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
                str(UNINSTALL_SCRIPT),
            ],
            creationflags=flags,
        )
    except Exception as e:
        _log(f"uninstall launch failed: {e}")


def _quit(icon, item):
    # Tell watchdog to stop uvicorn and shut itself down before we exit
    try:
        urllib.request.urlopen("http://localhost:8001/quit", data=b"", timeout=3)
    except Exception:
        pass
    # Close the Electron shell window (it holds no backend state; the tray owns
    # the backend lifecycle). Best-effort — its single-instance lock releases on
    # exit regardless.
    if _electron_proc is not None:
        try:
            _electron_proc.terminate()
        except Exception:
            pass
    # Kill any lingering processes on both ports
    _kill_ports(8000, 8001)
    if _watchdog_proc:
        try:
            _watchdog_proc.terminate()
        except Exception:
            pass
    PID_FILE.unlink(missing_ok=True)
    TRAY_LOCK.unlink(missing_ok=True)
    icon.stop()


def _make_icon_image():
    import io
    from PIL import Image

    # When compiled, __file__ may not reflect the install location — use INSTALL_DIR instead
    if _is_compiled():
        icon_path = INSTALL_DIR / "tray" / "aigator_icon.png"
    else:
        icon_path = Path(__file__).parent / "aigator_icon.png"
    if icon_path.exists():
        return Image.open(icon_path).resize((64, 64)).convert("RGBA")

    svg_path = ROOT / "web" / "static" / "favicon.svg"
    try:
        import cairosvg

        png_bytes = cairosvg.svg2png(
            url=str(svg_path), output_width=64, output_height=64
        )
        return Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    except Exception:
        pass

    # Fallback: simple drawn icon
    from PIL import ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, 63, 63], radius=12, fill="#0c1a0f")
    d.ellipse([4, 20, 60, 56], fill="#166534")
    d.ellipse([4, 22, 20, 38], fill="#eab308")
    d.ellipse([44, 22, 60, 38], fill="#eab308")
    return img


def _acquire_lock():
    TRAY_LOCK.parent.mkdir(parents=True, exist_ok=True)
    if TRAY_LOCK.exists():
        try:
            existing_pid = int(TRAY_LOCK.read_text().strip())
            import ctypes
            import ctypes.wintypes

            PROCESS_QUERY_LIMITED = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED, False, existing_pid
            )
            if handle:
                # Verify the process is actually AIGator, not a recycled PID
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.wintypes.DWORD(1024)
                ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(
                    handle, 0, buf, ctypes.byref(size)
                )
                ctypes.windll.kernel32.CloseHandle(handle)
                if ok and "AIGator" in buf.value:
                    return False  # a real AIGator instance is running
        except Exception:
            pass
    TRAY_LOCK.write_text(str(os.getpid()))
    return True


def main():
    try:
        import pystray
        from PIL import Image
    except ImportError:
        print("Missing deps. Run: pip install pystray Pillow")
        sys.exit(1)

    if not _acquire_lock():
        # Another tray instance already owns the backend — just surface the app
        # window (Electron focuses its existing window via its own lock) and exit.
        # No browser fallback: Electron is required; error out if it's missing.
        if _spawn_electron() is None:
            _electron_missing_error()
        sys.exit(0)

    # Open the browser as early as possible. The open-poll thread starts FIRST,
    # in parallel with eviction + watchdog startup, so the moment the new
    # watchdog's /status answers we open the loading page. If we started this
    # only AFTER _start_watchdog() returned, the user would stare at no browser
    # tab for the full eviction time (~3-4s: powershell CIM sweep + sleeps).
    threading.Thread(target=_open_loading, daemon=True).start()
    _start_watchdog()

    img = _make_icon_image()

    items = [
        pystray.MenuItem("AI Gator", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Task Summary",
            lambda icon, item: threading.Thread(
                target=_show_summary_panel, args=(icon, item), daemon=True
            ).start(),
            default=True,
        ),
        pystray.MenuItem("Open AI Gator", _open_browser),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Restart Server", _restart_server),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Developer Console", _open_dev_console),
        pystray.Menu.SEPARATOR,
    ]
    # Only the source/pip track ships Uninstall-AIGator.ps1; the .exe track has its
    # own Add/Remove Programs entry, so hide this item when the script is absent.
    if UNINSTALL_SCRIPT.exists():
        items.append(pystray.MenuItem("Uninstall AI Gator…", _uninstall))
        items.append(pystray.Menu.SEPARATOR)
    items.append(pystray.MenuItem("Quit AI Gator", _quit))

    menu = pystray.Menu(*items)

    icon = pystray.Icon("AI Gator", img, "AI Gator", menu)
    threading.Thread(target=_poll_task_summary, daemon=True).start()
    icon.run()


def _crash_report(exc: BaseException) -> Path:
    import traceback, tempfile

    ts = time.strftime("%Y%m%d-%H%M%S")
    p = Path(tempfile.gettempdir()) / f"aigator-crash-{ts}.log"
    try:
        p.write_text(
            f"AI Gator tray crash — {ts}\n\n" + traceback.format_exc(),
            encoding="utf-8",
        )
        _log(f"crash report written to {p}")
    except OSError:
        pass
    return p


def _show_crash_dialog(path: Path, exc: BaseException):
    msg = (
        f"AI Gator failed to start.\n\n"
        f"Error: {exc}\n\n"
        f"Crash log: {path}\n\n"
        f"Please send the crash log to support."
    )
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, msg, "AI Gator — Startup Error", 0x10)
            return
        except Exception:
            pass
    print(msg, file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        path = _crash_report(exc)
        _show_crash_dialog(path, exc)
        sys.exit(1)

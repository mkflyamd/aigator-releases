"""Watchdog process — manages the uvicorn server on port 8000.

Runs on port 8001. Keeps running even when the main server is stopped,
allowing the UI to start/stop/restart the main server via fetch calls.

Usage: python3 web/watchdog.py
"""

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from pathlib import Path


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    """One thread per request so a slow or aborted connection (e.g. a browser
    closing a /ready poll mid-response) can never wedge the whole server.
    The single-threaded HTTPServer would stall every other endpoint when one
    request hung — which left the loading page polling a dead /ready forever."""

    daemon_threads = True


ROOT = Path(__file__).parent.parent
_proc = None


LOADING_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>AI Gator — Starting...</title>
  <meta http-equiv="refresh" content="6;url=/go">
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: #0a0f1a;
      color: #e2e8f0;
      font-family: system-ui, -apple-system, sans-serif;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      height: 100vh;
      gap: 28px;
    }
    .logo { font-size: 96px; display: inline-block; animation: chomp 0.8s ease-in-out infinite alternate; }
    @keyframes chomp {
      from { transform: scaleY(1) rotate(-5deg); }
      to   { transform: scaleY(0.8) rotate(5deg); }
    }
    .title { font-size: 28px; font-weight: 700; color: #4ade80; letter-spacing: -0.5px; }
    .msg { font-size: 15px; color: #94a3b8; min-height: 22px; transition: opacity 0.4s; }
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
    .trouble { font-size: 13px; color: #475569; display: none; }
    .trouble a { color: #4ade80; cursor: pointer; text-decoration: underline; }
  </style>
</head>
<body>
  <div class="logo">🐊</div>
  <div class="title">AI Gator</div>
  <div class="msg" id="msg">Waking up the gator...</div>
  <div class="bar"><div class="fill"></div></div>
  <div class="trouble" id="trouble">
    Taking longer than usual &mdash;
    <a onclick="window.location.reload()">retry</a> or check the Developer Console in the tray menu.
  </div>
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
      setTimeout(() => {
        i = (i + 1) % msgs.length;
        el.textContent = msgs[i];
        el.style.opacity = '1';
      }, 400);
    }, 2200);
    setTimeout(() => {
      document.getElementById('trouble').style.display = 'block';
    }, 30000);
    function poll() {
      fetch('/ready')
        .then(r => r.json())
        .then(d => {
          if (d.ready) { window.location.replace('http://localhost:8000'); return; }
          if (d.error) {
            document.getElementById('msg').textContent = '⚠️ ' + d.error;
            document.getElementById('msg').style.color = '#f87171';
            document.getElementById('trouble').style.display = 'block';
          }
        })
        .catch(() => {});
    }
    setInterval(poll, 500);
    setTimeout(poll, 5000);
  </script>
</body>
</html>"""


def _running() -> bool:
    return _proc is not None and _proc.poll() is None


def _port_in_use(port: int) -> bool:
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        result = s.connect_ex(("127.0.0.1", port))
        s.close()
        return result == 0
    except OSError:
        return False


_GATOR_LISTENER_RE = re.compile(r"web\.app:app|web[\\/]watchdog\.py")


def _listener_pids(port: int) -> list[int]:
    try:
        if sys.platform == "win32":
            r = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            pids = []
            for line in r.stdout.splitlines():
                if f":{port}" in line and "LISTEN" in line:
                    pid = line.strip().split()[-1]
                    if pid.isdigit():
                        pids.append(int(pid))
            return pids
        r = subprocess.run(
            ["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
        )
        return [int(p) for p in r.stdout.split() if p.isdigit()]
    except Exception:
        return []


def _command_line(pid: int) -> str:
    try:
        if sys.platform == "win32":
            r = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine",
                ],
                capture_output=True,
                text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            r = subprocess.run(
                ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True
            )
        return r.stdout
    except Exception:
        return ""


def _process_name(pid: int) -> str:
    try:
        if sys.platform == "win32":
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            first = r.stdout.strip().splitlines()[:1]
            if first:
                return first[0].split(",")[0].strip('"')
        else:
            r = subprocess.run(
                ["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True
            )
            if r.stdout.strip():
                return r.stdout.strip()
    except Exception:
        pass
    return "unknown program"


def _stop_pid(pid: int):
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        subprocess.run(["kill", "-9", str(pid)], capture_output=True)


def _free_port(port: int) -> list[tuple[int, str]]:
    """Stop AI Gator listeners on port; return (pid, name) of any other process left running."""
    refused = []
    for pid in _listener_pids(port):
        if _GATOR_LISTENER_RE.search(_command_line(pid)):
            _stop_pid(pid)
        else:
            refused.append((pid, _process_name(pid)))
    return refused


def _port_busy_message(port: int, owner: tuple[int, str] | None) -> str:
    if owner is None:
        return (
            "AI Gator couldn't start because something else is using its port. "
            "Try restarting your computer. If the problem persists, contact support."
        )
    pid, name = owner
    return (
        f"AI Gator couldn't start: port {port} is in use by {name} (PID {pid}), "
        "which is not AI Gator. Close that program, then start AI Gator again."
    )


def _preflight(ports: tuple[int, ...] = (8000,)) -> tuple[bool, str]:
    """Free each port of stale AI Gator listeners. Refuses if another program holds one.
    Returns (ok, user_friendly_error_message)."""
    for port in ports:
        if not _port_in_use(port):
            continue
        refused = _free_port(port)
        if refused:
            return False, _port_busy_message(port, refused[0])
        time.sleep(1.5)  # give OS time to release the socket
        if _port_in_use(port):
            return False, _port_busy_message(port, None)
    return True, ""


_startup_error: str = ""


def _start() -> bool:
    global _proc, _startup_error
    if _running():
        return False
    ok, err = _preflight()
    if not ok:
        _startup_error = err
        return False
    _startup_error = ""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    _proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "web.app:app",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
        ],
        cwd=str(ROOT),
        creationflags=flags,
        env={**os.environ, "AIGATOR_MANAGED_LOGGING": "1"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    return True


def _stop() -> bool:
    global _proc
    if not _running():
        return False
    _proc.terminate()
    try:
        _proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _proc.kill()
    return True


def _restart() -> bool:
    _stop()
    time.sleep(1)
    return _start()


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path == "/status":
            self._json(
                {
                    "running": _running(),
                    "pid": _proc.pid if _running() else None,
                    "error": _startup_error or None,
                }
            )
        elif self.path == "/ready":
            import urllib.request as _req

            if _startup_error:
                self._json({"ready": False, "error": _startup_error})
                return
            try:
                _req.urlopen("http://localhost:8000/health", timeout=1)
                self._json({"ready": True})
            except Exception:
                self._json({"ready": False})
        elif self.path == "/go":
            import urllib.request as _req

            try:
                _req.urlopen("http://localhost:8000/health", timeout=1)
                self.send_response(302)
                self.send_header("Location", "http://localhost:8000")
                self.end_headers()
            except Exception:
                self.send_response(302)
                self.send_header("Location", "/loading")
                self.end_headers()
        elif self.path == "/loading":
            body = LOADING_HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path == "/start":
            ok = _start()
            self._json({"ok": ok or _running()})
        elif self.path == "/stop":
            self._json({"ok": _stop()})
        elif self.path == "/restart":
            self._json({"ok": _restart()})
        elif self.path == "/quit":
            self._json({"ok": True})
            _stop()
            threading.Thread(target=_shutdown_server, daemon=True).start()
        else:
            self._json({"error": "not found"}, 404)

    def _json(self, data: dict, code: int = 200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # suppress request logs

    def handle_one_request(self):
        # Browsers routinely abort /ready and /status polls mid-response; that
        # raises ConnectionAbortedError/BrokenPipe deep in the handler and the
        # default server prints a full traceback. Swallow those — they're noise.
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True


_httpd = None


def _shutdown_server():
    time.sleep(0.5)
    if _httpd:
        _httpd.shutdown()


def _crash_report(exc: BaseException) -> Path:
    """Write a crash report to %TEMP% and return the path."""
    import traceback, tempfile

    ts = time.strftime("%Y%m%d-%H%M%S")
    p = Path(tempfile.gettempdir()) / f"aigator-crash-{ts}.log"
    try:
        p.write_text(
            f"AI Gator watchdog crash — {ts}\n\n" + traceback.format_exc(),
            encoding="utf-8",
        )
    except OSError:
        pass
    return p


def _show_crash_dialog(path: Path, exc: BaseException):
    _show_startup_error(
        f"AI Gator failed to start.\n\n"
        f"Error: {exc}\n\n"
        f"Crash log: {path}\n\n"
        f"Please send the crash log to support."
    )


def _show_startup_error(msg: str):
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
        ok, err = _preflight(ports=(8001,))
        if not ok:
            _show_startup_error(err)
            sys.exit(1)
        print("Starting main server...")
        _start()
        print("Watchdog listening on http://localhost:8001")
        print("Main app on     http://localhost:8000")
        print("Press Ctrl+C to stop everything.\n")
        try:
            _httpd = ThreadingHTTPServer(("127.0.0.1", 8001), Handler)
            _httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping...")
            _stop()
    except Exception as exc:
        path = _crash_report(exc)
        _show_crash_dialog(path, exc)
        sys.exit(1)

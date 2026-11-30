"""Forrest Jr dashboard: a small web server on the Pi.

    /              the dashboard page
    /stream        live annotated view (MJPEG)
    /api/status    hardware status + vision status + Pico panel (JSON)
    /api/history   the last 30 min of samples, as columns (JSON); every sample is
                   also kept on disk (data/history/history_YYYYMMDD.jsonl)
    /api/lidar     the latest LIDAR rotation for the radar (JSON, small; polled ~4x/s)
    POST /api/lidar/power  {"on": true|false}: start / stop the forrest-lidar service

Read-only except for one switch (Jacque, 2026-11-23): the LIDAR on/off, which
starts or stops the `forrest-lidar` user service (stopping it sends the LIDAR
STOP, so the motor winds down). It's a runtime switch: the service still
starts at boot. Nothing here drives the car. The POST must be JSON, so a
plain cross-site form can't press it. Bind to the Tailscale address so it is
reachable from the tailnet only.
"""

from __future__ import annotations

import json
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import time

from forrest.dashboard import lidar as lidar_panel
from forrest.dashboard import pico as pico_panel
from forrest.dashboard import sensors as sensors_panel
from forrest.dashboard.sidebar import sidebar
from forrest.dashboard.status import GROUPS, LIMITS, Monitor, tiles
from forrest.health import commentator, lidar_monitor, sensor_monitor

LIDAR_UNIT = "forrest-lidar"


def lidar_service(action: str = "is-active") -> str:
    """`systemctl --user <action> forrest-lidar`; -> the service state afterwards
    ("active", "inactive", "failed", ... or "unknown")."""
    try:
        if action != "is-active":
            subprocess.run(["systemctl", "--user", action, LIDAR_UNIT], timeout=15,
                           capture_output=True, check=False)
        out = subprocess.run(["systemctl", "--user", "is-active", LIDAR_UNIT], timeout=5,
                             capture_output=True, text=True, check=False).stdout.strip()
        return out or "unknown"
    except (FileNotFoundError, subprocess.SubprocessError):
        return "unknown"
from forrest.health.pico_monitor import default_state_path

PAGE = Path(__file__).with_name("index.html")
BOUNDARY = "forrestframe"


def tailscale_ip() -> Optional[str]:
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True,
                             timeout=3, check=True).stdout.split()
        return out[0] if out else None
    except (FileNotFoundError, subprocess.SubprocessError):
        return None


def make_handler(vision, history_dir: Optional[str] = None):
    """`vision` is a VisionLoop, or None to run without a camera (the default).
    `history_dir`: also append every sample there (one file per day)."""
    monitor = Monitor(history_dir=history_dir).start()
    pico_state = default_state_path()
    lidar_state = lidar_monitor.default_state_path()

    sensors_state = sensor_monitor.default_state_path()
    commentary_state = commentator.default_state_path()
    svc = {"state": lidar_service(), "t": time.monotonic()}

    def lidar_svc() -> str:
        if time.monotonic() - svc["t"] > 2.0:          # cache: the page asks often
            svc.update(state=lidar_service(), t=time.monotonic())
        return svc["state"]

    def lidar_now() -> dict:
        p = lidar_panel.panel(pico_panel.read_state(lidar_state), time.time())
        p["service"] = lidar_svc()
        if p["service"] == "inactive":   # wins over a still-fresh scan file in the seconds after a stop
            p.update(running=False, state="off", bins=None, error="LIDAR off (switched off) · motor stopped")
        return p

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the terminal quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/":
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/status":
                # The Pico panel reads the monitor's state file; the dashboard never opens the port.
                pico = pico_panel.panel(pico_panel.read_state(pico_state), time.time(),
                                       pico_panel.usb_ports())
                sens = sensors_panel.panel(pico_panel.read_state(sensors_state), time.time())
                if any(t["key"] == "pico_sensors" for t in pico["tiles"]):   # board on USB: say what it reads
                    pico["tiles"] = [sens["tile"] if t["key"] == "pico_sensors" else t for t in pico["tiles"]]
                vis = vision.status() if vision else None
                hw = monitor.read()
                hw = {**hw, "tiles": tiles(hw["raw"], vis)}   # AI HAT tile needs the camera loop
                body = {"hardware": hw, "limits": LIMITS, "pico": pico,
                        # battery passes None until its driver exists
                        "sidebar": sidebar(pico=pico, env=sens["env"], env_why=sens["env_why"],
                                           motion=sens["motion"], motion_why=sens["motion_why"],
                                           gps=sens["gps"], gps_why=sens["gps_why"]),
                        "lidar": {k: v for k, v in lidar_now().items() if k != "bins"},
                        "groups": [{"key": k, "title": t, "question": q} for k, t, q in GROUPS],
                        # Forrest's commentary: read-only, never an alert source
                        "commentary": pico_panel.read_state(commentary_state),
                        "vision": vis if vis else {"running": False,
                                                                  "error": "camera off (start with --camera)"}}
                self._send(200, json.dumps(body).encode(), "application/json")
            elif path == "/api/lidar":
                self._send(200, json.dumps(lidar_now()).encode(), "application/json")
            elif path == "/api/history":
                q = self.path.partition("?")[2]
                since = float(q.split("since=", 1)[1].split("&")[0]) if "since=" in q else None
                self._send(200, json.dumps(monitor.history_columns(since)).encode(),
                           "application/json")
            elif path == "/stream":
                self._stream()
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path != "/api/lidar/power":
                self._send(404, b"not found", "text/plain")
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self._send(415, b"JSON only", "text/plain")
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                on = json.loads(self.rfile.read(min(n, 1024)) or b"{}")["on"]
                if not isinstance(on, bool):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                self._send(400, b'want {"on": true|false}', "text/plain")
                return
            state = lidar_service("start" if on else "stop")
            svc.update(state=state, t=time.monotonic())
            self._send(200, json.dumps({"on": on, "service": state}).encode(), "application/json")

        def _stream(self):
            if vision is None:
                self._send(503, b"no camera", "text/plain")
                return
            self.send_response(200)
            self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            seq = 0  # 0 = no frame published yet
            try:
                while True:
                    with vision.new_frame:
                        vision.new_frame.wait_for(lambda: vision.jpeg_seq != seq, timeout=5)
                        if vision.jpeg_seq == seq or vision.latest_jpeg is None:
                            continue
                        seq, jpeg = vision.jpeg_seq, vision.latest_jpeg
                    self.wfile.write(f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                                     f"Content-Length: {len(jpeg)}\r\n\r\n".encode())
                    self.wfile.write(jpeg)
                    self.wfile.write(b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass  # viewer closed the page

    return Handler


def serve(host: str, port: int, vision=None,
          history_dir: Optional[str] = None) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(vision, history_dir))
    httpd.daemon_threads = True
    return httpd

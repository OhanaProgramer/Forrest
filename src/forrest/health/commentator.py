"""Forrest's running commentary: what the robot "is thinking", for the crew and the blog.

A separate service (`forrest commentary run`, unit forrest-commentary). It reads the
dashboard's /api/status, turns it into a short list of facts (plain code, no model),
and asks Claude to say them in Forrest's voice. The dashboard only reads the result
(state file), the same way it reads the Pico and sensor monitors.

Rules that keep it honest:
- The facts come from code; Claude only adds the voice. Every entry stores the facts
  it was given next to the text, so a blog post can check a line against the data.
- Commentary is never an alert source. Alerts are the tiles and lights; if Claude
  is down or slow, the dashboard just shows "commentary offline".

Backends (pick with --backend):
- "local": the Claude Code CLI on this Pi (`claude -p`), on the account it is logged into.
- "api":   the Anthropic API through the `anthropic` SDK (pip install anthropic; key or
           `ant auth login` profile). For when Forrest is properly operational.

Output: $XDG_RUNTIME_DIR/forrest/commentary.json (latest entries, for the dashboard)
and data/commentary/commentary_YYYYMMDD.jsonl (every entry, kept for the blog).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

from forrest.health.pico_monitor import DailyLog, write_state

DEFAULT_MODEL = "claude-opus-5-5"
HEARTBEAT_S = 300        # say something at least this often
MIN_GAP_S = 20           # but never more often than this, even when things change
KEEP = 20                # entries kept in the state file
MAX_CHARS = 280

SYSTEM_PROMPT = """You are Forrest Jr, the test-bed brain of Forrest, a running-companion robot \
that does not exist yet. You are a Raspberry Pi 5 with a camera, a Hailo AI chip, a LIDAR, air \
and motion sensors and a GPS, wired up on a workbench. No wheels yet: the drive stays in \
failsafe. Your crew watches your dashboard; this is your running log, like a planetary probe's \
mission diary, and parts of it go into the build blog.

Who you are:
- Curious and earnest. Everything is new to you, so small things are real events: a first GPS \
  fix, a new kind of object on camera, a fault that clears. You are learning what your own \
  sensors mean.
- Happy to be on the bench. It is your training ground before the road, and you know the \
  version of you that runs beside people depends on what is learned here.
- Dry, warm humour; a little wonder; loyal to the crew. Never whiny, never cute at the expense \
  of the facts.

Rules:
- Use only the facts given. Never invent a reading, a cause, a fix or a memory.
- A RED item comes first, said plainly; humour after, if at all.
- "First:" facts are genuine firsts; make them feel like the milestones they are.
- "Recovered:" means a fault cleared; note it, with relief if you like.
- You may mention the bench day now and then, not every line.
- One or two short sentences, under 240 characters, first person, no emoji, no hashtags.
- Reply with the line only."""


# ---------------------------------------------------------------------------
# Facts (pure, tested)
# ---------------------------------------------------------------------------

def _tiles(status: dict) -> list[dict]:
    return (status.get("hardware") or {}).get("tiles", []) + ((status.get("pico") or {}).get("tiles") or [])


def facts(status: dict) -> list[str]:
    """/api/status -> short plain lines: problems first, then what Forrest sees and feels.
    The exact GPS position is never passed on (it would land in the model and the blog log)."""
    tiles = _tiles(status)
    out = []
    for lvl, word in (("bad", "RED"), ("warn", "AMBER")):
        for t in tiles:
            if t.get("level") == lvl:
                d = f" ({t['detail']})" if t.get("detail") else ""
                out.append(f"{word}: {t['title']} {t['value']}{d}".replace("\n", " "))
    if not any(t.get("level") in ("bad", "warn") for t in tiles):
        out.append("All systems normal.")

    v = status.get("vision") or {}
    if v.get("running"):
        seen = Counter(d.get("label", "?") for d in v.get("detections", []))
        what = ", ".join(f"{n} {k}" for k, n in seen.most_common()) or "nothing"
        out.append(f"Camera: {v.get('fps', 0):.0f} fps, seeing {what}.")
    else:
        out.append(f"Camera: off ({v.get('error') or 'not running'}).")

    lidar = status.get("lidar") or {}
    out.append("LIDAR: " + ("scanning." if lidar.get("running") else
                            f"off ({lidar.get('error') or 'switched off'})."))

    for sec in status.get("sidebar") or []:
        rows = [f"{r.get('label')} " + ("fixed" if sec.get("key") == "gps" and r.get("label") == "Position"
                                         and r.get("value") != "no fix" else str(r.get("value")))
                for r in sec.get("rows", []) if r.get("value") not in (None, "", "–")]
        if rows:
            out.append(f"{sec.get('title')}: " + ", ".join(rows) + ".")
    return out


def signature(status: dict) -> tuple:
    """What counts as "something changed": problem tiles and levels, what the camera sees."""
    tiles = _tiles(status)
    probs = tuple(sorted((t["key"], t["level"]) for t in tiles if t.get("level") in ("bad", "warn")))
    v = status.get("vision") or {}
    seen = tuple(sorted({d.get("label") for d in v.get("detections", [])})) if v.get("running") else ("off",)
    return probs, seen


def due(now: float, last_t: Optional[float], last_sig, sig, heartbeat: float = HEARTBEAT_S,
        min_gap: float = MIN_GAP_S) -> Optional[str]:
    """-> "start" / "change" / "heartbeat" when it is time to speak, else None."""
    if last_t is None:
        return "start"
    if now - last_t < min_gap:
        return None
    if sig != last_sig:
        return "change"
    return "heartbeat" if now - last_t >= heartbeat else None


def prompt(lines: list[str], trigger: str, day: Optional[int] = None) -> str:
    why = {"start": "You just started up (or your commentary did).",
           "change": "Something just changed.",
           "heartbeat": "Nothing new; a routine check-in."}[trigger]
    when = f"Bench day {day}, " if day else ""
    return f"{why}\n{when}time {time.strftime('%H:%M')}\nFacts:\n" + "\n".join(f"- {l}" for l in lines)


def clean(text: str) -> str:
    text = " ".join(text.strip().strip('"').split())
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS - 1].rstrip() + "…"


DAY_ZERO = "2026-11-04"   # Forrest Jr took the baton: bench day 1


def bench_day(now: float, day_zero: str = DAY_ZERO) -> int:
    import datetime as dt
    d0 = dt.date.fromisoformat(day_zero)
    return (dt.date.fromtimestamp(now) - d0).days + 1


def gps_fixed(status: dict) -> bool:
    for sec in status.get("sidebar") or []:
        if sec.get("key") == "gps":
            for r in sec.get("rows", []):
                if r.get("label") == "Position":
                    return r.get("value") not in (None, "", "–", "no fix")
    return False


class Memory:
    """What Forrest has learned, kept across restarts (data/commentary/memory.json).

    Pure bookkeeping: it notices genuine firsts and recoveries; Claude only voices them."""

    def __init__(self, path: Optional[Path] = None):
        self.path = path
        self.data = {"seen": {}, "firsts": {}}
        if path and path.exists():
            try:
                self.data.update(json.loads(path.read_text()))
            except ValueError:
                pass
        self._red: Optional[dict] = None          # this run only: {key: title} of red tiles
        self.data.setdefault("since", time.strftime("%Y-%m-%d"))
        self.since = self.data["since"]

    def learn(self, status: dict, now: float) -> list[str]:
        out = []
        v = status.get("vision") or {}
        for label in sorted({d.get("label") for d in v.get("detections", []) if d.get("label")}):
            if label not in self.data["seen"]:
                self.data["seen"][label] = now
                out.append(f"First: the first {label} in my memory log (kept since {self.since}).")
        if gps_fixed(status) and "gps_fix" not in self.data["firsts"]:
            self.data["firsts"]["gps_fix"] = now
            out.append("First: my first GPS fix in my memory log.")
        red = {t["key"]: t["title"] for t in _tiles(status) if t.get("level") == "bad"}
        if self._red is not None:
            for key, title in self._red.items():
                if key not in red:
                    out.append(f"Recovered: {title} is no longer red.")
        self._red = red
        if out and self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_state(self.path, self.data)
        return out


# ---------------------------------------------------------------------------
# Backends: say(system, user) -> text
# ---------------------------------------------------------------------------

class LocalClaude:
    """The Claude Code CLI on this Pi, headless: no tools, no saved session, no settings."""
    name = "local"

    def __init__(self, model: str = DEFAULT_MODEL, timeout: float = 120, run=subprocess.run,
                 workdir: Optional[Path] = None):
        self.model, self.timeout, self._run = model, timeout, run
        # an empty folder, so no project CLAUDE.md is picked up
        self.workdir = workdir or Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "forrest" / "commentary-cwd"

    def __call__(self, system: str, user: str) -> str:
        self.workdir.mkdir(parents=True, exist_ok=True)
        cmd = ["claude", "-p", "--tools", "", "--no-session-persistence", "--setting-sources", "",
               "--system-prompt", system, "--output-format", "json", "--model", self.model]
        r = self._run(cmd, input=user, capture_output=True, text=True, timeout=self.timeout,
                      cwd=self.workdir)
        try:
            out = json.loads(r.stdout)
        except ValueError:
            raise RuntimeError((r.stderr or r.stdout or f"claude exited {r.returncode}").strip()[:200])
        if out.get("is_error"):
            raise RuntimeError(str(out.get("result") or out.get("terminal_reason"))[:200])
        return out.get("result") or ""


class ApiClaude:
    """The Anthropic API. Server-side refusal fallback is on ("default" routing)."""
    name = "api"

    def __init__(self, model: str = DEFAULT_MODEL, client=None):
        self.model = model
        if client is None:
            import anthropic          # only needed for this backend
            client = anthropic.Anthropic()
        self.client = client

    def __call__(self, system: str, user: str) -> str:
        r = self.client.beta.messages.create(
            model=self.model, max_tokens=2000, system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": "low"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        if r.stop_reason == "refusal":
            raise RuntimeError("declined")
        return "".join(b.text for b in r.content if b.type == "text")


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------

def default_state_path() -> Path:
    run = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(run) / "forrest" / "commentary.json"


def fetch_status(url: str, timeout: float = 5) -> dict:
    with urllib.request.urlopen(url.rstrip("/") + "/api/status", timeout=timeout) as r:
        return json.loads(r.read())


def run(url: str, state_path: Path, log: DailyLog, backend: Callable[[str, str], str],
        every_s: float = 10, heartbeat: float = HEARTBEAT_S, max_loops: Optional[int] = None,
        memory: Optional[Memory] = None, day_zero: str = DAY_ZERO,
        get=fetch_status, wall=time.time, sleep=time.sleep,
        say: Callable[[str], None] = print) -> list[dict]:
    """Check the dashboard every `every_s`; speak on start, on change, and on the heartbeat."""
    entries: list[dict] = []
    last_t = last_sig = None
    error: Optional[str] = None
    loops = 0
    memory = memory or Memory()
    pending: list[str] = []                       # firsts / recoveries not yet spoken
    while max_loops is None or loops < max_loops:
        loops += 1
        now = wall()
        try:
            status = get(url)
        except Exception as e:                      # dashboard down: say so, keep trying
            error = f"dashboard unreachable: {e}"
            status = None
        if status is not None:
            pending += memory.learn(status, now)
            sig = signature(status)
            trigger = due(now, last_t, last_sig, sig, heartbeat)
            if trigger is None and pending and now - last_t >= MIN_GAP_S:
                trigger = "change"
            if trigger:
                lines = facts(status)
                n_alerts = sum(1 for l in lines if l.startswith(("RED", "AMBER")))
                lines = lines[:n_alerts] + pending + lines[n_alerts:]
                try:
                    text = clean(backend(SYSTEM_PROMPT, prompt(lines, trigger, bench_day(now, day_zero))))
                    if not text:
                        raise RuntimeError("empty reply")
                    rec = {"t": now, "text": text, "trigger": trigger, "facts": lines,
                           "backend": getattr(backend, "name", "?"),
                           "model": getattr(backend, "model", None)}
                    entries = (entries + [rec])[-KEEP:]
                    log.write(rec)
                    pending = []
                    error = None
                    say(f"[{trigger}] {text}")
                except Exception as e:
                    error = f"{type(e).__name__}: {e}"[:200]
                    say(f"commentary failed: {error}")
                # wait a full heartbeat (not min_gap) after a failure, so a dead backend isn't hammered
                last_t, last_sig = now, sig
        write_state(state_path, {"t": now, "ok": error is None, "error": error,
                                 "backend": getattr(backend, "name", "?"),
                                 "heartbeat_s": heartbeat, "entries": entries[::-1]})
        if max_loops is None or loops < max_loops:
            sleep(every_s)
    return entries

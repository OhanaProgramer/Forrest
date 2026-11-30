import json
from types import SimpleNamespace

from forrest.health import commentator as cm


def _status(hailo="ok", dets=("person",), fps=30.0):
    return {
        "hardware": {"tiles": [
            {"key": "hailo", "title": "AI HAT", "value": "failed" if hailo == "bad" else "41.0 °C",
             "detail": "HAILO_DRIVER_OPERATION_FAILED" if hailo == "bad" else "Hailo-8 · 30 fps",
             "level": hailo},
            {"key": "cpu", "title": "CPU load", "value": "12%", "detail": "", "level": "ok"}]},
        "pico": {"tiles": []},
        "vision": {"running": hailo != "bad", "fps": fps,
                   "detections": [{"label": d} for d in dets]},
        "lidar": {"running": False, "error": None},
        "sidebar": [{"title": "Environment", "rows": [
            {"label": "Temp", "value": "22.4 °C"}, {"label": "Gas", "value": "–"}]}],
        "commentary": {"entries": [{"text": "ignored"}]},
    }


def test_facts_put_red_first_and_skip_empty_rows():
    lines = cm.facts(_status(hailo="bad"))
    assert lines[0] == "RED: AI HAT failed (HAILO_DRIVER_OPERATION_FAILED)"
    assert "All systems normal." not in lines
    assert "Camera: off (not running)." in lines
    assert "Environment: Temp 22.4 °C." in lines          # the "–" gas row is left out
    ok = cm.facts(_status(dets=("person", "person", "dog")))
    assert ok[0] == "All systems normal."
    assert "Camera: 30 fps, seeing 2 person, 1 dog." in ok
    assert "LIDAR: off (switched off)." in ok


def test_due_start_change_heartbeat_and_min_gap():
    a, b = cm.signature(_status()), cm.signature(_status(hailo="bad"))
    assert cm.due(0, None, None, a) == "start"
    assert cm.due(10, 0, a, b) is None                     # changed, but too soon
    assert cm.due(30, 0, a, b) == "change"
    assert cm.due(30, 0, a, a) is None
    assert cm.due(300, 0, a, a) == "heartbeat"
    # a new detection label counts as a change; another of the same does not
    assert cm.signature(_status(dets=("person", "person"))) == a
    assert cm.signature(_status(dets=("dog",))) != a


def test_clean_trims_and_caps():
    assert cm.clean('  "Hello\n  crew."  ') == "Hello crew."
    assert len(cm.clean("x" * 500)) == cm.MAX_CHARS


def test_local_backend_runs_claude_headless(tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return SimpleNamespace(stdout=json.dumps({"is_error": False, "result": "All quiet."}),
                               stderr="", returncode=0)

    b = cm.LocalClaude("claude-opus-5-5", run=fake_run, workdir=tmp_path / "cwd")
    assert b("SYS", "facts") == "All quiet."
    cmd = seen["cmd"]
    assert cmd[:2] == ["claude", "-p"] and cmd[cmd.index("--tools") + 1] == ""
    assert "--no-session-persistence" in cmd and cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
    assert seen["kw"]["input"] == "facts" and seen["kw"]["cwd"] == tmp_path / "cwd"


def test_local_backend_raises_on_error():
    def fake_run(cmd, **kw):
        return SimpleNamespace(stdout=json.dumps({"is_error": True, "result": "OAuth session expired"}),
                               stderr="", returncode=1)
    try:
        cm.LocalClaude(run=fake_run)("S", "U")
    except RuntimeError as e:
        assert "OAuth" in str(e)
    else:
        raise AssertionError("should raise")


class _Log:
    def __init__(self):
        self.rows = []

    def write(self, rec):
        self.rows.append(rec)


def test_run_speaks_on_start_and_change_and_survives_failures(tmp_path):
    statuses = iter([_status(), _status(), _status(hailo="bad"), _status(hailo="bad")])
    times = iter([0, 5, 30, 40])
    calls = []

    def backend(system, user):
        calls.append(user)
        if len(calls) == 2:
            return "AI chip down. I'm squinting."
        return "Morning, crew."

    state, log = tmp_path / "c.json", _Log()
    out = cm.run("http://x", state, log, backend, max_loops=4, get=lambda url: next(statuses),
                 wall=lambda: next(times), sleep=lambda s: None, say=lambda s: None)
    assert [e["trigger"] for e in out] == ["start", "change"]
    assert out[1]["facts"][0].startswith("RED: AI HAT")    # facts stored with the line
    assert "Something just changed." in calls[1]
    snap = json.loads(state.read_text())
    assert snap["ok"] and snap["entries"][0]["text"] == "AI chip down. I'm squinting."  # newest first
    assert len(log.rows) == 2

    # backend down: state says so, loop keeps going, no entry logged
    def broken(system, user):
        raise RuntimeError("OAuth session expired")
    cm.run("http://x", state, _Log(), broken, max_loops=1, get=lambda url: _status(),
           wall=lambda: 0, sleep=lambda s: None, say=lambda s: None)
    snap = json.loads(state.read_text())
    assert not snap["ok"] and "OAuth" in snap["error"] and snap["entries"] == []

    # dashboard down: no model call, state says why
    def down(url):
        raise OSError("connection refused")
    cm.run("http://x", state, _Log(), broken, max_loops=1, get=down,
           wall=lambda: 0, sleep=lambda s: None, say=lambda s: None)
    assert "dashboard unreachable" in json.loads(state.read_text())["error"]


def _gps(value):
    return {"key": "gps", "title": "Position", "rows": [{"label": "Position", "value": value},
                                                       {"label": "Satellites", "value": "7"}]}


def test_exact_position_never_leaves_the_pi():
    st = _status(); st["sidebar"].append(_gps("33.44838, -112.07404"))
    lines = cm.facts(st)
    assert "Position: Position fixed, Satellites 7." in lines
    assert not any("33.448" in l for l in lines)


def test_bench_day_counts_from_day_zero():
    import datetime as dt
    t = dt.datetime(2026, 11, 29, 18, 0).timestamp()
    assert cm.bench_day(t) == 26
    assert cm.bench_day(t, "2026-11-29") == 1


def test_memory_learns_firsts_once_and_recoveries(tmp_path):
    m = cm.Memory(tmp_path / "memory.json")
    first = m.learn(_status(dets=("person",)), 1.0)
    assert len(first) == 1 and first[0].startswith("First: the first person")
    assert m.learn(_status(dets=("person",)), 2.0) == []           # not a first twice
    st = _status(); st["sidebar"].append(_gps("33.4, -112.0"))
    assert m.learn(st, 3.0) == ["First: my first GPS fix in my memory log."]
    assert m.learn(_status(hailo="bad", dets=()), 4.0) == []
    assert m.learn(_status(dets=()), 5.0) == ["Recovered: AI HAT is no longer red."]
    again = cm.Memory(tmp_path / "memory.json")                      # survives a restart
    assert "person" in again.data["seen"] and "gps_fix" in again.data["firsts"]


def test_run_speaks_a_first_and_puts_it_after_alerts(tmp_path):
    seen = []
    statuses = iter([_status(dets=()), _status(dets=("dog",))])
    times = iter([0, 400])
    cm.run("http://x", tmp_path / "c.json", _Log(), lambda s, u: seen.append(u) or "ok",
           max_loops=2, get=lambda url: next(statuses), wall=lambda: next(times),
           sleep=lambda s: None, say=lambda s: None, memory=cm.Memory(tmp_path / "m.json"))
    assert "Bench day" in seen[0]
    assert "- First: the first dog" in seen[1].split("Facts:")[1].splitlines()[1]

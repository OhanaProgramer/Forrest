"""PA1010D GPS on the sensor Pico W without hardware: NMEA checksum, line
reassembly from I2C reads, RMC/GGA parsing (firmware), the monitor's GPS state
and log, the dashboard panel and sidebar rows."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware/pico/sensors"))
import pa1010d  # noqa: E402

from forrest.dashboard import sensors as sp  # noqa: E402
from forrest.dashboard.sidebar import sidebar  # noqa: E402
from forrest.health import sensor_monitor as sm  # noqa: E402

# seen on Jr 2026-11-29, indoors, cold start
NOFIX_RMC = "$GNRMC,001022.100,V,,,,,0.00,0.00,060180,,,N*5C"
NOFIX_GGA = "$GNGGA,001023.100,,,,,0,0,,,M,,M,,*57"
# NMEA 0183 reference sentences (not yet seen from this module with a fix)
FIX_RMC = "$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A"
FIX_GGA = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"


def test_checksum_and_command():
    assert pa1010d.valid(NOFIX_RMC) and pa1010d.valid(FIX_RMC) and pa1010d.valid(FIX_GGA)
    assert not pa1010d.valid(NOFIX_RMC[:-1] + "D")        # one wrong digit
    assert not pa1010d.valid("$GLGSA,A,1,,,,,,,,,,")       # cut off mid-read (seen 11-29)
    assert pa1010d.command("PMTK010,001") == b"$PMTK010,001*2E\r\n"   # the module's own boot line
    assert pa1010d.RMC_GGA_ONLY.endswith(b"*28\r\n")


def test_line_buffer_drops_padding_and_joins_split_reads():
    lb = pa1010d.LineBuffer()
    a = (NOFIX_RMC + "\r\n" + NOFIX_GGA).encode()
    assert lb.feed(b"\n\n\n" + a[:20]) == []
    assert lb.feed(a[20:] + b"\n\n\n") == [NOFIX_RMC]          # padding '\n' is not a line end
    assert lb.feed(b"\r\n\n\n") == [NOFIX_GGA]
    assert lb.feed(b"$GLGSA,A,1,,," + NOFIX_RMC.encode() + b"\r\n") == [NOFIX_RMC]   # cut line dropped
    assert lb.feed(b"x" * 200 + b"\r\n") == []


def test_fix_from_nofix_sentences():
    f = pa1010d.Fix()
    assert f.update(NOFIX_RMC) == "RMC" and f.update(NOFIX_GGA) == "GGA"
    assert f.update("$GPGSA,A,1,,,,,,,,,,,,,,,*1E") is None and f.sentences == 3
    r = f.report()
    assert r["fix"] is False and r["sats"] == 0 and r["lat"] is None and r["alt"] is None
    assert r["utc"] == "001022" and r["date"] == "060180"
    assert f.update(NOFIX_RMC[:-1] + "0") is None and f.bad == 1


def test_fix_with_position():
    f = pa1010d.Fix()
    f.update(FIX_RMC)
    assert f.report()["fix"] is False                       # RMC says A but GGA not seen yet
    f.update(FIX_GGA)
    r = f.report()
    assert r["fix"] and r["q"] == 1 and r["sats"] == 8 and r["hdop"] == 0.9 and r["alt"] == 545.4
    assert r["lat"] == 48.1173 and r["lon"] == 11.516667
    assert r["kmh"] == 41.5 and r["course"] == 84.4
    assert pa1010d._deg("3326.9026", "N") == 33.448377 and pa1010d._deg("11204.4422", "W") == -112.074037


class FakeI2C:
    def __init__(self, chunks):
        self.chunks, self.written = list(chunks), []

    def readfrom(self, addr, n):
        return self.chunks.pop(0) if self.chunks else b"\n" * n

    def writeto(self, addr, data):
        self.written.append(data)


def test_driver_poll():
    i2c = FakeI2C([b"\n", (FIX_RMC + "\r\n" + FIX_GGA[:30]).encode(), (FIX_GGA[30:] + "\r\n").encode()])
    g = pa1010d.PA1010D(i2c)
    assert i2c.written == [pa1010d.RMC_GGA_ONLY]
    assert g.poll() == ["RMC"] and g.poll() == ["GGA"] and g.poll() == []
    assert g.fix.report()["fix"]


# -- Pi side ---------------------------------------------------------------------

def _gps(fix, **over):
    d = {"k": "GPS", "fix": fix, "q": 1 if fix else 0, "sats": 8 if fix else 0, "hdop": 0.9 if fix else None,
         "lat": 33.448377 if fix else None, "lon": -112.07403 if fix else None, "alt": 1601.4 if fix else None,
         "kmh": 7.7 if fix else None, "course": 84.4 if fix else None, "utc": "001022", "date": "291126", "ms": 5}
    d.update(over)
    return d


def test_monitor_gps_log_and_fix_changes():
    st = sm.SensorState(0.0)
    assert [r["kind"] for r in st.apply(_gps(False), 1.0)] == ["GPS"]
    assert st.apply(_gps(False), 2.0) == []                      # every LOG_GPS_S
    recs = st.apply(_gps(True), 3.0)
    assert [r["kind"] for r in recs] == ["GPS_FIX"] and recs[0]["text"] == "fix" and recs[0]["sats"] == 8
    assert st.gps["lat"] == 33.448377 and st.gps["at"] == 3.0
    assert [r["kind"] for r in st.apply(_gps(False), 12.0)] == ["GPS_FIX", "GPS"]
    assert [r["kind"] for r in st.apply({"k": "GPS", "err": "no sensor: [Errno 19] ENODEV"}, 13.0)] == ["GPS_ERR"]
    assert st.gps is None and st.snapshot(14.0)["gps_err"].endswith("ENODEV")
    st.set_link("error", 15.0, "gone")
    assert st.gps is None


NOW = 1000.0


def _snap(gps, **over):
    s = {"updated": NOW - 0.2, "link": "up", "since": NOW - 60, "error": None, "fw": "sensors 2",
         "env": {"t": 22.8, "rh": 40.7, "p": 831.3, "gas": 16500, "gas_low": False, "n": 9, "at": NOW - 2},
         "env_err": None,
         "acc": {"x": 0.0, "y": 0.0, "z": 1.0, "tilt": 1, "face": "up", "peak": 1.01, "down": False, "at": NOW - 0.5},
         "acc_err": None, "gps": gps, "gps_err": None, "events": []}
    s.update(over)
    return s


def _rows(sections):
    return {r["label"]: r for r in next(x for x in sections if x["key"] == "gps")["rows"]}


def test_panel_and_sidebar_gps():
    fixed = {k: v for k, v in _gps(True).items() if k not in ("k", "ms")} | {"at": NOW - 0.5}
    p = sp.panel(_snap(fixed), NOW)
    assert p["gps"]["fix"] and p["gps"]["alt_m"] == 1601.4 and p["tile"]["value"] == "up"
    g = _rows(sidebar(gps=p["gps"], gps_why=p["gps_why"]))
    assert g["Position"]["value"] == "33.44838, -112.07403" and g["Speed"]["value"] == "7.7 km/h"

    nofix = {k: v for k, v in _gps(False).items() if k not in ("k", "ms")} | {"at": NOW - 0.5}
    p = sp.panel(_snap(nofix), NOW)
    g = _rows(sidebar(gps=p["gps"], gps_why=p["gps_why"]))
    assert g["Position"]["value"] == "no fix" and g["Position"]["level"] == "warn"
    assert g["Satellites"]["value"] == "0" and p["tile"]["value"] == "up"   # no fix is not a fault

    stale = sp.panel(_snap({**nofix, "at": NOW - 30}), NOW)
    assert stale["gps"] is None and "30 s ago" in stale["gps_why"] and stale["tile"]["value"] == "partial"
    err = sp.panel(_snap(None, gps_err="no sensor: [Errno 19] ENODEV"), NOW)
    assert "ENODEV" in err["gps_why"] and "GPS" in err["tile"]["detail"]
    assert _rows(sidebar(gps=None, gps_why=err["gps_why"]))["Position"]["detail"].startswith("GPS:")

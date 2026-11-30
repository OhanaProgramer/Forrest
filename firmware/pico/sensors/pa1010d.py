# Adafruit Mini GPS PA1010D (MediaTek MT3333, GPS + GLONASS) over I2C, for
# MicroPython (also imports under CPython so the NMEA parsing is tested on the host).
#
# Address 0x10. The module streams NMEA text. An I2C read returns up to 255
# bytes, and when it has nothing to send it pads with '\n' (0x0A). So a real line
# end is "\r\n", and a '\n' without a '\r' before it is padding. A sentence can be
# split across reads, so bytes are collected until "\r\n".
# Default output is RMC, VTG, GGA, GSA, GSV at 1 Hz. We ask for RMC + GGA only
# (PMTK314), which cuts I2C traffic to about 150 bytes/s.
# Seen on Jr 2026-11-29: 0x10 on the sensor Pico W chain, boots with
# "$PMTK011,MTKGPS" / "$PMTK010,001", indoors 0 satellites (no fix).
# RMC/GGA parsing: from the NMEA 0183 format, not yet seen with a real fix.

ADDR = 0x10
READ_LEN = 128             # 128 bytes / 100 ms = 1.28 kB/s of room for ~150 B/s
MAX_LINE = 120             # NMEA max is 82; longer = junk, drop it
KNOT_KMH = 1.852


def checksum(body):
    """XOR of the characters between '$' and '*' -> two hex digits."""
    c = 0
    for ch in body:
        c ^= ord(ch)
    return "%02X" % c


def command(body):
    """'PMTK314,...' -> b'$PMTK314,...*CS\\r\\n'"""
    return ("$%s*%s\r\n" % (body, checksum(body))).encode()


# RMC + GGA once a fix interval, nothing else (fields: GLL RMC VTG GGA GSA GSV ...)
RMC_GGA_ONLY = command("PMTK314,0,1,0,1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0")


def valid(line):
    """'$GNRMC,...*5C' -> True if it is a sentence with a correct checksum."""
    if not line.startswith("$") or len(line) < 4 or line[-3] != "*":
        return False
    return checksum(line[1:-3]) == line[-2:].upper()


def _deg(value, hemi):
    """NMEA 'ddmm.mmmm' / 'dddmm.mmmm' + N/S/E/W -> signed decimal degrees."""
    if not value:
        return None
    dot = value.find(".")
    if dot < 3:
        return None
    d = int(value[:dot - 2]) + float(value[dot - 2:]) / 60.0
    return round(-d if hemi in ("S", "W") else d, 6)


def _f(v):
    try:
        return float(v)
    except ValueError:
        return None


class Fix:
    """The latest position, built from RMC (fix valid, speed, course, date) and
    GGA (fix quality, satellites used, HDOP, altitude). update() takes one line."""

    def __init__(self):
        self.ok = False        # RMC status A
        self.q = 0             # GGA fix quality: 0 none, 1 GPS, 2 DGPS
        self.sats = 0
        self.hdop = None
        self.alt = None
        self.lat = self.lon = None
        self.kmh = self.course = None
        self.utc = self.date = None
        self.sentences = 0
        self.bad = 0           # checksum failures

    def update(self, line):
        """One NMEA line (no \\r\\n). Returns the sentence type it used, or None."""
        if not valid(line):
            if line.startswith("$"):
                self.bad += 1
            return None
        self.sentences += 1
        f = line[1:-3].split(",")
        kind = f[0][2:]
        if kind == "RMC" and len(f) >= 10:
            self.utc = f[1][:6] or None
            self.ok = f[2] == "A"
            if self.ok:
                self.lat, self.lon = _deg(f[3], f[4]), _deg(f[5], f[6])
                kn = _f(f[7])
                self.kmh = None if kn is None else round(kn * KNOT_KMH, 1)
                self.course = _f(f[8])
            else:
                self.lat = self.lon = self.kmh = self.course = None
            self.date = f[9] or None
            return kind
        if kind == "GGA" and len(f) >= 10:
            self.q = int(f[6]) if f[6].isdigit() else 0
            self.sats = int(f[7]) if f[7].isdigit() else 0
            self.hdop = _f(f[8])
            self.alt = _f(f[9]) if self.q else None
            return kind
        return None

    def report(self):
        """-> the GPS line's fields (main.py adds "k" and "ms")."""
        fix = self.ok and self.q > 0
        return {"fix": fix, "q": self.q, "sats": self.sats, "hdop": self.hdop,
                "lat": self.lat if fix else None, "lon": self.lon if fix else None,
                "alt": self.alt if fix else None, "kmh": self.kmh if fix else None,
                "course": self.course if fix else None, "utc": self.utc, "date": self.date}


class LineBuffer:
    """Bytes from the I2C reads -> complete NMEA lines. Drops the '\\n' padding."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        lines = []
        for b in data:
            if b == 0x0A:
                if self.buf and self.buf[-1] == 0x0D:
                    line = bytes(self.buf[:-1]).decode("ascii", "replace")
                    i = line.find("$")
                    if i >= 0:
                        lines.append(line[i:])
                    self.buf = bytearray()
                # else: padding, ignore
            elif b == 0x24 and self.buf:       # '$' mid-buffer: the earlier line was cut, restart
                self.buf = bytearray(b"$")
            else:
                self.buf.append(b)
                if len(self.buf) > MAX_LINE:
                    self.buf = bytearray()
        return lines


class PA1010D:
    def __init__(self, i2c, addr=ADDR):
        self.i2c, self.addr = i2c, addr
        self.lines = LineBuffer()
        self.fix = Fix()
        self.i2c.readfrom(self.addr, 1)                  # OSError (ENODEV) if it isn't there
        self.i2c.writeto(self.addr, RMC_GGA_ONLY)

    def poll(self):
        """Read what the module has; returns the sentence types parsed (OSError on I2C trouble)."""
        got = []
        for line in self.lines.feed(self.i2c.readfrom(self.addr, READ_LEN)):
            k = self.fix.update(line)
            if k:
                got.append(k)
        return got

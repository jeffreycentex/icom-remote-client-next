"""Quick-tune buttons: up to 15 named frequencies read from a text file.

File: <settings dir>/quicktune.txt (see restore.default_dir). One button per
line, "name, frequency in kHz[, mode[, offset[, tone_or_dcs]]]"; blank lines
and lines starting with # are skipped. Names longer than 10 characters are cut.
No file = no buttons.

    # name, kHz[, mode[, offset[, tone/dcs]]]
    40mFT8, 7074.00
    20mSSB, 14250.00, USB
    2mRptr, 146940.00, FM, -600, 88.5
    70cmR, 446000.00, FM, +5000, D023
"""

from dataclasses import dataclass
import logging
import os
import re

from .restore import default_dir
from .state import UI_MODES

log = logging.getLogger(__name__)

FILE_NAME = "quicktune.txt"
MAX_BUTTONS = 15
MAX_LABEL = 10


@dataclass(frozen=True)
class Preset:
    name: str
    freq_hz: int
    mode: str | None = None
    offset_hz: int | None = None
    tone: tuple | None = None        # ("off", None) | ("tone", hz) | ("tsql", hz) | ("dcs", (code, polarity))


def default_path():
    return os.path.join(default_dir(), FILE_NAME)


def _parse_offset(text):
    s = text.strip().lower()
    if not s:
        return None
    if s in ("0", "simplex", "off", "none"):
        return 0
    mult = 1000.0
    if s.endswith("mhz"):
        mult = 1_000_000.0
        s = s[:-3].strip()
    elif s.endswith("khz"):
        mult = 1000.0
        s = s[:-3].strip()
    elif s.endswith("hz"):
        mult = 1.0
        s = s[:-2].strip()
    return int(round(float(s) * mult))


def _parse_tone(text):
    s = text.strip()
    if not s:
        return None
    low = s.lower()
    if low in ("off", "none", "0"):
        return ("off", None)
    m = re.fullmatch(r"(?:dcs|d)\s*([0-7]{3})([ni]?)", low)
    if m:
        code = int(m.group(1))
        pol = 0x11 if m.group(2) == "i" else 0x00
        return ("dcs", (code, pol))
    m = re.fullmatch(r"(tsql|t|tone|ctcss)?\s*(\d+(?:\.\d+)?)\s*(?:hz)?", low)
    if m:
        kind = "tsql" if m.group(1) == "tsql" else "tone"
        hz = float(m.group(2))
        if not 60.0 <= hz <= 260.0:
            raise ValueError("tone frequency out of range")
        return (kind, round(hz, 1))
    raise ValueError("unrecognized tone/DCS %r" % text)


def format_offset(offset_hz):
    if offset_hz is None:
        return ""
    if offset_hz == 0:
        return "0"
    sign = "+" if offset_hz > 0 else "-"
    khz = abs(offset_hz) / 1000.0
    return "%s%g" % (sign, khz)


def format_tone(tone):
    if not tone:
        return ""
    kind, val = tone
    if kind == "off":
        return "off"
    if kind == "tone":
        return "%.1f" % val
    if kind == "tsql":
        return "TSQL %.1f" % val
    if kind == "dcs":
        code, pol = val
        return "D%03d%s" % (code, "I" if pol else "")
    return ""


def format_presets(presets):
    lines = ["# name, kHz[, mode[, offset[, tone/dcs]]]"]
    for p in presets:
        parts = [p.name, "%.3f" % (p.freq_hz / 1000.0)]
        if p.mode:
            parts.append(p.mode)
            if p.mode in ("FM", "FM-D"):
                off = format_offset(p.offset_hz)
                tone = format_tone(p.tone)
                if off or tone:
                    parts.append(off or "0")
                if tone:
                    parts.append(tone)
        lines.append(", ".join(parts))
    return "\n".join(lines) + "\n"


def parse_presets(text):
    """-> ([Preset, ...], [problem, ...]). Bad lines are skipped and reported."""
    entries, problems = [], []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        name = parts[0]
        if len(parts) < 2 or not name:
            problems.append("line %d: expected 'name, kHz': %r" % (n, line))
            continue
        try:
            hz = int(round(float(parts[1]) * 1000))
        except ValueError:
            problems.append("line %d: %r is not a frequency in kHz" % (n, parts[1]))
            continue
        if hz <= 0:
            problems.append("line %d: frequency must be above 0" % n)
            continue
        mode = None
        offset_hz = None
        tone = None
        if len(parts) >= 3 and parts[2]:
            cand = parts[2].upper()
            if cand not in UI_MODES:
                problems.append("line %d: unsupported mode %r" % (n, parts[2]))
                continue
            mode = cand
        if len(parts) >= 4 and parts[3]:
            if mode not in ("FM", "FM-D"):
                problems.append("line %d: offset is only used with FM mode" % n)
                continue
            try:
                offset_hz = _parse_offset(parts[3])
            except ValueError:
                problems.append("line %d: invalid offset %r" % (n, parts[3]))
                continue
        if len(parts) >= 5 and parts[4]:
            if mode not in ("FM", "FM-D"):
                problems.append("line %d: tone/DCS is only used with FM mode" % n)
                continue
            try:
                tone = _parse_tone(parts[4])
            except ValueError as e:
                problems.append("line %d: %s" % (n, e))
                continue
        if len(name) > MAX_LABEL:
            problems.append("line %d: name %r cut to %d characters" % (n, name, MAX_LABEL))
            name = name[:MAX_LABEL]
        if len(entries) == MAX_BUTTONS:
            problems.append("line %d: more than %d buttons; the rest are ignored" % (n, MAX_BUTTONS))
            break
        entries.append(Preset(name=name, freq_hz=hz, mode=mode, offset_hz=offset_hz, tone=tone))
    return entries, problems


def parse(text):
    """-> ([(label, hz)], [problem, ...]). Bad lines are skipped and reported."""
    entries, problems = parse_presets(text)
    return [(p.name, p.freq_hz) for p in entries], problems


def load_presets(path):
    """-> (entries, problems), or (None, []) when the file doesn't exist."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
    except FileNotFoundError:
        return None, []
    except OSError as e:
        return None, ["cannot read %s: %s" % (path, e)]
    entries, problems = parse_presets(text)
    for p in problems:
        log.warning("%s %s", FILE_NAME, p)
    return entries, problems


def load(path):
    """-> (entries, problems), or (None, []) when the file doesn't exist."""
    entries, problems = load_presets(path)
    if entries is None:
        return None, problems
    return [(p.name, p.freq_hz) for p in entries], problems

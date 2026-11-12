"""WaveDump's configuration files (UM2091 rev. 21, chap. 4) for one board: read one into a board of V17webDAQ, and
write a board as one (to run that board with wavedump by hand, or to keep the settings in WaveDump's form).

    python -m v17webdaq.core.wdconfig FILE.txt          what a file sets (as JSON), and the notes

The file: [COMMON] with the settings of the board (and individual settings for all channels), then a section
[n] per channel; # starts a comment; the lines from @OFF to @ON are skipped; settings are taken in their order, so
a later one wins (WRITE_REGISTER is always written last on the board). Reading into an existing board keeps the
board's own value of every setting the file does not have. Settings of other digitizer families (742, 740, 751:
DRS4_FREQUENCY, CORRECTION_LEVEL, FAST_TRIGGER, GROUP_TRG_ENABLE_MASK, ENABLE_DES_MODE, DECIMATION_FACTOR, ...)
and GNUPLOT_PATH have no meaning for a 725/730 and are noted as not used.
"""

from __future__ import annotations

import copy
import json
import re
import sys

from v17webdaq.core import config as C

YES_NO = {"YES": True, "NO": False}
COMMON_KEYS = ("OPEN", "RECORD_LENGTH", "POST_TRIGGER", "EXTERNAL_TRIGGER", "FPIO_LEVEL", "OUTPUT_FILE_FORMAT",
               "OUTPUT_FILE_HEADER", "TEST_PATTERN", "WRITE_REGISTER", "MAX_NUM_EVENTS_BLT", "USE_INTERRUPT",
               "SKIP_STARTUP_CALIBRATION")
CHANNEL_KEYS = ("ENABLE_INPUT", "BASELINE_LEVEL", "DC_OFFSET", "TRIGGER_THRESHOLD", "CHANNEL_TRIGGER", "PULSE_POLARITY")
NOT_HERE = {"DECIMATION_FACTOR": "only 724 and 740 boards decimate", "ENABLE_DES_MODE": "751 boards only",
            "DRS4_FREQUENCY": "742 boards only", "CORRECTION_LEVEL": "742 boards only", "FAST_TRIGGER": "742 boards only",
            "ENABLED_FAST_TRIGGER_DIGITIZING": "742 boards only", "GRP_CH_DC_OFFSET": "742 boards only",
            "GROUP_TRG_ENABLE_MASK": "740 boards only", "GNUPLOT_PATH": "V17webDAQ plots in the page",
            "RECORD_TIMESTAMP": "not a setting of WaveDump 3.12"}
LINK_WORDS = {"USB": "USB", "PCI": "PCI", "USB_A4818": "USB_A4818", "USB_A4818_V2718": "USB_A4818",
              "USB_A4818_V3718": "USB_A4818", "USB_A4818_V4718": "USB_A4818", "ETH_V4718": "ETH_V4718",
              "USB_V4718": "USB_V4718"}
SECTION_RE = re.compile(r"^\[([^\]]*)\]$")


def _hex(text: str) -> int:
    """A number as fscanf("%x") reads it: hex, with or without 0x."""
    t = text.strip().lower()
    return int(t[2:] if t.startswith("0x") else t, 16)


def _int(text: str) -> int:
    return int(float(text)) if re.fullmatch(r"[-+]?[0-9]+(\.0*)?", text.strip()) else int(text, 0)


def lines_of(text: str) -> list[tuple[int, list[str]]]:
    """(line number, tokens) of every line that counts: comments and the @OFF ... @ON blocks taken out."""
    out, skipping = [], False
    for no, raw in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.upper().startswith("@OFF"):
            skipping = True
            continue
        if line.upper().startswith("@ON"):
            skipping = False
            continue
        if not skipping:
            out.append((no, line.split()))
    return out


def read(text: str, board: C.Board | None = None) -> tuple[C.Board, list[str], set]:
    """(the board with the file's settings, notes about what was not taken or not understood, the settings the file
    set). Settings the file does not have keep the board's value (a new board: V17webDAQ's defaults)."""
    b = copy.deepcopy(board) if board is not None else C.Board()
    if not b.channels:
        b.channels = C.channels_for(b.model, n=b.n_channels)
    notes: list[str] = []
    seen: set = set()
    ch = -1                                 # -1: [COMMON], every channel
    for no, tok in lines_of(text):
        m = SECTION_RE.match(tok[0]) if len(tok) == 1 else None
        if m:
            name = m.group(1).strip()
            if name.upper() == "COMMON":
                ch = -1
            elif name.isdigit():
                ch = int(name)
                if ch >= len(b.channels):
                    notes.append(f"line {no}: [{name}]: {b.name} has channels 0-{len(b.channels) - 1}; its settings are "
                                 "not used")
                    ch = -2
            else:
                notes.append(f"line {no}: [{name}] is not a section of a 725/730 board (TR0 and TR1 are 742 boards'); "
                             "its settings are not used")
                ch = -2
            continue
        key, vals = tok[0].upper(), tok[1:]
        if ch == -2:
            continue
        try:
            if key in NOT_HERE:
                notes.append(f"line {no}: {key} not used: {NOT_HERE[key]}")
            elif key in COMMON_KEYS:
                if ch >= 0 and key != "WRITE_REGISTER":
                    notes.append(f"line {no}: {key} in [{ch}] applies to the whole board")
                _common(b, key, vals, no, notes)
                seen.add(key)
            elif key in CHANNEL_KEYS:
                targets = range(len(b.channels)) if ch == -1 else [ch]
                for c in targets:
                    _channel(b.channels[c], key, vals)
                seen.add(key if ch == -1 else f"{key}[{ch}]")
            else:
                shown = key if len(key) <= 40 else f"{key[:39]}…"
                notes.append(f"line {no}: {shown} is not a WaveDump setting V17webDAQ knows; not used")
        except (ValueError, IndexError, KeyError) as err:
            notes.append(f"line {no}: {' '.join(tok)}: {err or 'cannot read it'}; not used")
    return b, notes, seen


def _choice(vals: list[str], choices) -> str:
    v = vals[0].upper()
    if v not in choices:
        raise ValueError(f"{vals[0]} is not one of {', '.join(choices)}")
    return v


def _common(b: C.Board, key: str, vals: list[str], no: int, notes: list[str]) -> None:
    if key == "OPEN":
        link = LINK_WORDS.get(vals[0].upper())
        if link is None:
            raise ValueError(f"{vals[0]} is not a link type ({', '.join(sorted(LINK_WORDS))})")
        rest = vals[1:]
        b.link = link
        if link == "USB":                   # OPEN USB <link> <base>: no node over USB
            b.link_num, b.node = int(rest[0]), 0
            b.vme_base = _hex(rest[1]) if len(rest) > 1 else 0
        elif link == "ETH_V4718":
            b.host = rest[0]
            b.node, b.vme_base = (int(rest[1]), _hex(rest[2])) if len(rest) > 2 else (0, _hex(rest[1]) if len(rest) > 1 else 0)
        else:                               # PCI <link> <node> <base>; USB_A4818 / USB_V4718 <PID> <node> <base>
            first = int(rest[0])
            if link == "PCI":
                b.link_num = first
            else:
                b.pid = first
            b.node = int(rest[1]) if len(rest) > 1 else 0
            b.vme_base = _hex(rest[2]) if len(rest) > 2 else 0
    elif key == "RECORD_LENGTH":
        b.record_length = _int(vals[0])
    elif key == "POST_TRIGGER":
        b.post_trigger = _int(vals[0])
    elif key == "EXTERNAL_TRIGGER":
        b.external_trigger = _choice(vals, C.EXTERNAL_MODES)
    elif key == "FPIO_LEVEL":
        b.fpio_level = _choice(vals, C.IO_LEVELS)
    elif key == "OUTPUT_FILE_FORMAT":
        b.output_format = _choice(vals, C.OUTPUT_FORMATS)
    elif key == "OUTPUT_FILE_HEADER":
        b.output_header = YES_NO[_choice(vals, YES_NO)]
    elif key == "TEST_PATTERN":
        b.test_pattern = YES_NO[_choice(vals, YES_NO)]
    elif key == "MAX_NUM_EVENTS_BLT":
        b.max_events_blt = _int(vals[0])
    elif key == "USE_INTERRUPT":
        b.use_interrupt = _int(vals[0])
    elif key == "SKIP_STARTUP_CALIBRATION":
        b.startup_calibration = not YES_NO[_choice(vals, YES_NO)]
    elif key == "WRITE_REGISTER":
        addr, data = _hex(vals[0]), _hex(vals[1])
        mask = _hex(vals[2]) if len(vals) > 2 else 0xFFFFFFFF
        b.registers.append([addr, data, mask])


def _channel(ch: C.Channel, key: str, vals: list[str]) -> None:
    if key == "ENABLE_INPUT":
        ch.enabled = YES_NO[_choice(vals, YES_NO)]
    elif key == "BASELINE_LEVEL":
        ch.baseline, ch.baseline_level = "level", float(vals[0])
    elif key == "DC_OFFSET":
        ch.baseline, ch.dc_offset = "offset", float(vals[0])
    elif key == "TRIGGER_THRESHOLD":
        ch.threshold = _int(vals[0])
    elif key == "CHANNEL_TRIGGER":
        ch.trigger = _choice(vals, C.TRIGGER_MODES)
    elif key == "PULSE_POLARITY":
        ch.polarity = _choice(vals, C.POLARITIES)


def open_line(b: C.Board) -> str:
    if b.link == "USB":
        return f"OPEN USB {b.link_num} 0x{b.vme_base:08X}"
    if b.link == "PCI":
        return f"OPEN PCI {b.link_num} {b.node} 0x{b.vme_base:08X}"
    if b.link == "ETH_V4718":
        return f"OPEN ETH_V4718 {b.host} {b.node} 0x{b.vme_base:08X}"
    return f"OPEN {b.link} {b.pid} {b.node} 0x{b.vme_base:08X}"


def write(b: C.Board, title: str = "") -> str:
    """The board as a WaveDump configuration file. Every channel gets its own section with every setting (in the
    order WaveDump needs: PULSE_POLARITY before BASELINE_LEVEL, which uses it)."""
    yn = lambda x: "YES" if x else "NO"     # noqa: E731
    out = ["# ****************************************************************",
           f"# WaveDump configuration file of board {b.name} ({b.model})" + (f": {title}" if title else ""),
           "# written by V17webDAQ: run it with  wavedump THIS_FILE.txt",
           "# ****************************************************************", "", "[COMMON]", "",
           open_line(b), f"RECORD_LENGTH  {b.record_length}", f"POST_TRIGGER  {b.post_trigger}",
           f"EXTERNAL_TRIGGER  {b.external_trigger}", f"FPIO_LEVEL  {b.fpio_level}",
           f"OUTPUT_FILE_FORMAT  {b.output_format}", f"OUTPUT_FILE_HEADER  {yn(b.output_header)}",
           f"TEST_PATTERN  {yn(b.test_pattern)}", f"MAX_NUM_EVENTS_BLT  {b.max_events_blt}"]
    if b.use_interrupt:
        out.append(f"USE_INTERRUPT  {b.use_interrupt}")
    out.append(f"SKIP_STARTUP_CALIBRATION  {yn(not b.startup_calibration)}")
    for addr, data, mask in b.registers:
        out.append(f"WRITE_REGISTER  {addr:04X} {data:X} {mask:X}")
    for c, ch in enumerate(b.channels):
        out += ["", f"[{c}]", f"ENABLE_INPUT  {yn(ch.enabled)}", f"PULSE_POLARITY  {ch.polarity}"]
        out.append(f"BASELINE_LEVEL  {ch.baseline_level:g}" if ch.baseline == "level" else f"DC_OFFSET  {ch.dc_offset:g}")
        out += [f"TRIGGER_THRESHOLD  {ch.threshold}", f"CHANNEL_TRIGGER  {ch.trigger}"]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(__doc__)
        return 2
    with open(args[0], encoding="utf-8", errors="replace") as f:
        b, notes, seen = read(f.read())
    print(json.dumps({"board": C.to_dict(C.DaqConfig(boards=[b]))["boards"][0], "set": sorted(seen), "notes": notes},
                     indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

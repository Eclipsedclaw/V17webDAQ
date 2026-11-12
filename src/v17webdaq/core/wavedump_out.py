"""A board's data files as WaveDump's own output files (UM2091 rev. 21, OUTPUT_FILE_FORMAT and OUTPUT_FILE_HEADER;
WaveDump 3.12, WriteOutputFiles): one file per channel read out, every event appended in turn.

    python -m v17webdaq.core.wavedump_out RUN_BOARD.raw [OUT_FOLDER] [--format ASCII|BINARY] [--header|--no-header]

OUT_FOLDER: RUN_BOARD_wavedump beside the data file; the format and the header are the board's own settings (the
data file's header) unless given. Every part of the board's data (RUN_BOARD.raw, RUN_BOARD_001.raw, ...) goes into
the same files, in order.
    ASCII   waveN.txt: one sample per line (ADC counts); with the header, before the samples of each event:
                Record Length: <samples>
                BoardID: <board ID>
                Channel: <N>
                Event Number: <event counter>
                Pattern: 0x<PATTERN, 4 hex digits>
                Trigger Time Stamp: <trigger time tag, the 32-bit word>
                DC offset (DAC): 0x<the channel's DC offset, 4 hex digits>
    BINARY  waveN.dat: the samples as 16-bit unsigned integers (little-endian); with the header, before each event
            six 32-bit words: event size in bytes (24 + 2 x samples), board ID, pattern, channel, event counter,
            trigger time tag.
It prints "processed N %" lines and "wrote ..." at the end; exit code 0, or 2 when a file cannot be read or written.
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time

import numpy as np

from v17webdaq.core import rawdata


def folder_name(raw_path: str) -> str:
    """RUN_BOARD_wavedump beside the board's first data file (RUN_BOARD.raw; the parts _001, ... go there too)."""
    base = os.path.basename(raw_path)
    stem = base[:-4] if base.lower().endswith(".raw") else base
    if len(stem) > 4 and stem[-4] == "_" and stem[-3:].isdigit():
        stem = stem[:-4]
    return os.path.join(os.path.dirname(os.path.abspath(raw_path)), f"{stem}_wavedump")


def parts(raw_path: str) -> list[str]:
    """Every data file of the board of this file, in order (RUN_BOARD.raw, RUN_BOARD_001.raw, ...)."""
    folder = os.path.dirname(os.path.abspath(raw_path))
    base = os.path.basename(raw_path)
    stem = base[:-4] if base.lower().endswith(".raw") else base
    if len(stem) > 4 and stem[-4] == "_" and stem[-3:].isdigit():
        stem = stem[:-4]
    out = [os.path.join(folder, f"{stem}.raw")] if os.path.isfile(os.path.join(folder, f"{stem}.raw")) else []
    k = 1
    while os.path.isfile(os.path.join(folder, f"{stem}_{k:03d}.raw")):
        out.append(os.path.join(folder, f"{stem}_{k:03d}.raw"))
        k += 1
    return out or [os.path.abspath(raw_path)]


def ascii_samples(values: np.ndarray) -> bytes:
    """Samples as WaveDump writes them in ASCII ("%d\\n" each), fast: no Python loop over the samples."""
    v = np.asarray(values, dtype=np.int32).reshape(-1)
    if not len(v):
        return b""
    digits = np.stack([v // 10000 % 10, v // 1000 % 10, v // 100 % 10, v // 10 % 10, v % 10], axis=1) + 48
    nd = 1 + (v >= 10).astype(np.int32) + (v >= 100) + (v >= 1000) + (v >= 10000)
    keep = np.arange(5)[None, :] >= (5 - nd)[:, None]
    out = np.concatenate([digits, np.full((len(v), 1), 10)], axis=1).astype(np.uint8)
    keep = np.concatenate([keep, np.ones((len(v), 1), bool)], axis=1)
    return out[keep].tobytes()


def write(raw_path: str, out_dir: str | None = None, fmt: str | None = None, header: bool | None = None,
          report=None) -> dict:
    """Write the WaveDump files of the board of raw_path; returns what was written."""
    report = report or (lambda percent: None)
    files = parts(raw_path)
    first_header, _ = rawdata.read_header(files[0])
    board = first_header.get("board") if isinstance(first_header.get("board"), dict) else {}
    fmt = (fmt or board.get("output_format") or "ASCII").upper()
    if fmt not in ("ASCII", "BINARY"):
        raise ValueError(f"{fmt}: the format is ASCII or BINARY")
    header = bool(board.get("output_header")) if header is None else header
    out_dir = out_dir or folder_name(files[0])
    os.makedirs(out_dir, exist_ok=True)
    dc = {int(k): int(v) for k, v in (board.get("dc_offsets") or {}).items()}
    total = 0
    sizes = []
    for p in files:
        with rawdata.RawFile(p) as f:
            sizes.append(len(f.index()))
    n_all = max(1, sum(sizes))
    outs: dict[int, object] = {}
    ext = "txt" if fmt == "ASCII" else "dat"
    try:
        for p in files:
            with rawdata.RawFile(p) as f:
                for k0, h, channels, waves in f.batches(32 << 20):
                    m = len(waves)
                    for j, c in enumerate(channels):
                        out = outs.get(c)
                        if out is None:
                            path = os.path.join(out_dir, f"wave{c}.{ext}")
                            out = outs[c] = open(path, "w" if fmt == "ASCII" else "wb", buffering=8 << 20,
                                                 **({"encoding": "ascii", "newline": "\n"} if fmt == "ASCII" else {}))
                        w = waves[:, j, :]
                        n_s = w.shape[1]
                        if fmt == "ASCII":
                            if not header:
                                out.write(ascii_samples(w).decode("ascii"))
                                continue
                            for i in range(m):
                                out.write(f"Record Length: {n_s}\nBoardID: {int(h['board_id'][i]):2d}\nChannel: {c}\n"
                                          f"Event Number: {int(h['event_counter'][i])}\n"
                                          f"Pattern: 0x{int(h['pattern'][i]) & 0xFFFF:04X}\n"
                                          f"Trigger Time Stamp: {int(h['ttt'][i])}\n"
                                          f"DC offset (DAC): 0x{dc.get(c, 0) & 0xFFFF:04X}\n")
                                out.write(ascii_samples(w[i]).decode("ascii"))
                        else:
                            if not header:
                                out.write(w.astype("<u2").tobytes())
                                continue
                            for i in range(m):
                                out.write(struct.pack("<6I", 24 + 2 * n_s, int(h["board_id"][i]), int(h["pattern"][i]), c,
                                                      int(h["event_counter"][i]), int(h["ttt"][i])))
                                out.write(w[i].astype("<u2").tobytes())
                    total += m
                    report(100.0 * total / n_all)
    finally:
        for out in outs.values():
            out.close()
    return {"folder": out_dir, "format": fmt, "header": header, "events": total, "channels": sorted(outs),
            "files": [os.path.join(out_dir, f"wave{c}.{ext}") for c in sorted(outs)], "parts": len(files)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m v17webdaq.core.wavedump_out", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("raw")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--format", choices=("ASCII", "BINARY", "ascii", "binary"), default=None)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--header", dest="header", action="store_true", default=None)
    g.add_argument("--no-header", dest="header", action="store_false")
    args = ap.parse_args(argv)
    last = [0.0]

    def report(p):
        now = time.monotonic()
        if now - last[0] >= 1.0 or p >= 100:
            last[0] = now
            print(f"processed {p:.1f} %", flush=True)

    try:
        s = write(args.raw, args.out, args.format, args.header, report)
    except (OSError, rawdata.RawFormatError, ValueError) as err:
        print(f"ERROR: {err}", flush=True)
        return 2
    except Exception as err:
        print(f"ERROR: the WaveDump files failed: {err!r}", flush=True)
        return 2
    print(f"wrote {s['folder']}: {s['events']} events, channels {', '.join(str(c) for c in s['channels']) or 'none'} "
          f"({s['format']}, {'with' if s['header'] else 'without'} header)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

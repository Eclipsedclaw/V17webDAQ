"""The boards of one run in one ROOT file, trigger by trigger (WaveDump2's "multi-board single file"):

    python -m v17webdaq.core.eventbuild ANY_RAW_FILE_OF_THE_RUN [OUT.root] [--window NS]

OUT: RUN_built.root beside the run's data files. The run's files are found by its name in the same folder
(RUN_BOARD.raw and the parts RUN_BOARD_001.raw, ..., one board each, by their headers). The first board is the
reference: one entry per event of it, and for every other board the event that is the same trigger, found by time:
each board's time tag starts at its own start, and boards on independent clocks run some ppm apart, so each board's
times are mapped onto the reference's (an offset and a rate, t_ref = a t + b): first from the events at the start of
the run, the pairs whose times BETWEEN triggers agree (also when a board missed the first triggers, or the master
recorded a start pulse the others did not), then followed through the run, chunk by chunk, refitted from the
events just matched. An event matches when its mapped time is within the window (default: the run's sync window,
else 1000 ns) of the reference event's; each event of a board goes into one entry at most. A run without one
trigger for all its boards (each board triggering by itself on its own clock) cannot be built (exit code 3).
TTree "events":
    event_counter, timestamp, time_ns       of the reference event (UInt_t, ULong64_t: 8 ns since its start)
    n_boards                                how many boards have this trigger (UChar_t)
    complete                                every board has it (Bool_t)
    BOARD_found, BOARD_timestamp, BOARD_dt_ns, BOARD_event_counter
                                            per board: found, its timestamp, its time mapped onto the reference's
                                            less the reference's (ns), its own event counter (all 0 when not found)
    BOARD_chN                               per board and channel read out: the samples (UShort_t[n], zeros when the
                                            board does not have the trigger)
(BOARD: the board's name with anything but letters, digits and _ made _.) With it a TObjString "settings": the run,
the window, the reference, per board its files, model, sample time, record length, the events found, its offset
(ns) and rate (ppm) against the reference, and "ids_differ": how many found events have an event counter other
than the reference's (0 with a common trigger where no board lost one).
It prints "processed N %", then "check: N triggers of REF, M entries"; exit code 0 when they agree, 1 when they
differ, 2 when the files cannot be read or the building fails, 3 when the run cannot be built.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import numpy as np

from v17webdaq import __version__
from v17webdaq.core import rawdata
from v17webdaq.core.config import branch_name

BATCH_BYTES = 64 << 20
DRIFT = 200e-6              # independent oscillators: at most this apart
START_EVENTS = 64           # events at the start of the run used to find the first mapping
MAX_SHIFT = 8               # a board may miss (or have) this many triggers more than the reference at the start
CHUNK = 256                 # reference events per refit of the mapping


class NotMatchable(Exception):
    """The boards of the run do not share their triggers: their events cannot be matched."""


def safe(name: str) -> str:
    return branch_name(name)


def built_name(raw_path: str) -> str:
    header, _ = rawdata.read_header(raw_path)
    run = rawdata.name_part(header.get("run"))
    if not run:
        raise rawdata.RawFormatError(f"{os.path.basename(raw_path)}: its header names no run (or one that cannot be "
                                     "part of a file name)")
    return os.path.join(os.path.dirname(os.path.abspath(raw_path)), f"{run}_built.root")


def run_files(raw_path: str) -> tuple[str, list[dict]]:
    """(run name, boards in their order: {name, header, paths}) of the run of this file."""
    header, _ = rawdata.read_header(raw_path)
    run = header.get("run")
    folder = os.path.dirname(os.path.abspath(raw_path))
    if not rawdata.name_part(run):
        raise rawdata.RawFormatError(f"{raw_path}: its header names no run (or one that cannot be part of a file name)")
    boards: dict[str, dict] = {}
    for name in sorted(os.listdir(folder)):
        if not (name.startswith(f"{run}_") and name.endswith(".raw")):
            continue
        path = os.path.join(folder, name)
        try:
            h, _ = rawdata.read_header(path)
        except (OSError, rawdata.RawFormatError):
            continue
        if h.get("run") != run:
            continue
        b = h.get("board") or {}
        entry = boards.setdefault(b.get("name") or "?", {"name": b.get("name") or "?", "header": h, "paths": []})
        entry["paths"].append((int(h.get("file_index") or 0), path))
        if int(h.get("file_index") or 0) == 0:
            entry["header"] = h
    out = sorted(boards.values(), key=lambda e: int((e["header"].get("board") or {}).get("index") or 0))
    for e in out:
        e["paths"] = [p for _, p in sorted(e["paths"])]
    return run, out


def matchable(entries: list[dict]) -> str:
    """Why the events of these boards cannot be matched ("" when they can)."""
    if len(entries) < 2:
        return ""
    h = entries[0]["header"]
    if h.get("common_trigger") is False and h.get("clock") != "chain":
        return ("its boards did not share their triggers (each triggered by itself) and ran on their own clocks, so "
                "their events have no common time")
    return ""


class BoardEvents:
    """All events of one board (over its files): continuous counters, timestamps, and each event's file."""

    def __init__(self, entry: dict):
        self.name, self.header, self.paths = entry["name"], entry["header"], entry["paths"]
        self.files = [rawdata.RawFile(p) for p in self.paths]
        ids, ts, where = [], [], []
        wraps, prev, t_base, t_last = 0, None, 0, None
        for j, f in enumerate(self.files):
            hd = f.headers()
            raw = hd["event_counter"].astype(np.int64)
            if len(raw):
                cont, wraps = rawdata.unwrap_counter(raw, wraps, prev)
                prev = int(raw[-1])
                ids.append(cont)
                t = hd["timestamp"].astype(np.int64)
                if not f.ettt and t_last is not None:       # the parts of a run without the extended tag: their wraps
                    t_base = t_last >> rawdata.TTT_BITS << rawdata.TTT_BITS     # go on from those of the part before
                    if t[0] + t_base < t_last:
                        t_base += 1 << rawdata.TTT_BITS
                t = t + t_base
                t_last = int(t[-1])
                ts.append(t)
                where.append(np.stack([np.full(len(raw), j), np.arange(len(raw))], axis=1))
        self.ids = np.concatenate(ids) if ids else np.zeros(0, np.int64)
        self.ts = np.concatenate(ts) if ts else np.zeros(0, np.int64)
        self.where = np.concatenate(where) if where else np.zeros((0, 2), np.int64)
        mask = 0
        for f in self.files:
            hd = f.headers()
            if len(hd["ch_mask"]):
                mask |= int(np.bitwise_or.reduce(hd["ch_mask"].astype(np.int64)))
        self.channels = rawdata.mask_channels(mask)
        first = self.event(0) if len(self.ids) else None
        self.samples = first.samples if first is not None else 0

    def __len__(self) -> int:
        return len(self.ids)

    def event(self, k: int) -> rawdata.Event:
        j, e = self.where[k]
        return self.files[int(j)].event(int(e))

    def close(self) -> None:
        for f in self.files:
            f.close()


def first_mapping(ref: np.ndarray, ts: np.ndarray, window: int) -> tuple[float, float, int] | None:
    """(a, b, shift): the mapping t_ref = a t + b from the start of the run, and by how many events the board's
    start is shifted against the reference's: the shift whose times between triggers agree best."""
    n = min(START_EVENTS, len(ref), len(ts))
    if n < 2:
        if len(ref) and len(ts):
            return 1.0, float(ref[0] - ts[0]), 0
        return None
    best = None
    dr = np.diff(ref[:START_EVENTS + MAX_SHIFT].astype(np.float64))
    dk = np.diff(ts[:START_EVENTS + MAX_SHIFT].astype(np.float64))
    # the smallest shift first, so it wins a tie (with a periodic trigger every shift agrees)
    for s in sorted(range(-MAX_SHIFT, MAX_SHIFT + 1), key=abs):
        i0, j0 = (0, s) if s >= 0 else (-s, 0)
        m = min(len(dr) - i0, len(dk) - j0, START_EVENTS - 1)
        if m < 1:
            continue
        a, b = dr[i0:i0 + m], dk[j0:j0 + m]
        ok = np.abs(a - b) <= window + DRIFT * np.abs(a)
        score = int(ok.sum())
        if best is None or score > best[0]:
            best = (score, s, i0, j0, m, ok)
    if best is None or best[0] == 0:
        return 1.0, float(ref[0] - ts[0]), 0
    _, s, i0, j0, m, ok = best
    # the events on both sides of every interval that agrees are pairs
    idx = np.nonzero(ok)[0]
    pi = np.unique(np.concatenate([i0 + idx, i0 + idx + 1]))
    pj = pi - i0 + j0
    x, y = ts[pj].astype(np.float64), ref[pi].astype(np.float64)
    a = fit_rate(x, y)
    return a, float(np.median(y - a * x)), s


def fit_rate(x: np.ndarray, y: np.ndarray) -> float:
    """The rate a of y = a x + b (1 when the times span too little to tell, or come out far from 1)."""
    if len(x) < 3 or x.max() - x.min() < 1e6:              # under 8 ms: no rate to see
        return 1.0
    a = float(np.polyfit(x - x.mean(), y - y.mean(), 1)[0])
    return a if abs(a - 1.0) <= 1e-3 else 1.0


def match_board(ref: np.ndarray, ts: np.ndarray, window: int) -> tuple[np.ndarray, dict]:
    """For each reference event, the number of the board's event that is the same trigger (-1: none), and how the
    mapping came out."""
    out = np.full(len(ref), -1, np.int64)
    info = {"offset_ns": None, "rate_ppm": None, "start_shift": 0}
    m = first_mapping(ref, ts, window)
    if m is None:
        return out, info
    a, b, shift = m
    info["start_shift"] = shift
    last = len(ts) - 1
    last_used = -1
    for c0 in range(0, len(ref), CHUNK):
        q = ref[c0:c0 + CHUNK].astype(np.float64)
        pred = (q - b) / a                                   # where the board's event should be
        pos = np.searchsorted(ts, pred)
        lo, hi = np.clip(pos - 1, 0, last), np.minimum(pos, last)
        d_lo, d_hi = np.abs(ts[lo] - pred), np.abs(ts[hi] - pred)
        k = np.where(d_hi < d_lo, hi, lo)
        good = np.minimum(d_lo, d_hi) * a <= window
        k = np.where(good, k, -1)
        # an event of the board goes to one reference event at most (the first that took it): the predictions only
        # increase, so the same event comes in neighbouring entries
        sel = np.nonzero(k >= 0)[0]
        if len(sel):
            kk = k[sel]
            again = np.concatenate(([kk[0] <= last_used], kk[1:] == kk[:-1]))
            k[sel[again]] = -1
            if (k >= 0).any():
                last_used = int(k[k >= 0].max())
        out[c0:c0 + len(q)] = k
        hit = k >= 0
        if hit.sum() >= 8:                                   # refit from what was just matched
            x, y = ts[k[hit]].astype(np.float64), q[hit]
            span_a = fit_rate(x, y)
            a = span_a if span_a != 1.0 or a == 1.0 else a
            b = float(np.median(y - a * x))
    info["offset_ns"] = b * rawdata.TIMESTAMP_NS
    info["rate_ppm"] = (a - 1.0) * 1e6
    info["map"] = (a, b)
    return out, info


def build(raw_path: str, out_path: str, window_ns: float | None = None, report=None) -> dict:
    import uproot
    report = report or (lambda percent: None)
    run, entries = run_files(raw_path)
    if not entries:
        raise rawdata.RawFormatError(f"no data files of run {run} beside {raw_path}")
    why = matchable(entries)
    if why:
        raise NotMatchable(f"run {run}: {why}")
    if window_ns is None:
        cfg = entries[0]["header"].get("config") or {}
        window_ns = float(((cfg.get("run") or {}).get("sync_window_ns")) or 1000)
    window = max(1, int(round(window_ns / rawdata.TIMESTAMP_NS)))
    boards = [BoardEvents(e) for e in entries]
    try:
        ref = boards[0]
        n = len(ref)
        match, maps = {}, {}
        for b in boards:
            if b is ref:
                match[b.name] = np.arange(n, dtype=np.int64)
                maps[b.name] = {"offset_ns": 0.0, "rate_ppm": 0.0, "start_shift": 0, "map": (1.0, 0.0)}
            else:
                match[b.name], maps[b.name] = match_board(ref.ts, b.ts, window)
        found_total, ids_differ = {}, {}
        for b in boards:
            k = match[b.name]
            hit = k >= 0
            found_total[b.name] = int(hit.sum())
            diff = b.ids[k[hit]] - ref.ids[hit] if len(b) and hit.any() else np.zeros(0, np.int64)
            ids_differ[b.name] = int((diff != diff[0]).sum()) if len(diff) else 0     # (a shift at the start is no
                                                                                      # difference: a start pulse)
        per_entry = sum(2 * len(b.channels) * b.samples + 64 for b in boards)
        batch = int(max(1, BATCH_BYTES // per_entry))
        types = {"event_counter": np.uint32, "timestamp": np.uint64, "time_ns": np.uint64, "n_boards": np.uint8,
                 "complete": np.bool_}
        for b in boards:
            s = safe(b.name)
            types.update({f"{s}_found": np.bool_, f"{s}_timestamp": np.uint64, f"{s}_dt_ns": np.int64,
                          f"{s}_event_counter": np.uint32})
            for c in b.channels:
                types[f"{s}_ch{c}"] = ("u2", (b.samples,))
        complete_total = 0
        with uproot.recreate(out_path) as out:
            tree = out.mktree("events", types, title=f"{run}: every board, one entry per trigger of {ref.name}")
            for a0 in range(0, n, batch):
                z = min(n, a0 + batch)
                m = z - a0
                ts0 = ref.ts[a0:z]
                data = {"event_counter": (ref.ids[a0:z] & 0xFFFFFF).astype(np.uint32), "timestamp": ts0.astype(np.uint64),
                        "time_ns": (ts0 * rawdata.TIMESTAMP_NS).astype(np.uint64)}
                count = np.zeros(m, np.uint8)
                for b in boards:
                    s = safe(b.name)
                    k = match[b.name][a0:z]
                    found = k >= 0
                    kk = np.maximum(k, 0)
                    have = len(b) > 0
                    count += found.astype(np.uint8)
                    a_, b_ = maps[b.name].get("map", (1.0, 0.0))
                    data[f"{s}_found"] = found
                    data[f"{s}_timestamp"] = np.where(found, b.ts[kk], 0).astype(np.uint64) if have else np.zeros(m, np.uint64)
                    mapped = a_ * b.ts[kk].astype(np.float64) + b_ if have else np.zeros(m)
                    data[f"{s}_dt_ns"] = (np.where(found, np.round((mapped - ts0) * rawdata.TIMESTAMP_NS), 0)).astype(np.int64)
                    data[f"{s}_event_counter"] = np.where(found, b.ids[kk] & 0xFFFFFF, 0).astype(np.uint32) if have \
                        else np.zeros(m, np.uint32)
                    waves = {c: np.zeros((m, b.samples), np.uint16) for c in b.channels}
                    for i in np.nonzero(found)[0]:
                        ev = b.event(int(k[i]))
                        for c, w in zip(ev.channels, ev.waveforms):
                            if c in waves and len(w) == b.samples:
                                waves[c][i] = w
                        del ev
                    for c in b.channels:
                        data[f"{s}_ch{c}"] = waves[c]
                    del waves
                complete = count == len(boards)
                complete_total += int(complete.sum())
                data["n_boards"], data["complete"] = count, complete
                tree.extend(data)
                del data
                report(100.0 * z / max(1, n))
            settings = {"format": "v17webdaq-built", "run": run, "match": "time (offset and rate per board)",
                        "window_ns": window * rawdata.TIMESTAMP_NS, "reference": ref.name, "daq_version": __version__,
                        "created": time.strftime("%Y-%m-%d %H:%M:%S"), "triggers": n, "complete": complete_total,
                        "found": found_total, "ids_differ": ids_differ,
                        "boards": [{"name": b.name, "branch": safe(b.name), "files": [os.path.basename(p) for p in b.paths],
                                    "events": len(b), "found": found_total[b.name], "ids_differ": ids_differ[b.name],
                                    "offset_ns": maps[b.name].get("offset_ns"), "rate_ppm": maps[b.name].get("rate_ppm"),
                                    "start_shift": maps[b.name].get("start_shift"), "channels": b.channels,
                                    "samples": b.samples, "model": (b.header.get("board") or {}).get("model"),
                                    "sample_ns": (b.header.get("board") or {}).get("sample_ns"),
                                    "pre_trigger": (b.header.get("board") or {}).get("pre_trigger")} for b in boards]}
            out["settings"] = json.dumps(settings, indent=1)
    finally:
        for b in boards:
            b.close()
    return {"run": run, "reference": ref.name, "triggers": n, "complete": complete_total, "found": found_total,
            "ids_differ": ids_differ, "match": "time", "window_ns": window * rawdata.TIMESTAMP_NS,
            "boards": [b.name for b in boards],
            "offsets": {b.name: maps[b.name].get("offset_ns") for b in boards},
            "rates_ppm": {b.name: maps[b.name].get("rate_ppm") for b in boards}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m v17webdaq.core.eventbuild", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("raw")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--window", type=float, default=None, metavar="NS")
    args = ap.parse_args(argv)
    try:
        out = args.out or built_name(args.raw)
        s = build(args.raw, out, args.window, report=lambda p: print(f"processed {p:.1f} %", flush=True))
        import uproot
        with uproot.open(out) as r:
            entries = int(r["events"].num_entries)
    except NotMatchable as err:
        print(f"skipped: {err}", flush=True)
        return 3
    except (OSError, rawdata.RawFormatError, ValueError, KeyError) as err:
        print(f"ERROR: {err}", flush=True)
        return 2
    except Exception as err:
        print(f"ERROR: the building failed: {err!r}", flush=True)
        return 2
    differ = {k: v for k, v in s["ids_differ"].items() if v}
    offs = ", ".join(f"{k} {v / 1000:+.3f} µs, {s['rates_ppm'][k]:+.1f} ppm" for k, v in s["offsets"].items()
                     if k != s["reference"] and v is not None)
    print(f"built {os.path.basename(out)}: {s['triggers']} triggers of {s['reference']}, {s['complete']} on every board "
          f"within {s['window_ns']} ns (matched by time); found: " + ", ".join(f"{k} {v}" for k, v in s["found"].items())
          + (f"; against the reference: {offs}" if offs else "")
          + ("; event counters differ from the reference's in " + ", ".join(f"{k} {v}" for k, v in differ.items())
             if differ else ""), flush=True)
    print(f"check: {s['triggers']} triggers of {s['reference']}, {entries} entries", flush=True)
    return 0 if entries == s["triggers"] else 1


if __name__ == "__main__":
    sys.exit(main())

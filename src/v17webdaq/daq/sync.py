"""The sync check of a run: did every board record the same triggers? (WaveDump2 builds events across boards with
a "build matching window"; this is the same check, done while the data are taken.)

With one trigger for all boards (the master's trigger passed TRG-OUT -> TRG-IN, an external trigger, a logic unit)
every board counts the triggers it records, so the same trigger has the same event counter on every board. Each
board's time tag starts at its own start, so its offset from the first board is taken at the first event both
have; then, for every counter that every board has passed ("settled"):
    with the clock chain    the timestamps less that offset must agree within the window (a board further down
                            the trigger chain sees the trigger a fixed few ns later: the cables)
    with independent clocks the oscillators run some ppm apart, so the times since the event before are compared
                            instead, within the window plus 200 ppm of that time
It counts:
    built        every board has it, within the window
    out of sync  every board has it, but some time is farther off: the boards count differently (one lost a
                 trigger: its counters are shifted from there on), or the clocks are not one
    missing      per board: the counters the other boards have and this one does not
    late         per board: counters that came after they were counted missing (the board was far behind)
and, per board, its timestamps less the first board's for the same counter (mean, σ, lowest, highest).
The DAQ program hands over each block's event counters (made continuous over the 24-bit wrap) and timestamps.
"""

from __future__ import annotations

import numpy as np

TICK_NS = 8                 # one unit of the trigger time tag
LAG_IDS = 200_000           # a board this far behind the others: its missing triggers are counted anyway
DRIFT = 200e-6              # independent oscillators: at most this apart


class SyncCheck:
    def __init__(self, names: list[str], window_ns: float, same_clock: bool, skip: list[int] | None = None):
        self.names = list(names)
        self.window = max(1, int(round(window_ns / TICK_NS)))      # in ticks
        self.same_clock = same_clock
        n = len(self.names)
        self.skip = list(skip or [0] * n)       # events at the start of a board that no other board has (the start
        self.shift = list(self.skip)            # pulse the master recorded): left out, and its counters shifted down
        self.ids = [np.zeros(0, np.int64) for _ in range(n)]
        self.ts = [np.zeros(0, np.int64) for _ in range(n)]
        self.new: list[list] = [[] for _ in range(n)]
        self.last = [-1] * n
        self.settled = -1
        self.checked = self.built = self.out_of_sync = 0
        self.missing = [0] * n
        self.late = [0] * n
        self.offset: list = [None] * n          # board k's timestamp less the first board's at the first common counter
        self.prev: list = [None] * n            # (counter, timestamp) of the last common counter compared
        self.d_n = [0] * n
        self.d_sum = [0.0] * n
        self.d_sq = [0.0] * n
        self.d_min: list = [None] * n
        self.d_max: list = [None] * n
        self.first_bad: dict | None = None

    def add(self, k: int, ids: np.ndarray, ts: np.ndarray) -> None:
        if not len(ids):
            return
        if self.skip[k]:
            drop = min(self.skip[k], len(ids))
            self.skip[k] -= drop
            ids, ts = ids[drop:], ts[drop:]
            if not len(ids):
                return
        if self.shift[k]:
            ids = ids - self.shift[k]
        self.last[k] = max(self.last[k], int(ids[-1]))
        late = ids <= self.settled
        if late.any():
            n = int(late.sum())
            self.late[k] += n
            self.missing[k] = max(0, self.missing[k] - n)
            ids, ts = ids[~late], ts[~late]
            if not len(ids):
                return
        self.new[k].append((ids, ts))

    def process(self, final: bool = False) -> None:
        """Count the counters every board has passed (all of them when final: the run is over)."""
        for k in range(len(self.names)):
            if self.new[k]:
                self.ids[k] = np.concatenate([self.ids[k]] + [a for a, _ in self.new[k]])
                self.ts[k] = np.concatenate([self.ts[k]] + [b for _, b in self.new[k]])
                self.new[k] = []
        top = max(self.last)
        if top < 0:
            return
        upto = top if final else max(min(self.last), top - LAG_IDS)
        if upto <= self.settled:
            return
        parts = []
        for k in range(len(self.names)):
            cut = int(np.searchsorted(self.ids[k], upto, side="right"))
            parts.append((self.ids[k][:cut], self.ts[k][:cut]))
            self.ids[k], self.ts[k] = self.ids[k][cut:], self.ts[k][cut:]
        self.settled = upto
        union = np.unique(np.concatenate([p[0] for p in parts]))
        if not len(union):
            return
        self.checked += len(union)
        present = []
        for k, (ids, _) in enumerate(parts):
            have = np.isin(union, ids)
            self.missing[k] += int((~have).sum())
            present.append(have)
        common = union[np.logical_and.reduce(present)]
        if not len(common):
            return
        stamps = []
        for ids, ts in parts:
            stamps.append(ts[np.searchsorted(ids, common)])
        ok = np.ones(len(common), bool)
        for k in range(1, len(parts)):
            if self.offset[k] is None:
                self.offset[k] = int(stamps[k][0] - stamps[0][0])
            d = stamps[k] - stamps[0] - self.offset[k]
            if self.same_clock:
                ok &= np.abs(d) <= self.window
            else:
                # the time since the counter before, on this board and on the first
                prev_k = np.concatenate(([self.prev[k][1] if self.prev[k] else stamps[k][0]], stamps[k][:-1]))
                prev_0 = np.concatenate(([self.prev[0][1] if self.prev[0] else stamps[0][0]], stamps[0][:-1]))
                dt0 = stamps[0] - prev_0
                dtk = stamps[k] - prev_k
                ok &= np.abs(dtk - dt0) <= self.window + DRIFT * np.abs(dt0)
            dn = d.astype(float) * TICK_NS
            self.d_n[k] += len(dn)
            self.d_sum[k] += float(dn.sum())
            self.d_sq[k] += float((dn * dn).sum())
            lo, hi = float(dn.min()), float(dn.max())
            self.d_min[k] = lo if self.d_min[k] is None else min(self.d_min[k], lo)
            self.d_max[k] = hi if self.d_max[k] is None else max(self.d_max[k], hi)
        for k in range(len(parts)):
            self.prev[k] = (int(common[-1]), int(stamps[k][-1]))
        self.built += int(ok.sum())
        bad = int((~ok).sum())
        self.out_of_sync += bad
        if bad and self.first_bad is None:
            i = int(np.nonzero(~ok)[0][0])
            self.first_bad = {"trigger_id": int(common[i]) & 0xFFFFFF,
                              "timestamps": {n: int(s[i]) for n, s in zip(self.names, stamps)}}

    def view(self) -> dict:
        offsets = {}
        for k, name in enumerate(self.names[1:], start=1):
            n = self.d_n[k]
            if n:
                mean = self.d_sum[k] / n
                offsets[name] = {"n": n, "mean_ns": mean, "std_ns": max(0.0, self.d_sq[k] / n - mean * mean) ** 0.5,
                                 "min_ns": self.d_min[k], "max_ns": self.d_max[k],
                                 "zero_ns": (self.offset[k] or 0) * TICK_NS}
        return {"applies": True, "reference": self.names[0], "window_ns": self.window * TICK_NS, "checked": self.checked,
                "built": self.built, "out_of_sync": self.out_of_sync, "same_clock": self.same_clock,
                "missing": {n: m for n, m in zip(self.names, self.missing)}, "offsets": offsets,
                "late": {n: m for n, m in zip(self.names, self.late)}, "first_bad": self.first_bad}

    def summary(self) -> str:
        v = self.view()
        miss = ", ".join(f"{n} {m}" for n, m in v["missing"].items() if m) or "none"
        late = ", ".join(f"{n} {m}" for n, m in v["late"].items() if m)
        offs = ", ".join(f"{n} {o['mean_ns']:+.0f} ns ({o['min_ns']:+.0f}…{o['max_ns']:+.0f})" for n, o in v["offsets"].items())
        how = "timestamps" if self.same_clock else "times between triggers"
        return (f"sync check: {v['checked']} event counters, {v['built']} on every board within {v['window_ns']} ns "
                f"({how}), {v['out_of_sync']} out of sync; missing: {miss}"
                + (f"; late (not compared, the board was far behind): {late}" if late else "")
                + (f"; timestamps against {v['reference']} (less their offset at the first event): {offs}" if offs else ""))

"""The data of a CAEN 725 or 730 board running the waveform recording firmware, exactly as the board sends it
(CAEN_DGTZ_ReadData: block transfers of whole events), and the files V17webDAQ keeps it in.

The stream is a sequence of events made of 32-bit words (little-endian, as the bridge delivers them). Each event
(UM3148 rev. 8, Waveform Recording Event Structure; UM5118 rev. 4, 0x811C):
    word 0  1010 (bits 31-28) | event size in words, these 4 header words included (27-0)
    word 1  board ID (31-27, the GEO address) | board fail (26) | 0 (25-24) | PATTERN (23-8) | channel mask 7-0
    word 2  channel mask 15-8 (31-24; 16-channel boards) | event counter (23-0)
    word 3  trigger time tag (31-0) in 8 ns: a 31-bit counter (30-0) with its overflow flag (31); with the extended
            time tag (0x811C bits 22-21 = 10) the PATTERN field holds bits 47-32 and this word bits 31-0
    then, for every channel of the mask (lowest first), its samples, two per word: sample 2i in bits 13-0,
    sample 2i+1 in bits 29-16. Every channel of an event has the same number of samples.

A data file of V17webDAQ, NAME.raw:
    8 bytes   b"V17RAW01"
    4 bytes   the length L of the header (unsigned, little-endian), a multiple of 8
    4 bytes   zero
    L bytes   the header: JSON in UTF-8 (the board, its settings, the run), padded with spaces
    then the board's stream as it was read, block after block.
A file that was cut (a crash, a full disk) ends inside an event, or in zeros: readers stop at the last complete
event and call the file truncated.

    python -m v17webdaq.core.rawdata FILE.raw       what a file holds
"""

from __future__ import annotations

import json
import mmap
import os
import re
import struct
import sys
from array import array
from dataclasses import dataclass

import numpy as np

MAGIC = b"V17RAW01"
PREFIX = 16                     # magic, header length, zero
WORD = 4
HEADER_WORDS = 4
HEADER_BYTES = HEADER_WORDS * WORD
EVENT_MARK = 0xA
SAMPLE_MASK = 0x3FFF            # 14-bit samples
TIMESTAMP_NS = 8                # one unit of the trigger time tag
TTT_BITS = 31                   # without the extended time tag: a 31-bit counter (bit 31 is its overflow flag)
MAX_EVENT_WORDS = (1 << 28) - 1


class RawFormatError(ValueError):
    """Bytes that are not a stream of the waveform recording firmware, or a file that is not a V17webDAQ data file."""


# ---- one event ----
@dataclass
class Event:
    event_counter: int          # the board's trigger counter (24 bits)
    ttt: int                    # the trigger time tag word as the board sent it
    timestamp: int              # in 8 ns: the 48-bit extended time tag, or the 31-bit counter
    board_id: int
    board_fail: bool
    pattern: int                # the 16-bit PATTERN field (with the extended time tag: the timestamp's bits 47-32)
    ch_mask: int
    channels: list[int]         # the channels of the mask, lowest first
    waveforms: np.ndarray       # uint16, shape (len(channels), samples)
    size: int = 0               # bytes

    @property
    def trigger_id(self) -> int:
        """The event counter (the name the views use for every board family)."""
        return self.event_counter

    @property
    def samples(self) -> int:
        return int(self.waveforms.shape[1]) if self.waveforms.ndim == 2 else 0

    def waveform(self, channel: int) -> np.ndarray | None:
        try:
            return self.waveforms[self.channels.index(channel)]
        except ValueError:
            return None


def mask_channels(mask: int) -> list[int]:
    return [c for c in range(16) if mask >> c & 1]


def channels_mask(channels) -> int:
    out = 0
    for c in channels:
        if not 0 <= int(c) < 16:
            raise ValueError(f"channel {c} is not 0-15")
        out |= 1 << int(c)
    return out


def event_mask(w1: int, w2: int) -> int:
    return (w1 & 0xFF) | (((w2 >> 24) & 0xFF) << 8)


def event_time(w1: int, w3: int, ettt: bool) -> int:
    return (((w1 >> 8) & 0xFFFF) << 32) | w3 if ettt else w3 & 0x7FFFFFFF


def _popcount(x: int) -> int:
    return bin(x).count("1")


def decode_event(buf, offset: int = 0, ettt: bool = False) -> Event:
    """The event that starts at offset. ettt: the run used the 48-bit extended time tag (the file's header says)."""
    if len(buf) - offset < HEADER_BYTES:
        raise RawFormatError("an event shorter than its header")
    w0, w1, w2, w3 = struct.unpack_from("<IIII", buf, offset)
    if w0 >> 28 != EVENT_MARK:
        raise RawFormatError(f"0x{w0:08X} is not the first word of an event")
    n_words = w0 & 0x0FFFFFFF
    size = n_words * WORD
    if n_words < HEADER_WORDS or len(buf) - offset < size:
        raise RawFormatError(f"the event of {n_words} words does not fit")
    mask = event_mask(w1, w2)
    channels = mask_channels(mask)
    data_words = n_words - HEADER_WORDS
    if channels and data_words % len(channels):
        raise RawFormatError(f"{data_words} sample words do not divide among {len(channels)} channels")
    if channels:
        s = np.frombuffer(buf, dtype="<u2", count=2 * data_words, offset=offset + HEADER_BYTES)
        waves = (s.reshape(len(channels), -1) & SAMPLE_MASK).astype(np.uint16)
    else:
        waves = np.zeros((0, 0), dtype=np.uint16)
    return Event(event_counter=w2 & 0xFFFFFF, ttt=w3, timestamp=event_time(w1, w3, ettt), board_id=w1 >> 27,
                 board_fail=bool(w1 >> 26 & 1), pattern=(w1 >> 8) & 0xFFFF, ch_mask=mask, channels=channels,
                 waveforms=waves, size=size)


@dataclass
class Scan:
    """What scan() found in a part of a stream."""
    events: int = 0             # complete events
    end: int = 0                # where the last complete event ends
    last: int | None = None     # offset of the newest event
    first: int | None = None


def scan(buf, start: int = 0, end: int | None = None, offsets: list | None = None) -> Scan:
    """Walk the event headers from start: count the events, up to the end of the last complete one. A word that
    cannot start an event raises RawFormatError (never struct.error). offsets: a list that gets every event's offset."""
    end = len(buf) if end is None else end
    out, o = Scan(end=start), start
    while end - o >= HEADER_BYTES:
        (w0,) = struct.unpack_from("<I", buf, o)
        if w0 >> 28 != EVENT_MARK:
            raise RawFormatError(f"0x{w0:08X} at byte {o} does not start an event: the stream is broken")
        n_words = w0 & 0x0FFFFFFF
        if n_words < HEADER_WORDS:
            raise RawFormatError(f"an event of {n_words} words at byte {o}: the stream is broken")
        size = n_words * WORD
        if o + size > end:
            break
        out.events += 1
        out.last = o
        if out.first is None:
            out.first = o
        if offsets is not None:
            offsets.append(o)
        o += size
        out.end = o
    return out


# ---- making events (the simulator, the tests) ----
def encode_event(event_counter: int, timestamp: int, channels, waveforms: np.ndarray, board_id: int = 0,
                 board_fail: bool = False, pattern: int = 0, ettt: bool = False) -> bytes:
    """One event; waveforms is uint16 with shape (len(channels), samples), the samples of a channel an even number.
    ettt: the 48-bit timestamp in PATTERN and the time tag word; else its lowest 31 bits, with the overflow flag
    set once it has passed 2**31."""
    channels = sorted(int(c) for c in channels)
    waves = np.asarray(waveforms, dtype=np.uint16)
    if waves.ndim != 2 or waves.shape[0] != len(channels):
        raise ValueError("waveforms must have one row per channel")
    if waves.shape[1] % 2:
        raise ValueError("the samples of a channel must be an even number")
    mask = channels_mask(channels)
    n_words = HEADER_WORDS + waves.size // 2
    if ettt:
        pattern, ttt = (timestamp >> 32) & 0xFFFF, timestamp & 0xFFFFFFFF
    else:
        ttt = (timestamp & 0x7FFFFFFF) | ((timestamp >> 31 > 0) << 31)
    w0 = (EVENT_MARK << 28) | n_words
    w1 = ((board_id & 0x1F) << 27) | (int(board_fail) << 26) | ((pattern & 0xFFFF) << 8) | (mask & 0xFF)
    w2 = (((mask >> 8) & 0xFF) << 24) | (event_counter & 0xFFFFFF)
    return struct.pack("<IIII", w0, w1, w2, ttt) + (waves & SAMPLE_MASK).astype("<u2").tobytes()


# ---- live sets ----
def pack_set(info: dict, events: list[bytes]) -> bytes:
    """The DAQ's live/combined.set: one event of every board, from the same moment. 4 bytes (little-endian) the
    length of a JSON header ({"boards": [{"name", "size", ...}], "ettt": ...}), the header, then the events in the
    order of the boards, each as the board sent it."""
    blob = json.dumps(info).encode()
    return struct.pack("<I", len(blob)) + blob + b"".join(bytes(e) for e in events)


def unpack_set(data: bytes) -> tuple[dict, dict]:
    """(header, {board name: Event}) of a live/combined.set."""
    if len(data) < 4:
        raise RawFormatError("a set file shorter than its header")
    (n,) = struct.unpack_from("<I", data, 0)
    try:
        info = json.loads(bytes(data[4:4 + n]).decode())
    except ValueError as err:
        raise RawFormatError(f"the header of a set file: {err}") from None
    events, o = {}, 4 + n
    ettt = bool(info.get("ettt"))
    for b in info.get("boards", []):
        size = int(b["size"])
        events[b["name"]] = decode_event(data[o:o + size], 0, bool(b.get("ettt", ettt)))     # each board's own layout
        o += size
    return info, events


# ---- files ----
def file_prefix(header: dict) -> bytes:
    text = json.dumps(header, indent=1, sort_keys=False).encode("utf-8")
    text += b" " * (-len(text) % 8)
    return MAGIC + struct.pack("<II", len(text), 0) + text


def read_header(path: str) -> tuple[dict, int]:
    """(the header of a data file, where its data begin)."""
    with open(path, "rb") as f:
        head = f.read(PREFIX)
        if len(head) < PREFIX or head[:8] != MAGIC:
            raise RawFormatError(f"{os.path.basename(path)} is not a V17webDAQ data file")
        (n, _) = struct.unpack("<II", head[8:16])
        text = f.read(n)
    if len(text) < n:
        raise RawFormatError(f"{os.path.basename(path)}: the header is cut")
    try:
        header = json.loads(text.decode("utf-8"))
    except ValueError as err:
        raise RawFormatError(f"{os.path.basename(path)}: the header is not JSON ({err})") from None
    if not isinstance(header, dict):
        raise RawFormatError(f"{os.path.basename(path)}: the header is not a JSON object")
    return header, PREFIX + n


NAME_PART_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def name_part(value) -> str:
    """value when it can be part of a file name (a run's or a board's name taken from a header), else "": letters,
    digits and _ . - only, so a header naming its run "../x" cannot lead a file name out of the run's folder."""
    return value if isinstance(value, str) and NAME_PART_RE.fullmatch(value) else ""


def unwrap_ttt(ttt: np.ndarray) -> np.ndarray:
    """The 31-bit time tags of events in order, made continuous (int64): every decrease is a wrap of 2**31 x 8 ns
    = 17.2 s (a run with longer gaps between its events loses the wraps in between: the extended time tag has none)."""
    t = (ttt.astype(np.int64) & 0x7FFFFFFF)
    if len(t) < 2:
        return t
    wraps = np.concatenate(([0], np.cumsum(np.diff(t) < 0)))
    return t + (wraps.astype(np.int64) << TTT_BITS)


def unwrap_counter(ids: np.ndarray, start_wraps: int = 0, prev: int | None = None) -> tuple[np.ndarray, int]:
    """24-bit event counters made continuous; (the counters, the wraps so far)."""
    raw = ids.astype(np.int64)
    if not len(raw):
        return raw, start_wraps
    p = raw[0] if prev is None else prev
    wraps = np.cumsum(np.diff(np.concatenate(([p], raw))) < -(1 << 23)) + start_wraps
    return raw + (wraps.astype(np.int64) << 24), int(wraps[-1])


class RawWriter:
    """Writes one board's stream into NAME.raw, starting a new file (NAME_001.raw, ...) at the next block when a
    file has max_bytes. on_file(path) is called for every file it opens."""

    def __init__(self, base: str, header: dict, max_bytes: int = 2 << 30, on_file=None):
        self.base, self.header, self.max_bytes = base, header, max_bytes
        self.on_file = on_file
        self.files: list[str] = []
        self.f = None
        self.size = 0
        self.total = 0
        self.closed = False

    def _open(self) -> None:
        k = len(self.files)
        path = f"{self.base}.raw" if k == 0 else f"{self.base}_{k:03d}.raw"
        if os.path.exists(path):
            raise FileExistsError(f"{path} exists already; data are never written over")
        header = dict(self.header, file_index=k)
        self.f = open(path, "xb", buffering=8 << 20)
        self.f.write(file_prefix(header))
        self.size = 0
        self.files.append(path)
        if self.on_file:
            self.on_file(path)

    def write(self, data) -> None:
        if self.closed:
            raise ValueError(f"{os.path.basename(self.base)}: the data file is closed; nothing more is written")
        if self.f is None or (self.size and self.size + len(data) > self.max_bytes):
            self._close_file()
            self._open()
        self.f.write(data)
        self.size += len(data)
        self.total += len(data)

    def flush(self) -> None:
        if self.f is not None:
            self.f.flush()

    def _close_file(self) -> None:
        f, self.f = self.f, None
        if f is not None:
            f.close()

    def close(self) -> None:
        self.closed = True
        self._close_file()


class RawFile:
    """A data file for reading: its header, and its events by number (index() walks the file once and keeps the
    header words of every event). The file is mapped, not read: a large file costs no memory."""

    def __init__(self, path: str):
        self.path = path
        self.header, self.data_start = read_header(path)
        self.ettt = bool(self.header.get("extended_ttt"))
        with open(path, "rb") as f:
            self.size = os.fstat(f.fileno()).st_size
            self._mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) if self.size > self.data_start else None
        self.data_size = self.size - self.data_start
        self.offsets: np.ndarray | None = None
        self._words: tuple | None = None
        self.complete_end = 0
        self.truncated = False

    @property
    def buf(self):
        if self._mm is None:
            return b""
        return memoryview(self._mm)[self.data_start:]

    def index(self) -> np.ndarray:
        if self.offsets is not None:
            return self.offsets
        buf = self.buf
        offs, w1s, w2s, w3s, sizes = array("q"), array("L"), array("L"), array("L"), array("L")
        o, end = 0, len(buf)
        unpack = struct.unpack_from
        while end - o >= HEADER_BYTES:
            w0, w1, w2, w3 = unpack("<IIII", buf, o)
            if w0 == 0:
                # a zero-filled tail (a file cut by a crash or a full disk, longer than the data that reached it)
                break
            if w0 >> 28 != EVENT_MARK:
                raise RawFormatError(f"{os.path.basename(self.path)}: 0x{w0:08X} at byte {self.data_start + o} does "
                                     "not start an event: the file is broken there")
            n_words = w0 & 0x0FFFFFFF
            if n_words < HEADER_WORDS:
                raise RawFormatError(f"{os.path.basename(self.path)}: an event of {n_words} words")
            size = n_words * WORD
            if o + size > end:                  # cut inside an event
                break
            offs.append(o)
            w1s.append(w1)
            w2s.append(w2)
            w3s.append(w3)
            sizes.append(n_words)
            o += size
        del buf
        self.complete_end = o
        self.truncated = o != self.data_size
        self.offsets = np.array(offs, dtype=np.int64)
        self._words = tuple(np.array(a, dtype=np.uint32) for a in (w1s, w2s, w3s, sizes))
        return self.offsets

    def __len__(self) -> int:
        return len(self.index())

    def event(self, k: int) -> Event:
        offs = self.index()
        if not 0 <= k < len(offs):
            raise IndexError(f"event {k} of {len(offs)}")
        ev = decode_event(self.buf, int(offs[k]), self.ettt)
        if not self.ettt:                       # the continuous time of the whole file
            ev.timestamp = int(self.headers()["timestamp"][k])
        return ev

    def headers(self) -> dict[str, np.ndarray]:
        """event_counter (= trigger_id), ttt, timestamp (8 ns; continuous), board_id, board_fail, pattern, ch_mask and
        n_words of every event, as arrays."""
        self.index()
        if getattr(self, "_headers", None) is not None:
            return self._headers
        w1, w2, w3, nw = self._words
        u = np.uint32
        mask = ((w1 & u(0xFF)) | (((w2 >> u(24)) & u(0xFF)) << u(8))).astype(np.uint16)
        if self.ettt:
            ts = (((w1.astype(np.uint64) >> np.uint64(8)) & np.uint64(0xFFFF)) << np.uint64(32)) | w3.astype(np.uint64)
        else:
            ts = unwrap_ttt(w3).astype(np.uint64)
        counter = (w2 & u(0xFFFFFF)).astype(np.uint32)
        self._headers = {"event_counter": counter, "trigger_id": counter, "ttt": w3.copy(), "timestamp": ts,
                         "board_id": (w1 >> u(27)).astype(np.uint8), "board_fail": ((w1 >> u(26)) & u(1)).astype(bool),
                         "pattern": ((w1 >> u(8)) & u(0xFFFF)).astype(np.uint16), "ch_mask": mask,
                         "n_words": nw.copy()}
        return self._headers

    def batches(self, max_bytes: int = 64 << 20):
        """The events in runs of the same size and channel mask, at most max_bytes each: yields (first event number,
        the header arrays of these events, channels, waveforms uint16 (n, channels, samples))."""
        offs = self.index()
        if not len(offs):
            return
        hdr = self.headers()
        n_words, masks = hdr["n_words"], hdr["ch_mask"]
        change = np.flatnonzero((np.diff(n_words.astype(np.int64)) != 0) | (np.diff(masks.astype(np.int64)) != 0)) + 1
        starts = np.concatenate([[0], change, [len(offs)]]).astype(np.int64)
        for a, b in zip(starts[:-1], starts[1:]):
            nw = int(n_words[a])
            size = nw * WORD
            channels = mask_channels(int(masks[a]))
            n_ch = len(channels)
            per = max(1, max_bytes // size)
            for k0 in range(int(a), int(b), per):
                k1 = min(int(b), k0 + per)
                part = offs[k0:k1]
                n = k1 - k0
                body_bytes = size - HEADER_BYTES
                if n == 1 or np.all(np.diff(part) == size):      # back to back: one slice of the file
                    first = self.data_start + int(part[0])
                    block = np.frombuffer(self._mm, dtype=np.uint8, count=n * size, offset=first).reshape(n, size)
                    body = np.ascontiguousarray(block[:, HEADER_BYTES:])
                    del block
                else:
                    body = np.empty((n, body_bytes), dtype=np.uint8)
                    for i, o in enumerate(part):
                        first = self.data_start + int(o) + HEADER_BYTES
                        body[i] = np.frombuffer(self._mm, dtype=np.uint8, count=body_bytes, offset=first)
                if n_ch:
                    waves = (body.view("<u2").reshape(n, n_ch, -1) & SAMPLE_MASK).astype(np.uint16)
                else:
                    waves = np.zeros((n, 0, 0), dtype=np.uint16)
                del body
                yield k0, {k: v[k0:k1] for k, v in hdr.items()}, channels, waves

    def close(self) -> None:
        mm, self._mm = self._mm, None
        if mm is not None:
            try:
                mm.close()
            except BufferError:         # an array still looks into it: it closes when that one is gone
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def describe(path: str) -> dict:
    """What a data file holds (for the command line and the tests)."""
    with RawFile(path) as f:
        offs = f.index()
        out = {"path": path, "board": f.header.get("board", {}), "events": int(len(offs)),
               "data_bytes": f.data_size, "truncated": f.truncated, "extended_ttt": f.ettt}
        if len(offs):
            first, last = f.event(0), f.event(len(offs) - 1)
            out.update(channels=first.channels, samples=first.samples, first_counter=first.event_counter,
                       last_counter=last.event_counter, first_timestamp=first.timestamp, last_timestamp=last.timestamp,
                       seconds=(last.timestamp - first.timestamp) * TIMESTAMP_NS * 1e-9)
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(__doc__)
        return 2
    code = 0
    for path in args:
        try:
            print(json.dumps(describe(path), indent=1, default=str))
        except (OSError, RawFormatError) as err:
            print(f"{path}: {err}", file=sys.stderr)
            code = 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())

"""The DAQ program of V17webDAQ.

    python -m v17webdaq.daq run RUN_FOLDER [--simulate "OPTIONS"] [--lib FOLDER]
        one run of the boards of RUN_FOLDER/config.json (see engine.py); the web server starts it
    python -m v17webdaq.daq check CONFIG.json [--simulate "OPTIONS"] [--lib FOLDER] [--registers FOLDER] [--board NAME]...
        open each board of a configuration (or the ones named) and print one JSON line per board with what it says
        it is (model, serial, firmware, channels, clock source, PLL, ADC temperatures, failures); with --registers
        also save its registers (the Boards tool) as FOLDER/NAME.json. The Check boards button of the page uses it
    python -m v17webdaq.daq apply CONFIG.json [--simulate "OPTIONS"] [--lib FOLDER] [--board NAME]...
        send the configuration to its boards now (Send to boards), as WaveDump does at its start: every board switched
        on is reset and programmed, its ADCs calibrated (the clock chain synced first), BASELINE_LEVEL's baselines
        found and its thresholds set; no data are taken. One JSON line per board
    python -m v17webdaq.daq reg CONFIG.json --board NAME (--read ADDR | --write ADDR VALUE | --cmd COMMAND)
        read or write one register of one board, or send it a command (SendSWtrigger, Calibrate, ClockSync, ClearData,
        Reset): the Boards tool's manual controller (not during a run)

The real boards need libCAENDigitizer.so (with CAENComm and CAENVMELib), found through LD_LIBRARY_PATH, the system's
folders or --lib.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time


def _crate(args, cfg, boards):
    if args.simulate is None:
        return None
    from v17webdaq.daq.sim import Crate, layout_of
    return Crate(args.simulate, boards, layout_of(cfg))


def check(args) -> int:
    from v17webdaq.core import config as C
    from v17webdaq.daq.boards import (CHANNEL_REGISTERS, REGISTERS, BoardError, acq_status, housekeeping, open_board,
                                      pll_problem, wait_pll)
    try:
        cfg, _ = C.load_config(args.config)
    except (OSError, C.ConfigError) as err:
        print(json.dumps({"error": str(err)}), flush=True)
        return 1
    boards = [b for b in cfg.boards if not args.board or b.name in args.board]
    try:
        crate = _crate(args, cfg, cfg.boards)
    except ValueError as err:
        print(json.dumps({"error": f"simulator: {err}"}), flush=True)
        return 1
    code = 0
    chain = [x.name for _, x in cfg.active()] if cfg.run.clock == "chain" and len(cfg.active()) > 1 else []
    for b in boards:
        t0 = time.monotonic()
        out = {"name": b.name, "uri": C.address_text(b), "address": C.address_text(b), "ok": False, "time": time.time()}
        board = None
        try:
            board = open_board(b, crate, args.lib)
            facts = board.identify()
            out["facts"] = facts
            chans = list(range(int(facts.get("channels") or len(b.channels))))
            out["monitors"] = housekeeping(board, chans, {})
            out["ok"] = True
            problems = []
            if facts.get("firmware") == "DPP":
                problems.append("it runs a DPP firmware: V17webDAQ (as WaveDump) needs the waveform recording firmware")
            if facts.get("pll_ok") is False:        # a latched unlock may be over: wait as a run does (wait_pll)
                locked, values = wait_pll(board, cfg.run.pll_timeout_s)
                if locked:
                    facts.update(acq_status(values[-1]), acq_status=values[-1])
                else:
                    k = chain.index(b.name) if b.name in chain else -1
                    problems.append(pll_problem(values, cfg.run.pll_timeout_s, chain[k - 1] if k > 0 else "", k == 0))
            if problems:
                out["warnings"] = problems
            if args.registers:
                regs = []
                for addr, name in REGISTERS:
                    try:
                        regs.append([addr, name, board.read_register(addr)])
                    except BoardError as err:
                        regs.append([addr, name, None, str(err)])
                for c in chans:
                    for addr, name in CHANNEL_REGISTERS:
                        a = addr + 0x100 * c
                        try:
                            regs.append([a, f"{name} (ch{c})", board.read_register(a)])
                        except BoardError as err:
                            regs.append([a, f"{name} (ch{c})", None, str(err)])
                path = os.path.join(args.registers, f"{b.name}.json")
                try:
                    os.makedirs(args.registers, exist_ok=True)
                    with open(f"{path}.part", "w", encoding="utf-8") as f:
                        json.dump({"name": b.name, "time": time.time(), "facts": facts, "registers": regs}, f)
                    os.replace(f"{path}.part", path)
                    out["tree"] = path
                except OSError as err:
                    out.setdefault("warnings", []).append(f"cannot save its registers in {args.registers}: {err}")
        except BoardError as err:
            out["error"] = str(err)
            code = 1
        finally:
            if board is not None:
                board.close()
        out["seconds"] = round(time.monotonic() - t0, 3)
        print(json.dumps(out), flush=True)
    return code


def apply(args) -> int:
    """Send the configuration to its boards, as at the start of a run but without data: connect, configure and
    prepare every board switched on (the rules of a run). One JSON line per board: ok, sent (calls made), warnings,
    error, record_length, post_trigger, baselines, dc_offsets, thresholds."""
    from v17webdaq.core import config as C
    from v17webdaq.daq.engine import Run
    log = io.StringIO()
    try:
        run = Run(None, args.simulate, args.lib, config_path=args.config, out=log)
    except (OSError, C.ConfigError, ValueError) as err:
        print(json.dumps({"error": str(err)}), flush=True)
        return 1
    if args.board:
        missing = [n for n in args.board if n not in [b.name for b in run.boards]]
        if missing:
            print(json.dumps({"error": f"no board {', '.join(missing)} switched on in the configuration"}), flush=True)
            return 1
    ok = False
    try:
        ok = not run.config_errors() and run.connect() and run.configure() and run.prepare(files=False)
    except Exception as err:            # anything unexpected: still every board's line and the boards closed
        run.log(f"internal error: {err!r}", "error")
    finally:
        for br in run.boards:
            if br.board is not None:
                try:
                    br.board.close()
                except Exception:
                    pass
    text = log.getvalue()
    code = 0 if ok else 1
    for br in run.boards:
        if args.board and br.name not in args.board:
            continue
        mine = [ln.split(": ", 1)[-1] for ln in text.splitlines() if f" WARNING: {br.name}: " in ln]
        out = {"name": br.name, "uri": br.address, "ok": br.state == "configured" and not br.error,
               "sent": len(br.applied), "warnings": mine, "time": time.time(), "record_length": br.record_length,
               "post_trigger": br.post_trigger, "baselines": {str(c): v for c, v in br.baselines.items()},
               "dc_offsets": {str(c): v for c, v in br.dacs.items()},
               "thresholds": {str(c): v for c, v in br.thresholds.items()}}
        if br.error:
            out["error"] = br.error
        elif not out["ok"]:
            out["error"] = next((e for e in run.errors), "not reached: a board before it failed")
            code = 1
        print(json.dumps(out), flush=True)
    if run.errors and not any(br.error for br in run.boards):
        print(json.dumps({"error": run.errors[0]}), flush=True)
    return code


def reg(args) -> int:
    """Read or write one register of one board, or send it a command: one JSON line {ok, value | error}."""
    from v17webdaq.core import config as C
    from v17webdaq.daq.boards import COMMANDS, BoardError, open_board
    try:
        cfg, _ = C.load_config(args.config)
    except (OSError, C.ConfigError) as err:
        print(json.dumps({"ok": False, "error": str(err)}), flush=True)
        return 1
    b = cfg.board(args.board)
    if b is None:
        print(json.dumps({"ok": False, "error": f"no board {args.board} in the configuration"}), flush=True)
        return 1
    try:
        crate = _crate(args, cfg, [b])
    except ValueError as err:
        print(json.dumps({"board": b.name, "ok": False, "error": f"simulator: {err}"}), flush=True)
        return 1
    out, board = {"board": b.name, "ok": False}, None
    try:
        board = open_board(b, crate, args.lib)
        if args.read:
            addr = int(args.read, 16)
            if not 0 <= addr <= 0xFFFF or addr % 4:     # past 16 bits is past the board (the next one's on the bus)
                raise BoardError("an address of 16 bits (a multiple of 4), in hex")
            out.update(address=addr, value=board.read_register(addr))
        elif args.write:
            addr, value = int(args.write[0], 16), int(args.write[1], 16)
            if not 0 <= addr <= 0xFFFF or addr % 4 or not 0 <= value <= 0xFFFFFFFF:
                raise BoardError("an address of 16 bits (a multiple of 4) and a value of 32 bits, in hex")
            board.write_register(addr, value)
            out.update(address=addr, value=board.read_register(addr))
        else:
            if args.cmd not in COMMANDS:
                raise BoardError(f"{args.cmd}: the commands are {', '.join(COMMANDS)}")
            if args.cmd == "ClockSync":
                board.write_register(C.REG_CLOCK_SYNC, 1)
            elif args.cmd == "Calibrate":
                board.calibrate()
            else:
                board.call(args.cmd)
            out.update(command=args.cmd)
        out["ok"] = True
    except (BoardError, ValueError) as err:
        out["error"] = str(err)
    finally:
        if board is not None:
            board.close()
    print(json.dumps(out), flush=True)
    return 0 if out["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m v17webdaq.daq", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="one run")
    r.add_argument("run_dir")
    c = sub.add_parser("check", help="what each board of a configuration says it is")
    c.add_argument("config")
    c.add_argument("--registers", default=None, metavar="FOLDER", help="save each board's registers here")
    c.add_argument("--board", action="append", default=[], help="only this board (by name); may repeat")
    a = sub.add_parser("apply", help="send the configuration to its boards now, without taking data")
    a.add_argument("config")
    a.add_argument("--board", action="append", default=[],
                   help="the line of only this board (by name); may repeat. Every board switched on is still sent the "
                        "configuration")
    p = sub.add_parser("reg", help="read or write one register of a board, or send it a command")
    p.add_argument("config")
    p.add_argument("--board", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--read", metavar="ADDR")
    g.add_argument("--write", nargs=2, metavar=("ADDR", "VALUE"))
    g.add_argument("--cmd", metavar="COMMAND")
    for x in (r, c, a, p):
        x.add_argument("--simulate", default=None, metavar="OPTIONS", help="simulated boards (no hardware)")
        x.add_argument("--lib", default="", metavar="FOLDER", help="the folder of libCAENDigitizer.so")
    args = ap.parse_args(argv)
    if args.command == "run":
        from v17webdaq.daq.engine import Run
        try:
            run = Run(args.run_dir, args.simulate, args.lib)
        except (OSError, ValueError, KeyError) as err:
            print(f"ERROR: cannot read the run's configuration: {err}", flush=True)
            return 1
        return run.main()
    if args.command == "reg":
        return reg(args)
    if args.command == "apply":
        return apply(args)
    return check(args)


if __name__ == "__main__":
    sys.exit(main())

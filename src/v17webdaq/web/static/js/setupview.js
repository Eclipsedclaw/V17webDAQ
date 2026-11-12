// The Setup panel of the Run page: the boards and how they are cabled, drawn from the configuration (what each
// board gets, core/config.py) with the live state over it. The cables of a V17xx crate: the clock chain
// (CLK-OUT -> CLK-IN), the trigger chain (TRG-OUT -> TRG-IN from board to board), the run signal chain of the
// sin_chain start (TRG-OUT programmed as RUN -> S-IN of the next board), one gate into every S-IN (sin_fanout), a
// pulser into the first TRG-IN or through a fan-out into every TRG-IN (setup external), and every TRG-OUT into a
// logic unit whose OR comes back into every TRG-IN (setup logic_or). Per board: what it triggers on, what its
// TRG-OUT sends, how it starts (and its run delay), and live its state, events, rate, temperature, failure flags
// and its timestamps against the first board (the sync check).
import { T, t } from "./i18n.js";
import { clear, fmtInt, fmtNum, h, setText } from "./ui.js";

const NS = "http://www.w3.org/2000/svg";
const W = 480, BOX_H = 106, GAP = 70, LEFT = 34, RIGHT = 14;
const ROLE = { master: T("master"), middle: T("chain"), last: T("end of chain"), single: T("on its own") };
const START = { command: T("the DAQ's start command"), trigger: T("its first TRG-IN pulse"), sin: T("S-IN going high") };

function s(tag, attrs = {}, ...children) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) el.setAttribute(k, String(v));
  for (const c of children.flat()) if (c !== null && c !== undefined) el.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}

function fit(text, px) {                       // shorten a text to about px pixels of 12 px type
  const most = Math.max(4, Math.floor(px / 6.4));
  return text.length > most ? `${text.slice(0, most - 1)}…` : text;
}

// a sample rate in MS/s with the decimals its size needs: 500, 250, 62.5
function fmtMsps(v) {
  return v.toLocaleString("en-US", { maximumFractionDigits: v >= 100 ? 0 : v >= 10 ? 2 : 3 });
}

// what board k triggers on and what its TRG-OUT sends, from its trigger settings (WaveDump's words)
function triggerText(b, trig, k, c) {
  const on = [], out = [];
  const ext = trig.external || "DISABLED", sw = trig.software || "ACQUISITION_ONLY";
  const modes = (trig.channels || []).filter((m, i) => b.channels[i] && b.channels[i].enabled);
  const own = modes.filter((m) => m === "ACQUISITION_ONLY" || m === "ACQUISITION_AND_TRGOUT").length;
  if (ext !== "DISABLED") on.push(t("TRG-IN"));
  if (own) on.push(t("{n} of its channels", { n: fmtInt(own) }));
  const software = (c.software_targets || []).includes(k) || (c.force_targets || []).includes(k);
  if (software) on.push(t("software"));
  if (ext === "ACQUISITION_AND_TRGOUT") out.push(t("TRG-IN"));
  if (software && sw === "ACQUISITION_AND_TRGOUT") out.push(t("software"));
  if (modes.some((m) => m === "ACQUISITION_AND_TRGOUT" || m === "TRGOUT_ONLY")) out.push(t("its channels"));
  return { on: on.length ? on.join(" + ") : t("nothing"), out };
}

export function setupView(app) {
  const el = h("div.setup-view");
  const note = h("div.hint");
  const host = h("div.setup-svg");
  const foot = h("div.small.setup-foot");
  el.append(note, host, foot);

  function render() {
    const c = app.state.config, cfg = c.config;
    const boards = cfg.boards.map((b, i) => ({ b, info: c.boards[i] || {} })).filter((x) => x.b.enabled);
    const plans = new Map((c.plans || []).map((p) => [p.name, p]));
    const run = app.state.run, shown = run && (run.active ? run : run.last);
    const live = new Map(((shown && shown.boards) || []).map((b) => [b.name, b]));
    const match = shown && shown.matching;
    const n = boards.length, setup = cfg.trigger.setup, start = cfg.run.start;
    const clockChain = cfg.run.clock === "chain" && n > 1;
    const trgChain = !!c.chained_trigger;
    const sinChain = start === "sin_chain" && n > 1;
    const fanout = setup === "external" && cfg.trigger.external_cabling === "fanout";
    setText(note, run && run.active ? t("From the configuration being edited, with the live state of the run going (its boards by name).")
                                    : t("From the configuration being edited, with the state of the last run (its boards by name)."));
    const extTop = setup === "external" && n ? 54 : 0;
    const orBottom = setup === "logic_or" && n ? 66 : 0;
    const height = extTop + n * BOX_H + Math.max(0, n - 1) * GAP + orBottom + 30;
    const svg = s("svg", { viewBox: `0 0 ${W} ${height}`, width: "100%", role: "img", "aria-label": t("The boards and their cables") },
      s("defs", {},
        ...["clk", "trg", "sin"].map((k) => s("marker", { id: `sv-arrow-${k}`, viewBox: "0 0 10 10", refX: "9", refY: "5", markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse" },
          s("path", { d: "M0,0 L10,5 L0,10 z", class: `sv-head-${k}` })))));
    const boxX = LEFT, boxW = W - LEFT - RIGHT, xr = boxX + boxW;
    const y0 = (k) => extTop + k * (BOX_H + GAP);
    // the pulser of setup external: into the first TRG-IN (chain), or through a fan-out into every TRG-IN
    if (setup === "external" && n) {
      const label = fanout ? t("pulser → fan-out → every TRG-IN") : t("pulser / external trigger → TRG-IN");
      svg.append(s("rect", { x: xr - 210, y: 6, width: 200, height: 26, rx: 6, class: "sv-ext" }),
                 s("text", { x: xr - 110, y: 23, "text-anchor": "middle", class: "sv-t" }, label));
      if (fanout) {
        const last = y0(n - 1) + BOX_H / 2;
        svg.append(s("line", { x1: xr - 10, y1: 19, x2: W - 3, y2: 19, class: "sv-trg" }),
                   s("line", { x1: W - 3, y1: 19, x2: W - 3, y2: last, class: "sv-trg" }));
        boards.forEach((_, k) => svg.append(s("line", { x1: W - 3, y1: y0(k) + BOX_H / 2, x2: xr + 1, y2: y0(k) + BOX_H / 2, class: "sv-trg", "marker-end": "url(#sv-arrow-trg)" })));
      } else {
        svg.append(s("line", { x1: xr - 40, y1: 32, x2: xr - 40, y2: extTop - 2, class: "sv-trg", "marker-end": "url(#sv-arrow-trg)" }));
      }
    }
    // sin_fanout: one gate into every S-IN (the run is the gate)
    if (start === "sin_fanout" && n) {
      const top = y0(0) + BOX_H / 2, bottom = y0(n - 1) + BOX_H / 2;
      svg.append(s("line", { x1: 14, y1: top, x2: 14, y2: bottom, class: "sv-sin" }),
                 s("text", { x: 10, y: (top + bottom) / 2, transform: `rotate(-90 10 ${(top + bottom) / 2})`, "text-anchor": "middle", class: "sv-t sv-small" }, t("gate → every S-IN: the run")));
      boards.forEach((_, k) => svg.append(s("line", { x1: 14, y1: y0(k) + BOX_H / 2, x2: boxX - 1, y2: y0(k) + BOX_H / 2, class: "sv-sin", "marker-end": "url(#sv-arrow-sin)" })));
    }
    boards.forEach(({ b, info }, k) => {
      const y = y0(k), p = plans.get(b.name) || {}, trig = p.trigger || {}, L = live.get(b.name);
      const role = p.role || "single", master = role === "master";
      const ns = info.sample_ns || 0, win = info.window_ns || 0, pre = info.pre_ns || 0;
      const g = s("g", {});
      g.append(s("rect", { x: boxX, y, width: boxW, height: BOX_H, rx: 10, class: `sv-box${master ? " sv-master" : ""}${L && L.state === "error" ? " sv-bad" : ""}` }));
      g.append(s("text", { x: boxX + 12, y: y + 20, class: "sv-t sv-name" }, fit(`${b.name} · ${b.model} · ${info.address || ""}`, boxW - 120)),
               s("text", { x: xr - 12, y: y + 20, "text-anchor": "end", class: `sv-t sv-role${master ? " sv-accent" : ""}` }, t(ROLE[role] || role)));
      const facts = `${fmtInt(info.channels)} ${t("ch")} · ${ns ? fmtMsps(1000 / ns) : "?"} MS/s · ${t("window {w} µs, {p} µs before", { w: fmtNum(win / 1000, 3), p: fmtNum(pre / 1000, 3) })}`;
      g.append(s("text", { x: boxX + 12, y: y + 39, class: "sv-t sv-dim" }, fit(facts, boxW - 24)));
      const tt = triggerText(b, trig, k, c);
      const delay = trig.run_delay ? ` (${t("run delay {r} × {s} ns", { r: fmtInt(trig.run_delay), s: fmtInt(info.run_delay_step_ns || 0) })})` : "";
      const outText = sinChain && k < n - 1 ? t("the run signal") : tt.out.length ? tt.out.join(" + ") : "";
      const line2 = [outText ? `TRG-OUT: ${outText}` : "", trig.start ? `${t("start")}: ${t(START[trig.start] || trig.start)}${delay}` : ""]
        .filter(Boolean).join(" · ");
      g.append(s("text", { x: boxX + 12, y: y + 56, class: "sv-t" }, fit(`${t("trigger")}: ${tt.on}`, boxW - 24)),
               s("text", { x: boxX + 12, y: y + 72, class: "sv-t" }, fit(line2, boxW - 24)));
      let state = t("no run yet");
      if (L) {
        const mon = L.monitors || {};
        const temps = Object.entries(mon).filter(([kk, vv]) => kk.startsWith("temp") && typeof vv === "number").map(([, vv]) => vv);
        const off = match && match.offsets ? match.offsets[b.name] : null;
        state = [t(L.state || "stopped"), `${fmtInt(L.events)} ${t("events")}`, L.rate ? `${fmtNum(L.rate, 1)} Hz` : null,
                 temps.length ? `${fmtNum(Math.max(...temps), 0)} °C` : null,
                 mon.pll_ok === 0 ? t("PLL not locked") : null,
                 L.error_flags ? t("failure flags 0x{f}", { f: Number(L.error_flags).toString(16) }) : null,
                 off ? t("Δt {d} ns", { d: `${off.mean_ns >= 0 ? "+" : "−"}${fmtNum(Math.abs(off.mean_ns), 0)}` }) : (match && match.reference === b.name ? t("time reference") : null)]
          .filter(Boolean).join(" · ");
      }
      g.append(s("circle", { cx: boxX + 16, cy: y + 89, r: 4, class: `sv-led sv-led-${L ? L.state || "stopped" : "none"}` }),
               s("text", { x: boxX + 26, y: y + 93, class: "sv-t sv-dim" }, fit(state, boxW - 40)));
      svg.append(g);
      // the cables to the next board
      if (k < n - 1) {
        const yA = y + BOX_H, yB = y0(k + 1), mid = (yA + yB) / 2;
        const xClk = boxX + 40, xTrg = xr - 40;
        const right = sinChain || (trgChain && setup !== "logic_or");
        const both = clockChain && right;            // two labels: the clock's above, the other below
        if (clockChain) {
          svg.append(s("line", { x1: xClk, y1: yA, x2: xClk, y2: yB - 1, class: "sv-clk", "marker-end": "url(#sv-arrow-clk)" }),
                     s("text", { x: xClk + 8, y: both ? mid - 6 : mid + 4, class: "sv-t sv-small" }, t("CLK-OUT → CLK-IN: the clock")));
        }
        if (sinChain) {
          svg.append(s("line", { x1: xTrg, y1: yA, x2: xTrg, y2: yB - 1, class: "sv-sin", "marker-end": "url(#sv-arrow-sin)" }),
                     s("text", { x: xTrg - 8, y: both ? mid + 14 : mid + 4, "text-anchor": "end", class: "sv-t sv-small" }, t("TRG-OUT (run) → S-IN")));
        } else if (right) {
          const label = start === "first_trigger" ? t("TRG-OUT → TRG-IN: the start, then the triggers") : t("TRG-OUT → TRG-IN");
          svg.append(s("line", { x1: xTrg, y1: yA, x2: xTrg, y2: yB - 1, class: "sv-trg", "marker-end": "url(#sv-arrow-trg)" }),
                     s("text", { x: xTrg - 8, y: both ? mid + 14 : mid + 4, "text-anchor": "end", class: "sv-t sv-small" }, label));
        }
      }
    });
    // the logic unit of setup logic_or: every TRG-OUT in, its OR back into every TRG-IN
    if (setup === "logic_or" && n) {
      const yU = y0(n - 1) + BOX_H + 24;
      svg.append(s("rect", { x: boxX + boxW / 2 - 120, y: yU, width: 240, height: 28, rx: 6, class: "sv-ext" }),
                 s("text", { x: boxX + boxW / 2, y: yU + 18, "text-anchor": "middle", class: "sv-t" }, t("logic unit: OR of every TRG-OUT → every TRG-IN")));
      boards.forEach((_, k) => {
        const yy = y0(k) + BOX_H / 2;
        svg.append(s("line", { x1: xr, y1: yy, x2: W - 3, y2: yy, class: "sv-trg" }));
      });
      svg.append(s("line", { x1: W - 3, y1: y0(0) + BOX_H / 2, x2: W - 3, y2: yU + 14, class: "sv-trg" }),
                 s("line", { x1: W - 3, y1: yU + 14, x2: boxX + boxW / 2 + 120, y2: yU + 14, class: "sv-trg", "marker-end": "url(#sv-arrow-trg)" }));
    }
    clear(host, svg);
    // the sync check, in words
    const lines = [];
    if (setup === "software") lines.push(cfg.trigger.software_target === "first" && n > 1
      ? t("Software triggers from the DAQ to the first board, which passes them on.")
      : t("Software triggers from the DAQ to each board."));
    if (n > 1 && cfg.run.clock !== "chain") lines.push(t("Independent clocks: every board on its own oscillator, so the boards' timestamps drift apart by some ppm."));
    if (match && match.applies) {
      const miss = Object.entries(match.missing || {}).filter(([, m]) => m).map(([nm, m]) => `${nm} ${fmtInt(m)}`).join(", ");
      lines.push(t("Sync check: {n} triggers on every board within {w} ns · {o} out of sync · missing: {m}",
                   { n: fmtInt(match.built), w: fmtInt(match.window_ns), o: fmtInt(match.out_of_sync), m: miss || t("none") }));
    } else if (match) lines.push(t("Sync check: not for this setup ({why})", { why: t(match.why || "") }));
    clear(foot, lines.map((x) => h("div", x)));
  }

  return { el, render };
}

// Run page, the front page: check the boards and start and stop runs (operators); the waveforms, live or from a
// file, in the big part; beside them three tabs: Plot (what the plots show), Progress (the run, one row per board,
// statistics, the sync check) and Setup (the boards and their cables, setupview.js); under those the DAQ program's
// output. Everyone sees it live. The dividers can be dragged and the tab is kept (for this browser).
import { SLOW_MS, get, post, put } from "../api.js";
import { T, t } from "../i18n.js";
import { LinePlot, fmtTime } from "../plots.js";
import { basename, chip, clear, confirmDialog, dialog, fail, fmtBytes, fmtCompact, fmtDuration, fmtInt, fmtNum, h, icon,
         segmented, setText, splitter, store, toast, toggle } from "../ui.js";
import { wavePanel } from "../wavepanel.js";
import { setupView } from "../setupview.js";

const BOARD_STATES = { waiting: ["", T("waiting")], connecting: ["busy pulse", T("connecting")], connected: ["busy", T("connected")],
                       configuring: ["busy pulse", T("configuring")], configured: ["busy", T("configured")],
                       calibrating: ["busy pulse", T("calibrating")], baselines: ["busy pulse", T("finding baselines")],
                       armed: ["busy", T("armed")], running: ["ok", T("running")], stopping: ["busy pulse", T("stopping")],
                       stopped: ["", T("stopped")], error: ["error", T("error")] };
export const SETUP_NAMES = { wavedump: T("each board as its WaveDump settings say"), master: T("the master self-triggers, the others follow"),
                             external: T("common external trigger"), software: T("software triggers"), logic_or: T("OR in a logic unit") };
const START_SHORT = { software: T("started one after another"), first_trigger: T("started by the first TRG-IN pulse"),
                      sin_chain: T("started by RUN on TRG-OUT → S-IN"), sin_fanout: T("started by an S-IN gate") };
export const ROLE_NAMES = { master: T("master"), middle: T("chain"), last: T("end of chain"), single: T("on its own") };
const QUIET_S = 5;

function fmtRate(v) {
  if (v === null || v === undefined) return "—";
  return v >= 1000 ? fmtCompact(v) : fmtNum(v, v >= 100 ? 0 : v >= 10 ? 1 : 2);
}

export function configSummary(app) {
  const c = app.state.config, cfg = c.config, sim = app.state.settings.values.use_simulator;
  const n = cfg.boards.filter((b) => b.enabled).length;
  const sync = n < 2 ? t("one board") : `${cfg.run.clock === "chain" ? t("clock chain") : t("independent clocks")}, ${t(START_SHORT[cfg.run.start] || cfg.run.start)}`;
  const data = sim ? t("{folder} (simulator)", { folder: `${cfg.run.data_dir.replace(/\/+$/, "")}/simulated` })
                   : cfg.run.write_raw ? cfg.run.data_dir : t("not written");
  return t("{n} boards · {sync} · trigger: {setup} · run time {d} · data: {data}",
           { n, sync, setup: t(SETUP_NAMES[cfg.trigger.setup] || cfg.trigger.setup),
             d: cfg.run.duration_s ? fmtDuration(cfg.run.duration_s) : t("until Stop"), data });
}

// the simulator is on: say so plainly before a run starts (or the configuration goes to the boards), and how to use
// the real cards instead
export function simulatorWarning(forRun = true) {
  return h("div.notice.warn.sim-warn", icon("alert"), h("div.stack", { style: "gap:4px" },
    h("b", forRun ? t("The simulator is ON: this run uses simulated boards, not your CAEN cards.")
                  : t("The simulator is ON: the configuration goes to simulated boards, not to your CAEN cards.")),
    forRun ? h("span", t("Nothing is read from the real boards: the data are made up. They go into the folder “simulated” inside the data folder, apart from the real runs.")) : null,
    h("span", t("To use the real cards: Settings (at the top of the page) → simulator → switch off “use simulated boards instead of the real ones (no hardware)” → Save settings; then Check boards."))));
}

// Send to boards (Run and Configuration pages): the configuration being edited goes to every board switched on, now:
// each is reset and given every parameter, as at the start of a run, without taking data. Start run does the same
// first anyway; this shows before a run whether every board takes it. before(): the page's own edits are sent first.
export async function sendToBoards(app, before) {
  if ((app.state.run && app.state.run.active) || sequenceGoing(app)) {      // the server refuses then too
    toast(t("Not during a run: the run sent the configuration to the boards when it started"), "error");
    return;
  }
  const names = app.state.config.config.boards.filter((b) => b.enabled).map((b) => b.name);
  if (!names.length) { toast(t("No board is switched on in the configuration"), "error"); return; }
  const sim = app.state.settings.values.use_simulator;
  const ok = await confirmDialog(t("Send the configuration to the boards?"), [
    sim ? simulatorWarning(false) : null,
    t("Each board switched on ({names}) is reset and given every setting of the configuration on the Configuration page, its ADCs calibrated and its BASELINE_LEVEL baselines found, as at the start of a run (and as WaveDump does at its start). No data are taken.", { names: names.join(", ") }),
    t("Start run does this too, first thing: a run always uses the configuration as it is on the page, saved to a file or not. Send it now to see, before the run, that every board takes it."),
  ], t("Send to boards"));
  if (!ok) return;
  let r;
  try {
    if (before) await before();
    toast(t("Sending the configuration to {n} boards…", { n: names.length }));
    r = await post("/api/boards/apply", {}, { timeout: SLOW_MS });
  } catch (err) { fail(err); return; }
  const good = r.results.filter((b) => b.ok).length;
  const rows = r.results.map((b) => {
    const warn = b.ok && b.warnings && b.warnings.length;
    return h(`li.${b.ok ? (warn ? "warning" : "ok") : "error"}`, icon(b.ok && !warn ? "check" : "alert"),
      h("div.stack", { style: "gap:2px;min-width:0" },
        h("div", h("b", b.name), b.uri ? h("span.mono.small", ` · ${b.uri}`) : null),
        b.ok ? h("span", t("took it: {n} calls; record {len} samples, POST_TRIGGER {post} %",
                          { n: b.sent, len: b.record_length ?? "?", post: b.post_trigger ?? "?" }))
             : h("span.break", b.error || t("no answer")),
        b.ok && b.baselines && Object.keys(b.baselines).length ? h("span.small", spread(t("baselines"), b.baselines) + " · " + spread(t("thresholds"), b.thresholds || {})) : null,
        (b.warnings || []).map((w) => h("span.small.break", w))));
  });
  const all = good === r.results.length;
  await dialog({ title: all ? t("Every board took the configuration") : t("{good} of {n} boards took the configuration", { good, n: r.results.length }),
                 body: h("div.stack", r.simulator ? h("div.notice.warn", icon("alert"), t("Simulated boards (the simulator is ON), not the CAEN cards.")) : null,
                         h("ul.problems", rows),
                         all ? null : h("p.hint", { style: "margin:0" }, t("A run would stop at the same place: correct the configuration (or the board), then send it again."))) });
}

// "baselines 8190 … 8193 (16 channels)": the lowest and highest of a board's values per channel
function spread(label, values) {
  const v = Object.values(values).filter((x) => Number.isFinite(x));
  if (!v.length) return `${label} —`;
  const lo = Math.min(...v), hi = Math.max(...v);
  return `${label} ${lo === hi ? fmtNum(lo, 0) : `${fmtNum(lo, 0)} … ${fmtNum(hi, 0)}`} (${v.length} ${t("channels")})`;
}

// a sequence of runs is going, also in the pause between two of its runs: the boards are the DAQ's
export function sequenceGoing(app) {
  return Boolean(app.state.sequence && app.state.sequence.state === "running");
}

export function viewerNotice(app, text) {
  if (app.can("control")) return null;
  return h("div.notice", icon("eye"), h("span.grow", text),
           app.me.user ? null : h("button.btn.btn-sm", { type: "button", onclick: () => window.v17SignIn() }, t("Sign in")));
}

export function runPage(root, app) {
  const page = h("div.page.fit.run-page");
  root.appendChild(page);
  const summary = h("span.sub");
  page.appendChild(h("div.page-head", h("h1", t("Run")), summary));
  const notice = viewerNotice(app, t("You are watching. Operators check the boards and start and stop runs; sign in as one to do so."));
  if (notice) page.appendChild(notice);

  // ---- the run bar ----
  const checkBtn = h("button.btn", { type: "button", onclick: checkBoards,
                                     title: t("Connect to every board of the configuration and read what it is (model, serial, firmware, temperatures)") },
                     icon("link"), t("Check boards"));
  const sendBtn = h("button.btn", { type: "button", onclick: () => sendToBoards(app) }, icon("send"), t("Send to boards"));
  const startBtn = h("button.btn.btn-primary", { type: "button", onclick: startRun }, icon("run"), t("Start run"));
  const stopBtn = h("button.btn", { type: "button", onclick: stopRun, title: t("End the run cleanly: every board is stopped (the master first) and read until its memory is empty") },
                    icon("stop"), t("Stop"));
  const forceBtn = h("button.btn", { type: "button", onclick: forceTrigger }, icon("zoom"), t("Force trigger"));
  const seqBtn = h("button.btn", { type: "button", onclick: sequenceDialog,
                                   title: t("Runs one after the other: N repeats, or a scan of a threshold, a baseline, a DC offset, the window or a register") },
                  icon("list"), t("Sequence…"));
  const seqLine = h("div.row.nowrap.seq-line.hidden");
  const killBtn = h("button.btn.btn-danger", { type: "button", onclick: killRun,
                                               title: t("Only if Stop does not work: the end of the data can be lost and the boards stay armed") },
                    icon("kill"), t("Kill"));
  const convert = toggle(t("Convert to ROOT after the run"), app.state.settings.values.convert_to_root, async (on) => {
    try { await put("/api/settings", { changes: { convert_to_root: on } }); } catch (err) { fail(err); convert.input.checked = !on; }
  }, { disabled: !app.can("control") });
  convert.title = t("When the run ends, each of its .raw files becomes a .root file next to it, checked against the .raw file, which stays");
  const phase = h("span.run-phase");
  const who = h("span.text2.small");
  const timeText = h("span.num.text2");
  const bar = h("div.progress", h("span", { style: "width:0%" }));
  const result = h("div");
  const noteText = h("span.run-note-text"), noteLabel = h("b.small");
  const noteLine = h("div.row.nowrap.run-note", icon("file"), noteLabel, noteText,
                     app.can("control") ? h("a.small", { href: "#config", title: t("The note is on the Configuration page") }, t("edit")) : null);
  page.appendChild(h("div.card.run-bar",
    h("div.card-body.stack",
      h("div.row", checkBtn, sendBtn, h("span.sep"), startBtn, seqBtn, stopBtn, killBtn, forceBtn, h("span.sep"), phase, who, h("span.spacer"), timeText, convert),
      bar, noteLine, seqLine, result)));

  // ---- waveforms | progress and output ----
  let boardEls = [];
  const waves = wavePanel(app, { onBoard: (name) => markBoard(name) });
  const tiles = h("div.stats.compact");
  const boardRows = h("tbody");
  const boardTable = h("table.table.cards-table",
    h("thead", h("tr",
      h("th", { title: t("Click a board to see its waveforms. The dot before the name is the last board check: grey not checked, green it answered, red it did not") }, t("Board")),
      h("th", t("State")),
      h("th.n", { title: t("Events the board sent in this run") }, t("Events")),
      h("th.n", { title: t("Events per second over the newest 10 s") }, "Hz"),
      h("th.n", { title: t("Data rate of the board over the newest 10 s") }, "MB/s"),
      h("th.n", { title: t("The event counter of the board's newest event (the boards of a common trigger count alike)") }, t("Event counter")),
      h("th.n", { title: t("The hottest of the board's ADCs (°C; at 70 °C it switches its channels off)") }, "°C"))),
    boardRows);
  const syncLine = h("div.sync-line");
  const statRows = h("tbody");
  const statTable = h("table.table.cards-table.stat-table",
    h("thead", h("tr",
      h("th", t("Statistics")),
      h("th.n", { title: t("Events waiting in the board's memory (0x812C) at the last reading: they grow when the readout cannot keep up") }, t("In memory")),
      h("th.n", { title: t("Its memory was full at the last reading (0x8104 bit 4): it took no trigger then") }, t("Full")),
      h("th.n", { title: t("Its clock: internal (its own oscillator) or from CLK-IN (0x8104 bit 5)") }, t("Clock")),
      h("th.n", { title: t("PLL lock (0x8104 bit 7): unlocked means its sampling clock is not to be trusted") }, "PLL"),
      h("th.n", { title: t("Sync check: the mean difference of this board's timestamps from the first board's for the same trigger, and the spread (lowest … highest)") }, t("Δt to first")))),
    statRows);
  const plotBox = h("div.bw-plot");
  const rootBox = h("div.stack", { style: "gap:6px" });
  const setup = setupView(app);
  const panels = {
    plot: h("div.tab-panel", waves.controls),
    progress: h("div.tab-panel.stack", h("div.hint", { id: "check-when" }), tiles, syncLine, h("div.table-wrap", boardTable),
                h("div.table-wrap", statTable), plotBox, rootBox),
    setup: h("div.tab-panel", setup.el),
  };
  let tab = ["plot", "progress", "setup"].includes(store("run.tab")) ? store("run.tab") : "plot";
  const tabSeg = segmented([["plot", t("Plot")], ["progress", t("Progress")], ["setup", t("Setup")]], tab, (v) => setTab(v), { label: t("Panel") });
  tabSeg.title = t("Plot: what the plots show · Progress: the run, its boards, statistics and the sync check · Setup: the boards and their cables, from the configuration");
  const tabsCard = h("div.card.fill.side-tabs", h("div.card-head", tabSeg),
                     h("div.card-body.side-body", panels.plot, panels.progress, panels.setup));
  function setTab(v) {
    tab = v;
    store("run.tab", v);
    tabSeg.set(v);
    for (const [k, p] of Object.entries(panels)) p.classList.toggle("hidden", k !== v);
    if (v === "setup") setup.render();
  }
  const log = h("div.log", { role: "log", "aria-live": "off" });
  const follow = toggle(t("Follow"), true, (on) => { if (on) log.scrollTop = log.scrollHeight; });
  const logCard = h("div.card.fill", h("div.card-head", h("h2.card-title", t("DAQ output")), h("span.spacer"), follow),
                    h("div.card-body.flush", { style: "flex:1 1 auto;display:flex;flex-direction:column" }, log));
  const side = splitter(tabsCard, logCard, { key: "run.side", vertical: true, initial: 0.66 });
  page.appendChild(splitter(waves.el, side, { key: "run.main", vertical: false, initial: 0.7, min: 300 }));
  setTab(tab);
  const plot = new LinePlot(plotBox, { xLabel: t("run time (s)"), yLabel: "MB/s" });
  let plotted = "";                // the MB/s points drawn (run, and how many): drawn again only when a point came

  // the boards shown: of the run going (or the last one), else of the configuration
  function boardList() {
    const r = app.state.run, shown = r && r.active ? r : r && r.last;
    if (shown && shown.boards && shown.boards.length) return shown.boards.map((b) => ({ name: b.name, uri: b.uri, role: b.role, model: b.model }));
    const plans = app.state.config.plans || [], info = app.state.config.boards || [];
    return app.state.config.config.boards.map((b, i) => [b, info[i] || {}]).filter(([b]) => b.enabled).map(([b, x]) => {
      const p = plans.find((y) => y.name === b.name);
      return { name: b.name, uri: x.address || "", role: p ? p.role : "single", model: b.model };
    });
  }

  function buildBoards() {
    boardEls = boardList().map((b) => {
      const checkLed = h("span.led.small"), stateLed = h("span.led"), stateText = h("span"), quiet = h("span");
      const ev = h("td.n"), rate = h("td.n"), mbps = h("td.n"), trig = h("td.n"), temp = h("td.n");
      const msg = h("td.board-msg", { colspan: "7" });
      const where = `${b.name} · ${b.model} · ${b.uri} · ${t(ROLE_NAMES[b.role] || b.role)} · ${t("click: its waveforms")}`;
      const pick = () => showBoard(b.name);
      const row = h("tr.pick", { title: where, tabindex: "0", "aria-label": t("Board {n}: show its waveforms", { n: b.name }),
                                 onclick: pick, onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(); } } },
                    h("td", h("div.row.nowrap", { style: "gap:6px" }, checkLed, h("b", b.name), h("span.hint", b.model),
                                b.role === "master" ? h("span.chip.accent", { title: t("the master: the first board (its trigger, clock and start drive the others in a chained setup)") }, t("M")) : null)),
                    h("td", h("span.row.nowrap", { style: "gap:6px" }, stateLed, stateText, quiet)), ev, rate, mbps, trig, temp);
      const msgRow = h("tr.msg-row.hidden", msg);
      const sTrig = h("td.n"), sLost = h("td.n"), sIcr = h("td.n"), sDead = h("td.n"), sOff = h("td.n");
      const flag = h("span");
      const statRow = h("tr", h("td", h("div.row.nowrap", { style: "gap:6px" }, h("b", b.name), flag)), sTrig, sLost, sIcr, sDead, sOff);
      return { row, msgRow, checkLed, stateLed, stateText, quiet, ev, rate, mbps, trig, temp, msg, where, name: b.name,
               statRow, sTrig, sLost, sIcr, sDead, sOff, flag, role: b.role };
    });
    clear(boardRows, boardEls.map((b) => [b.row, b.msgRow]));
    clear(statRows, boardEls.map((b) => b.statRow));
    markBoard(waves.board());
    showCheck();
    showRun();
  }

  function showBoard(name) {
    if (!waves.showBoard(name)) { toast(t("The file shown has no data of board {n}", { n: name }), "error"); return; }
    const r = waves.el.getBoundingClientRect();
    if (r.top < 0 || r.top > window.innerHeight - 120) waves.el.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function markBoard(name) {
    for (const b of boardEls) {
      b.row.classList.toggle("on", b.name === name);
      b.row.setAttribute("aria-current", b.name === name ? "true" : "false");
    }
  }

  function showCheck() {
    const C = app.state.boards;
    const res = (C && C.results) || [];
    boardEls.forEach((b) => {
      const r = res.find((x) => x.name === b.name);
      const state = !r || r.ok === null || r.ok === undefined ? (r && r.checking ? "busy pulse" : "") : r.ok ? (r.stale ? "warn" : "ok") : "error";
      b.checkLed.className = `led small ${state}`;
      const f = r && r.facts ? r.facts : null;
      b.checkLed.title = !r || (r.ok === null && !r.checking) ? t("not checked") : r.checking ? t("checking…")
                       : r.ok ? `${f.version_name || f.model || "?"} · ${t("serial {s}", { s: f.serial || "?" })} · ${f.firmware || "?"} (ROC ${f.roc_fw || "?"}, AMC ${f.amc_fw || "?"}) · ${t("clock")} ${f.clock_external ? "CLK-IN" : t("internal")} · PLL ${f.pll_ok ? t("locked") : t("NOT locked")}${r.stale ? " · " + t("checked at another address") : ""}${C.simulator ? " · " + t("simulated") : ""}`
                       : r.error || t("no answer");
    });
    const when = document.getElementById("check-when");
    if (when) setText(when, C && C.checked_at ? t("boards checked {time} by {who}", { time: new Date(C.checked_at * 1000).toLocaleTimeString(), who: C.by }) + (C.simulator ? ` · ${t("simulated")}` : "") : "");
    const active = app.state.run && app.state.run.active;
    const seqGoing = sequenceGoing(app);                 // also between two of its runs: the server refuses a check then
    checkBtn.disabled = !app.can("control") || Boolean(C && C.running) || Boolean(active) || seqGoing;
    checkBtn.title = active || seqGoing ? t("Not during a run: the table shows the boards") : t("Connect to every board of the configuration and read what it is (model, serial, firmware, temperatures)");
    sendBtn.disabled = !app.can("control") || Boolean(C && C.running) || Boolean(active) || seqGoing;
    sendBtn.title = active || seqGoing ? t("Not during a run: the run sent the configuration to the boards when it started")
                  : t("Reset every board switched on and send it the configuration now, as at the start of a run, without taking data");
  }

  function showRun() {
    const r = app.state.run;
    const active = Boolean(r && r.active);
    const last = r && !r.active ? r.last : null;
    const shown = active ? r : last;
    const control = app.can("control");
    const seqGoing = sequenceGoing(app);
    const checking = Boolean(app.state.boards && app.state.boards.running);    // a board check has the boards
    startBtn.disabled = !control || active || seqGoing || checking;           // between two runs of a sequence too
    startBtn.title = checking ? t("checking…") : "";
    stopBtn.disabled = !control || !active || Boolean(r.stop_sent_at);
    const killOk = active && r.stop_sent_at && (app.serverNow() - r.stop_sent_at) > r.kill_after_s;   // the server's seconds
    killBtn.disabled = !control || !killOk;
    const seq = app.state.sequence;
    seqBtn.disabled = !control || active || seqGoing || checking;
    seqBtn.title = checking ? t("checking…") : t("Runs one after the other: N repeats, or a scan of a threshold, a baseline, a DC offset, the window or a register");
    showSequence(seq);
    const targets = (active && r.force_targets) || [];
    forceBtn.disabled = !control || !active || r.phase !== "running" || !targets.length || Boolean(r.stop_sent_at);
    forceBtn.title = !active ? t("During a run: one software trigger now")
      : targets.length ? t("One software trigger now, to {b}: every board records it", { b: targets.join(", ") })
      : t("In this trigger setup the triggers come from outside (a pulser, a fan-out, a logic unit): a software trigger would reach one board only");
    setText(phase, active ? app.phaseText(r) : last ? (last.phase === "finished" ? t("Finished") : t("Failed")) : t("Idle"));
    phase.style.color = active ? "" : last && last.phase === "failed" ? "var(--critical-text)" : "";
    setText(who, shown ? [shown.run_name ? `${shown.run_name} · ` : "", t("started by {name} · {time}", { name: shown.started_by || "?", time: new Date(shown.started * 1000).toLocaleString() }),
                          shown.simulator ? " · " + t("SIMULATOR: no hardware is used") : ""].join("") : "");
    const tt = shown ? shown.t || 0 : 0;
    const dur = shown ? shown.duration : app.state.config.config.run.duration_s;
    bar.firstChild.style.width = `${dur ? Math.min(100, (100 * tt) / dur) : active ? 100 : 0}%`;
    bar.className = `progress ${last && last.phase === "failed" ? "critical" : last ? "good" : active && !dur ? "indeterminate" : ""}`;
    setText(timeText, dur ? `${fmtDuration(tt)} / ${fmtDuration(dur)}` : `${fmtDuration(tt)} · ${t("until Stop")}`);
    clear(result);
    if (last) {
      const why = last.stop_reason ? ` (${last.stop_reason})` : "";
      if (last.phase === "finished") {
        result.appendChild(h("div.notice", icon("check"), t("Run finished{why}: {n} events from {b} boards, {mb} in the data files; every board was read to its end.",
                                                            { why, n: fmtInt(last.events), b: (last.boards || []).length, mb: fmtBytes(last.bytes) })));
      } else {
        result.appendChild(h("div.notice.error", icon("alert"),
                             t("Run failed (exit code {c}){why}: {err}", { c: last.exit_code ?? "?", why, err: (last.errors || []).slice(0, 3).join("; ") || t("see the DAQ output") })));
      }
    } else if (active && r.stop_sent_at) {
      result.appendChild(h("div.notice.info", icon("info"), t("Stop sent by {name}: the boards are stopped and their last events read.", { name: r.stopped_by || "?" })));
    } else if (active && r.warnings && r.warnings.length) {
      result.appendChild(h("div.notice.warn", icon("alert"), r.warnings[r.warnings.length - 1]));
    }
    result.classList.toggle("hidden", !result.childElementCount);
    const note = active ? r.note || "" : app.state.config.note || "";
    setText(noteLabel, active ? t("Note:") : t("Note for the next run:"));
    setText(noteText, note.replace(/\s*\n\s*/g, " · "));
    noteText.title = note;
    noteLine.classList.toggle("hidden", !note);
    // the boards
    const states = shown && shown.boards ? shown.boards : [];
    const match = shown ? shown.matching : null;
    const lag = active && shown.now ? Math.max(0, app.serverNow() - shown.now) : 0;      // since the server said it
    boardEls.forEach((b) => {
      const s = states.find((x) => x.name === b.name);
      const state = s ? s.state || "stopped" : "waiting";       // a run.json read after a server restart has no states
      const [led, text] = BOARD_STATES[state] || ["", state];
      b.stateLed.className = `led ${led}`;
      setText(b.stateText, t(text) + (s && s.ended && !active ? ` · ${t(s.ended)}` : ""));
      setText(b.ev, s ? fmtInt(s.events) : "—");
      setText(b.rate, s ? fmtRate(s.rate) : "—");
      setText(b.mbps, s && s.mbps !== null && s.mbps !== undefined ? fmtNum(s.mbps, 2) : "—");
      setText(b.trig, s && s.last_trigger !== null && s.last_trigger !== undefined ? fmtInt(s.last_trigger) : "—");
      const temps = s && s.monitors ? Object.entries(s.monitors).filter(([k, v]) => k.startsWith("temp") && typeof v === "number").map(([, v]) => v) : [];
      setText(b.temp, temps.length ? fmtNum(Math.max(...temps), 0) : "—");
      b.temp.title = s && s.monitors ? Object.entries(s.monitors).map(([k, v]) => `${k}: ${v}`).join(" · ") : "";
      const age = s && s.age !== null && s.age !== undefined ? s.age + lag : null;
      const limit = Math.max(QUIET_S, s && s.rate ? 3 / s.rate : 0);
      const quiet = active && shown.phase === "running" && age !== null && age > limit;
      clear(b.quiet, quiet ? chip(t("quiet {s} s", { s: Math.round(age) }), "warning", "alert") : null);
      const msg = s && s.message ? s.message : "";
      setText(b.msg, msg);
      b.msgRow.classList.toggle("hidden", !msg);
      b.row.classList.toggle("error", Boolean(s && s.state === "error"));
      b.row.title = s ? `${b.where} · ${s.serial ? t("serial {s}", { s: s.serial }) + " · " : ""}${fmtBytes(s.bytes)} · ${(s.files || []).map((f) => basename(f.path)).join(", ")}` : b.where;
      // statistics: what the board says of itself (its status registers), and the sync check
      const mo = (s && s.monitors) || {};
      setText(b.sTrig, mo.events_stored !== undefined ? fmtInt(mo.events_stored) : "—");
      setText(b.sLost, mo.full !== undefined ? (mo.full ? t("full") : t("no")) : "—");
      b.sLost.classList.toggle("warn-text", Boolean(mo.full));
      setText(b.sIcr, mo.clock_external !== undefined ? (mo.clock_external ? "CLK-IN" : t("internal")) : "—");
      setText(b.sDead, mo.pll_ok !== undefined ? (mo.pll_ok ? t("locked") : t("UNLOCK")) : "—");
      b.sDead.classList.toggle("warn-text", mo.pll_ok === 0);
      const off = match && match.offsets ? match.offsets[b.name] : null;
      setText(b.sOff, off ? `${fmtSigned(off.mean_ns)} ns` : b.name === (match && match.reference) ? t("first") : "—");
      b.sOff.title = off ? t("{n} triggers: {lo} … {hi} ns, σ {sd} ns", { n: fmtInt(off.n), lo: fmtSigned(off.min_ns), hi: fmtSigned(off.max_ns), sd: fmtNum(off.std_ns, 1) }) : "";
      const flags = s && s.error_flags, fail = s && s.board_fail;
      clear(b.flag, flags ? chip(t("error flags 0x{f}", { f: flags.toString(16) }), "critical", "alert") : fail ? chip(t("board fail"), "critical", "alert") : null);
    });
    showMatching(match, active);
    // tiles
    const first = states[0];
    const files = shown && shown.data_files ? shown.data_files : [];
    const totalMbps = states.reduce((a, s) => a + (s.mbps || 0), 0);
    clear(tiles,
          tile(t("Run time"), shown ? fmtDuration(tt) : "—", shown ? (dur ? t("of {r}", { r: fmtDuration(dur) }) : t("until Stop")) : ""),
          tile(t("Events"), first ? fmtInt(first.events) : "—", first ? t("of {b} (the first board)", { b: first.name }) : ""),
          tile(t("Event rate"), first ? fmtRate(first.rate) : "—", t("Hz · newest 10 s")),
          tile(t("Data rate"), shown && states.length ? fmtNum(totalMbps, 2) : "—", t("MB/s · all boards")),
          tile(t("Data"), shown ? fmtBytes(shown.bytes) : "—", shown ? t("{n} files", { n: files.length }) : ""),
          tile(t("Boards"), shown ? String(states.length) : String(boardEls.length),
               shown ? t(shown.clock === "chain" && states.length > 1 ? "clock chain" : states.length > 1 ? "independent clocks" : "one board") : ""));
    const series = (shown && shown.mbps_series) || [];
    const key = `${shown ? shown.run_dir : ""}|${shown ? shown.mbps_version || 0 : 0}|${series.length}`;
    if (key !== plotted) { plotted = key; plot.setPoints(series); }
  }

  function fmtSigned(v) { return `${v > 0 ? "+" : v < 0 ? "−" : ""}${fmtNum(Math.abs(v), Math.abs(v) < 10 ? 1 : 0)}`; }

  function showMatching(m, active) {
    if (!m) { clear(syncLine); syncLine.classList.add("hidden"); return; }
    syncLine.classList.remove("hidden");
    if (!m.applies) {
      clear(syncLine, h("span.text2.small", t("Sync check: not for this setup ({why})", { why: t(m.why || "") })));
      return;
    }
    const miss = Object.entries(m.missing || {}).filter(([, n]) => n);
    const bad = m.out_of_sync || miss.length;
    clear(syncLine, h(`span.led${bad ? ".warn" : m.checked ? ".ok" : ""}`),
          h("span.small", t("Sync check: {n} triggers on every board within {w}", { n: fmtInt(m.built), w: fmtTime(m.window_ns) }),
            " · ", h(m.out_of_sync ? "b.warn-text" : "span", t("{n} out of sync", { n: fmtInt(m.out_of_sync) })),
            " · ", miss.length ? h("b.warn-text", t("missing: {list}", { list: miss.map(([n, k]) => `${n} ${fmtInt(k)}`).join(", ") }))
                               : t("none missing"),
            active ? h("span.text2", ` · ${t("counted when every board is past a trigger")}`) : null));
    syncLine.title = m.same_clock ? t("Every event counter that every board has passed: on every board, and its timestamp (less the board's offset at the first event) within the window of the first board's (Configuration: sync window)")
                                  : t("Every event counter that every board has passed: on every board, and the time since the event before within the window (plus 200 ppm: the boards' clocks run apart) of the first board's");
  }

  function tile(label, value, note) {
    return h("div.stat", { title: note || "" }, h("span.label", label), h("div.value", value), note ? h("div.note", note) : null);
  }

  function showRoot() {
    const R = app.state.root;
    clear(rootBox);
    if (!R) return;
    const last = R.history && R.history.length ? R.history[R.history.length - 1] : null;
    if (R.busy) {
      const name = basename(R.current || "");
      rootBox.append(h("div.row.nowrap", h("span.led.busy.pulse"),
                       h("span.grow.break.small", t("ROOT: converting {name} ({n} of {total}) · {p} %", { name, n: R.number, total: R.total, p: Math.round(R.percent) }))),
                     h("div.row.nowrap", h("div.progress.grow", h("span", { style: `width:${R.percent}%` })),
                       app.can("control") ? h("button.btn.btn-sm", { type: "button", onclick: stopConverting }, t("Stop converting")) : null));
    } else if (last) {
      const ok = last.status === "ok";
      rootBox.append(h("div.row.nowrap", h(`span.led.${ok ? "ok" : "warn"}`),
                       h("span.grow.break.small", ok ? t("ROOT: {name} · {n} events, the same as in the .raw file", { name: basename(last.root), n: fmtInt(last.events_root) })
                                                     : t("ROOT: {name}: {status} ({message})", { name: basename(last.root || last.raw), status: t(last.status), message: last.message }))));
    }
  }

  // ---- the log ----
  function addLines(lines, reset) {
    const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    if (reset) log.replaceChildren();
    const frag = document.createDocumentFragment();
    for (const [n, text, err] of lines) {
      const warn = !err && text.includes("WARNING:");
      frag.appendChild(h(`div.line${err ? ".error" : warn ? ".warn" : ""}`, h("span.n", n), h("span", text)));
    }
    log.appendChild(frag);
    while (log.childElementCount > 5000) log.firstChild.remove();
    if (!log.childElementCount) log.appendChild(h("div.empty", t("The DAQ program has printed nothing yet.")));
    else if (log.firstChild.classList.contains("empty") && log.childElementCount > 1) log.firstChild.remove();
    if (follow.input.checked && (atEnd || reset)) log.scrollTop = log.scrollHeight;
  }

  // ---- actions ----
  async function checkBoards() {
    try { await post("/api/boards/check"); } catch (err) { fail(err); }
  }

  async function startRun() {
    let p;
    try { p = await get("/api/run/preview"); } catch (err) { fail(err); return; }
    if (p.errors.length || p.others.length || p.busy) {
      await dialog({ title: t("Cannot start"), body: h("ul.problems",
        p.busy ? h("li.error", icon("alert"), t("A run is going already.")) : null,
        p.others.map((o) => h("li.error", icon("alert"), t("A DAQ program is running already: pid {pid}", { pid: o.pid }))),
        p.errors.map((e) => h("li.error", icon("alert"), `${e.where}: ${e.message}`))) });
      return;
    }
    const facts = h("dl.facts",
      h("dt", t("Boards")), h("dd", p.boards > 1 ? `${p.boards} · ${t(p.clock === "chain" ? "clock chain" : "independent clocks")} · ${t(START_SHORT[p.start] || p.start)}` : `${p.boards} · ${t("one board")}`),
      h("dt", t("Trigger")), h("dd", t(SETUP_NAMES[p.setup] || p.setup)),
      h("dt", t("Run time")), h("dd", p.duration ? `${p.duration} s (${fmtDuration(p.duration)})` : t("until Stop")),
      p.max_events ? [h("dt", t("Events")), h("dd", t("stop at {n} events of the first board", { n: fmtInt(p.max_events) }))] : null,
      h("dt", t("Run record")), h("dd.mono.small", p.runs_folder),
      h("dt", t("Data")), h("dd.mono.small", p.data_folder ? `${p.data_folder}/${p.run_name}_BOARD.raw` : t("not written")),
      p.free_bytes !== null ? [h("dt", t("Free there")), h("dd", fmtBytes(p.free_bytes))] : null);
    const noteBox = h("textarea.input.note-input", { rows: "3", maxlength: "4000", "aria-label": t("Note for this run") });
    noteBox.value = app.state.config.note || "";
    const lines = [p.simulator ? simulatorWarning() : null, facts,
      h("div.field", h("label", t("Note for this run: kept with its configuration, in the run folder, in each data file and next to it")), noteBox),
      p.need_bytes && p.free_bytes !== null && p.free_bytes < p.need_bytes
        ? h("div.notice.warn", icon("alert"), t("WARNING: about {gb} GB are needed", { gb: (p.need_bytes / 1e9).toFixed(1) })) : null,
      p.converting ? h("div.notice", icon("info"), t("The ROOT conversion of the last run goes on during this run ({n} file(s) left).", { n: p.converting })) : null,
      ...p.warnings.map((w) => h("div.notice.warn", icon("alert"), `${w.where}: ${w.message}`))];
    const what = p.simulator
      ? (p.duration ? t("Start a SIMULATED run of {t} on {n} boards?", { t: fmtDuration(p.duration), n: p.boards }) : t("Start a SIMULATED run on {n} boards (until Stop)?", { n: p.boards }))
      : (p.duration ? t("Start a run of {t} on {n} boards?", { t: fmtDuration(p.duration), n: p.boards }) : t("Start a run on {n} boards (until Stop)?", { n: p.boards }));
    const choice = await dialog({ title: what, body: h("div.stack", lines.filter(Boolean)),
                                  actions: [{ label: t("Cancel"), value: false },
                                            p.simulator ? { label: t("Open Settings"), icon: "gear", value: "settings" } : null,
                                            { label: p.simulator ? t("Start simulated run") : t("Start run"), kind: "primary", value: true }].filter(Boolean) });
    if (choice === "settings") { location.hash = "#settings"; return; }
    if (choice !== true) return;
    try {
      await post("/api/run/start", { note: noteBox.value });
      toast(t("Run started"), "ok");
    } catch (err) { fail(err); }
  }

  function showSequence(seq) {
    const recent = seq && (seq.state === "running" || app.serverNow() - (seq.ended || 0) < 3600);
    seqLine.classList.toggle("hidden", !recent);
    if (!recent) return;
    const k = Math.min(seq.index, seq.count - 1), on = seq.state === "running";
    const done = (seq.runs || []).filter((r) => r.phase === "finished").length;
    clear(seqLine, icon("list"),
          h("b.small", t("Sequence {id}:", { id: seq.id })),
          h("span.small.grow.break", on ? t("run {k} of {n} · {step}", { k: k + 1, n: seq.count, step: seq.labels[k] }) + (seq.next_at ? ` · ${t("the next starts in a moment")}` : "")
                                    : `${t(seq.state)} · ${t("{d} of {n} runs finished", { d: done, n: seq.count })}`),
          on && app.can("control") ? h("button.btn.btn-sm", { type: "button", onclick: () => post("/api/sequence/stop", { now: false }).catch(fail),
                                                          title: t("The run going finishes; no further runs start (Stop ends the run too)") }, t("Stop after this run")) : null);
  }

  async function sequenceDialog() {
    const cfg = app.state.config.config;
    let kept = null;                       // the last sequence's settings (this browser): none when storage is off or spoilt
    try { kept = JSON.parse(store("seq.last") || "null"); } catch (e) { kept = null; }
    const st = { kind: "repeat", count: 5, duration_s: cfg.run.duration_s || 60, target: "threshold", board: "", path: "",
                 values: [50, 100, 150, 200].join(", "),
                 runs_per_value: 1, stop_on_failure: true, ...(kept && typeof kept === "object" && !Array.isArray(kept) ? kept : {}) };
    if (!["repeat", "scan"].includes(st.kind)) st.kind = "repeat";
    if (!["threshold", "baseline_level", "dc_offset", "post_trigger", "record_length", "register"].includes(st.target)) st.target = "threshold";
    const num = (key, lo, hi, width = "110px") => h("input.input.num", { type: "number", min: String(lo), max: String(hi), value: String(st[key]), style: `width:${width}`,
                                                                       oninput: (e) => { st[key] = Number(e.target.value); } });
    const repeatBox = h("div.form-grid", ...field2(t("runs"), num("count", 1, 1000)));
    const targetSel = h("select.input", { onchange: () => { st.target = targetSel.value; showKind(); } },
                        [["threshold", t("TRIGGER_THRESHOLD of every channel")], ["baseline_level", t("BASELINE_LEVEL of every channel (%)")],
                         ["dc_offset", t("DC_OFFSET of every channel (-50 to 50 %)")], ["post_trigger", "POST_TRIGGER (%)"],
                         ["record_length", t("RECORD_LENGTH (samples)")], ["register", t("a register (WRITE_REGISTER, hex)")]]
                          .map(([v, l]) => h("option", { value: v }, l)));
    targetSel.value = st.target;
    const boardSel = h("select.input", { onchange: () => { st.board = boardSel.value; } },
                       [h("option", { value: "" }, t("every board")), ...cfg.boards.filter((b) => b.enabled).map((b) => h("option", { value: b.name }, b.name))]);
    boardSel.value = st.board;
    if (boardSel.value !== st.board) { st.board = ""; boardSel.value = ""; }     // renamed or removed since: every board
    const pathIn = h("input.input.mono", { value: st.path, placeholder: "1028", style: "width:min(160px,100%)", oninput: () => { st.path = pathIn.value.trim(); } });
    const valuesIn = h("input.input", { value: st.values, style: "width:min(360px,100%)", oninput: () => { st.values = valuesIn.value; } });
    const from = h("input.input.num", { type: "number", style: "width:90px", placeholder: t("from") });
    const to = h("input.input.num", { type: "number", style: "width:90px", placeholder: t("to") });
    const step = h("input.input.num", { type: "number", style: "width:90px", placeholder: t("step") });
    const fill = h("button.btn.btn-sm", { type: "button", onclick: () => {
      const a = Number(from.value), b = Number(to.value), d = Math.abs(Number(step.value)) || 1, out = [];
      for (let v = a; a <= b ? v <= b + 1e-9 : v >= b - 1e-9; v += a <= b ? d : -d) { out.push(+v.toFixed(6)); if (out.length >= 200) break; }
      valuesIn.value = st.values = out.join(", ");
    } }, t("Fill in"));
    const scanBox = h("div.form-grid",
      ...field2(t("change"), targetSel), ...field2(t("on"), boardSel),
      ...field2(t("register"), pathIn, t("its address in hex (e.g. 1028: the input range, 0 = 2 Vpp, 1 = 0.5 Vpp); the values in hex; written last, as a WRITE_REGISTER")),
      ...field2(t("values"), valuesIn, t("separated by commas")),
      ...field2("", [from, to, step, fill], t("or from … to … in steps of …")),
      ...field2(t("runs per value"), num("runs_per_value", 1, 100, "90px")));
    const listBox = h("div.small.seq-list");
    const kindSeg = segmented([["repeat", t("repeat")], ["scan", t("scan")]], st.kind, (v) => { st.kind = v; showKind(); }, { label: t("kind") });
    const stopFail = h("input", { type: "checkbox", checked: st.stop_on_failure, onchange: () => { st.stop_on_failure = stopFail.checked; } });
    function showKind() {
      repeatBox.classList.toggle("hidden", st.kind !== "repeat");
      scanBox.classList.toggle("hidden", st.kind !== "scan");
      const pf = pathIn.closest(".seq-field");
      pf.classList.toggle("hidden", st.target !== "register");
      pf.previousElementSibling.classList.toggle("hidden", st.target !== "register");
      clear(listBox);
    }
    function spec() { return { ...st, values: st.values }; }
    const body = h("div.stack",
      app.state.settings.values.use_simulator ? simulatorWarning() : null,
      h("p.hint", { style: "margin:0" }, t("Runs of the configuration one after the other, each stopping at its run time; every run gets its own files and a note that names the step. The configuration being edited is not changed.")),
      h("div.row", kindSeg, h("span.label", t("each run")), num("duration_s", 1, 604800), h("span.text2", t("s"))),
      repeatBox, scanBox,
      h("label.row.nowrap", stopFail, t("stop the sequence when a run fails")),
      h("div.row", h("button.btn.btn-sm", { type: "button", onclick: async () => {
        try {
          const r = await post("/api/sequence/plan", spec());
          clear(listBox, h("b", t("{n} runs:", { n: r.labels.length })), h("ol", r.labels.slice(0, 50).map((l) => h("li", l))),
                r.labels.length > 50 ? h("div.hint", t("… and {n} more", { n: r.labels.length - 50 })) : null);
        } catch (err) { clear(listBox, h("span.warn-text", err.message)); }
      } }, icon("list"), t("Show the runs"))),
      listBox);
    showKind();
    const go = await dialog({ title: t("Run sequence"), body, wide: true,
                              actions: [{ label: t("Cancel"), value: false }, { label: t("Start the sequence"), kind: "primary", icon: "run",
                                          run: async () => { await post("/api/sequence/start", spec()); return true; } }] });
    store("seq.last", JSON.stringify(st));
    if (go) toast(t("The sequence started"), "ok");
  }

  function field2(label, control, hint) {           // a row of the sequence form: label | control, hint
    const cell = h("div.seq-field", Array.isArray(control) ? h("div.row", control) : control, hint ? h("div.hint", hint) : null);
    return [h("span.label", label), cell];
  }

  async function forceTrigger() {
    try {
      const r = await post("/api/run/control", { cmd: "swtrigger" });
      toast(r.ok ? t("Force trigger: {m}", { m: r.message }) : r.message, r.ok ? "ok" : "error");
    } catch (err) { fail(err); }
  }

  async function stopRun() {
    try { await post("/api/run/stop"); } catch (err) { fail(err); }
  }

  async function killRun() {
    if (!(await confirmDialog(t("Kill the DAQ program"), [t("End the DAQ program at once? The end of the data can be lost and the boards stay armed until the next run resets them.")],
                              t("Kill"), "danger"))) return;
    try { await post("/api/run/kill"); } catch (err) { fail(err); }
  }

  async function stopConverting() {
    try { await post("/api/root/cancel"); } catch (err) { fail(err); }
  }

  // ---- first draw, then updates ----
  setText(summary, configSummary(app));
  buildBoards();
  addLines(app.state.log.slice(-3000), true);
  showRoot();
  const timer = setInterval(showRun, 1000);
  let shape = boardList().map((b) => b.name).join(",");

  return {
    update(type, msg) {
      if (type === "run") {
        const now = boardList().map((b) => b.name).join(",");
        if (now !== shape) { shape = now; buildBoards(); } else showRun();
        showCheck();
      } else if (type === "log") addLines(msg.lines, false);
      else if (type === "log_reset") addLines([], true);
      else if (type === "boards") { showCheck(); showRun(); }     // a check going holds Start run and Sequence…
      else if (type === "sequence") { showRun(); showCheck(); }
      if (tab === "setup" && (type === "run" || type === "config" || type === "boards")) setup.render();
      if (type === "root" || type === "root_done") showRoot();
      else if (type === "config" || type === "settings") {
        setText(summary, configSummary(app));
        convert.input.checked = app.state.settings.values.convert_to_root;
        const now = boardList().map((b) => b.name).join(",");
        if (now !== shape) { shape = now; buildBoards(); }
      }
      waves.update(type, msg);
    },
    restyle() { plot.restyle({ xLabel: t("run time (s)"), yLabel: "MB/s" }); waves.restyle(); showRun(); },
    unmount() { clearInterval(timer); plot.destroy(); waves.unmount(); },
  };
}

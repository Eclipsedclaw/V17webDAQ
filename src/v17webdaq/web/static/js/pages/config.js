// Configuration page: everything a run does, for the run, the trigger setup and each board with its channels, in
// WaveDump's words (each board's settings are those of a WaveDump configuration file, which can be read in and written
// out). Operators edit (the server keeps the configuration of the next run, and every page sees the edits); viewers see
// the same form, read-only. Each board shows the exact CAENDigitizer calls it will get ("What this board gets"). The
// check list stays in view below the divider. Edits go to the server with the version they started from: when
// another operator (or Tune… during a run) changed it meanwhile, this page's changes are put onto theirs.
import { post, put } from "../api.js";
import { T, t } from "../i18n.js";
import { CONF_FILES, basename, chip, choosePath, clear, confirmDialog, dialog, fail, fmtBytes, fmtInt, fmtNum, h, icon, segmented,
         setText, splitter, store, toast, toggle } from "../ui.js";
import { ROLE_NAMES, SETUP_NAMES, sendToBoards, sequenceGoing, viewerNotice } from "./run.js";

const SETUP_TEXT = {
  wavedump: T("Each board as its own WaveDump settings say: its CHANNEL_TRIGGER (each channel's self-trigger, and whether it also goes out on TRG-OUT) and its EXTERNAL_TRIGGER (TRG-IN): what running WaveDump on each board would do. The cables are yours (ACQUISITION_AND_TRGOUT passes a trigger on)."),
  master: T("Cables: TRG-OUT of each board into TRG-IN of the next one, from the first board (the master). The master triggers on its own channels (their CHANNEL_TRIGGER and thresholds) and sends its triggers out on TRG-OUT; every other board records when the trigger arrives at its TRG-IN and passes it on. Every board records the same moments; the boards further down get the trigger a fixed few ns later."),
  external: T("A trigger pulse from outside: into TRG-IN of the first board and passed on TRG-OUT → TRG-IN from board to board (cabling: board to board), or into every TRG-IN through a fan-out. Every board records every trigger; the channels do not trigger."),
  software: T("Software triggers from the DAQ program, for pedestals and tests: to each board (no cables: each board records its own moments), or to the first board, which passes them on TRG-OUT → TRG-IN, so every board records the same moment."),
  logic_or: T("Cables: TRG-OUT of every board into a logic unit (for example a CAEN V976 making the OR), its outputs back into TRG-IN of every board, cables of the same length. Each board sends its channel triggers out (TRGOUT_ONLY) and records the common trigger."),
};
const CLOCK_NAMES = { independent: T("independent clocks"), chain: T("clock chain") };
const CLOCK_TEXT = {
  independent: T("Each board on its own internal 50 MHz oscillator (SW2 at INT, the PLL file ref50_pll_out0 of the runbook): their time tags run some ppm apart. Events of a common trigger are still matched, by their event counters and the times between them."),
  chain: T("CLK-OUT of each board into CLK-IN of the next one (CAEN A317 cable). The first board (the master) on its internal clock (SW2 INT, PLL file ref50_pll_out62_5), every other on CLK-IN (SW2 EXT, PLL file ref62_5_pll_out62_5: caen-toolbox dig1 pll, then power-cycle). The DAQ checks each board's clock source and PLL lock, sends the clock sync from the first board to the last (0x813C) and calibrates the ADCs."),
};
const START_NAMES = { software: T("one after another"), first_trigger: T("first TRG-IN pulse"), sin_chain: T("RUN on TRG-OUT → S-IN"), sin_fanout: T("S-IN gate") };
const START_TEXT = {
  software: T("Each board started by its own command, one after another, the master last (a trigger it passes on finds the others running). Their time tags start some milliseconds apart."),
  first_trigger: T("The other boards wait for the first pulse on their TRG-IN (0x8100 mode 10: that pulse is no trigger), which the master sends on TRG-OUT as soon as they are armed. Needs the TRG-OUT → TRG-IN cables; with an external fan-out every board starts on the first external pulse."),
  sin_chain: T("TRG-OUT of each board carries its RUN signal into S-IN of the next one (0x811C); those run while S-IN is high, so they start and stop with the master. TRG-OUT then carries no triggers: use an external fan-out into every TRG-IN, or software triggers to each board."),
  sin_fanout: T("One gate into S-IN of every board (a fan-out): the boards run while it is high. The DAQ arms them and waits for it; the run is the gate."),
};
const CABLING_NAMES = { chain: T("board to board"), fanout: T("fan-out") };      // "chain" is a board's role
const TARGET_NAMES = { each: T("each board"), first: T("the first board, passed on TRG-OUT → TRG-IN") };
const MODE_TEXT = { DISABLED: T("off"), ACQUISITION_ONLY: T("triggers the board"), ACQUISITION_AND_TRGOUT: T("triggers the board and goes out on TRG-OUT"),
                    TRGOUT_ONLY: T("only out on TRG-OUT") };
const EXT_TEXT = { DISABLED: T("TRG-IN not used"), ACQUISITION_ONLY: T("TRG-IN triggers the board"),
                   ACQUISITION_AND_TRGOUT: T("TRG-IN triggers the board and goes out on TRG-OUT") };
const LINK_TEXT = { USB: T("a V1718/V3718 bridge, or a desktop board's own USB"), PCI: T("optical link: A2818, A3818, A5818"),
                    USB_A4818: T("USB 3 to optical link: an A4818"), USB_V4718: T("USB 3: a V4718 bridge"), ETH_V4718: T("Ethernet: a V4718 bridge") };

// ---- this page's edits onto someone else's (a 409 conflict): what changed here since `base`, field by field ----
function clone(x) { return JSON.parse(JSON.stringify(x)); }

function same(a, b) {                       // deep equality of JSON values, whatever the order of the keys
  if (a === b) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null || Array.isArray(a) !== Array.isArray(b)) return false;
  const ka = Object.keys(a);
  return ka.length === Object.keys(b).length && ka.every((k) => Object.prototype.hasOwnProperty.call(b, k) && same(a[k], b[k]));
}

const plain = (x) => x !== null && typeof x === "object" && !Array.isArray(x);

function mergeInto(target, base, mine) {    // the fields of `mine` that differ from `base`, onto `target`
  for (const k of Object.keys(mine)) {
    const a = mine[k], b = base ? base[k] : undefined;
    if (same(a, b)) continue;
    if (plain(a) && plain(b) && plain(target[k])) mergeInto(target[k], b, a);
    else if (k === "channels" && Array.isArray(a) && Array.isArray(b) && Array.isArray(target[k])) {
      for (let c = 0; c < a.length && c < b.length && c < target[k].length; c++) {     // channels by index
        if (!same(a[c], b[c])) mergeInto(target[k][c], b[c], a[c]);
      }
    } else target[k] = clone(a);
  }
}

// boards by index and name; when boards were added or removed here: this page's list, with every board it did not
// change as the server has it now
function mergeBoards(target, base, mine) {
  if (mine.length === base.length) {
    mine.forEach((mb, i) => {
      const bb = base[i];
      if (same(mb, bb)) return;
      const tb = target[i] && target[i].name === bb.name ? target[i] : target.find((x) => x.name === bb.name);
      if (tb) mergeInto(tb, bb, mb);
    });
    return target;
  }
  return mine.map((mb) => {
    const bb = base.find((x) => x.name === mb.name), tb = target.find((x) => x.name === mb.name);
    return bb && tb && same(mb, bb) ? tb : clone(mb);
  });
}

function fmtNs(ns) {
  if (ns === null || ns === undefined || !Number.isFinite(ns)) return "—";
  if (ns < 1000) return `${fmtNum(ns, ns % 1 ? 1 : 0)} ns`;
  const [v, u] = ns < 1e6 ? [ns / 1e3, "µs"] : ns < 1e9 ? [ns / 1e6, "ms"] : [ns / 1e9, "s"];
  return `${Number(v.toPrecision(4))} ${u}`;
}

export function configPage(root, app) {
  const can = app.can("control");
  const page = h("div.page.fit");
  root.appendChild(page);
  const path = h("span.sub.mono.small.break"), dirty = h("span.row");
  page.appendChild(h("div.page-head", h("h1", t("Configuration")), path, dirty));
  const notice = viewerNotice(app, t("You are watching: the configuration is read-only. Operators edit it."));
  if (notice) page.appendChild(notice);
  const sendBtn = h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: sendBoards,
                                          title: t("Reset every board switched on and send it the configuration now, as at the start of a run, without taking data") },
                    icon("send"), t("Send to boards"));
  page.appendChild(h("div.toolbar",
    h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: newConfig }, icon("plus"), t("New")),
    h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: openFile }, icon("folder"), t("Open…")),
    h("button.btn.btn-sm.btn-primary", { type: "button", disabled: !can, onclick: () => save(null) }, icon("download"), t("Save")),
    h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: saveAs }, t("Save as…")),
    h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: reload }, icon("reset"), t("Reload from file")),
    h("span.sep"),
    sendBtn,
    h("span.spacer"), h("span.hint", t("Changes are kept on the server for the next run; Save writes them into a .json file."))));

  const form = h("div.stack", { style: "padding-right:4px" });
  const top = h("div", { style: "overflow:auto;flex:1 1 auto;min-height:0" }, form);
  const problemsBox = h("ul.problems");
  const checkCard = h("div.card.fill", h("div.card-head", h("h2.card-title", t("Check"))), h("div.card-body.scroll", problemsBox));
  page.appendChild(splitter(top, checkCard, { key: "config.check", vertical: true, initial: 0.78 }));

  let model = clone(app.state.config.config);    // what the form shows and edits
  let base = clone(model);                        // the server's copy the edits started from
  let version = app.state.config.version;         // its version
  let timer = null;                               // an edit waiting to go (400 ms after the last)
  let pendingRebuild = false;                     // an edit that changes the form: built again from the server's answer
  let inputs = {};

  // ---- the note ----
  let noteTimer = null;
  const noteInput = h("textarea.input.note-input", { rows: "3", maxlength: "4000", disabled: !can, "aria-label": t("Note"),
                      placeholder: can ? t("What these runs are about: the source and where it is, high voltage, cables, what is being tested…") : "",
                      oninput: () => { clearTimeout(noteTimer); noteTimer = setTimeout(() => sendNote().catch(notify), 600); } });
  noteInput.value = app.state.config.note || "";
  top.insertBefore(h("div.card", { style: "margin-bottom:12px" },
    h("div.card-head", h("h2.card-title", t("Note")),
      h("span.card-sub", t("Kept with the configuration (Save writes it into the file) and with every run: in its run folder, in the header of each data file, and next to it as NAME.json"))),
    h("div.card-body", noteInput)), form);

  // ---- sending edits ----
  // One write at a time (the configuration, then the note), each with the version it started from. A 409 conflict
  // (someone else changed it meanwhile): this page's changes since `base` onto the server's copy, sent once more; a
  // second conflict: the server's copy, and a toast. A refused or lost write keeps the edits and says so (a red
  // chip); they go with the next edit, or again after 5 s when the server did not answer.
  let pumping = null, wanted = false, noteWanted = false;   // the writes going; another one to follow
  let unsent = null, notified = null, retryTimer = null;    // why the edits are not on the server; the last toast
  let stale = false;                                        // a newer configuration came while edits were waiting
  let leaving = false;                                      // the page is being closed: the writes must outlive it

  function edited(rebuild = false) {
    pendingRebuild = pendingRebuild || rebuild;
    showInfo();
    clearTimeout(timer);
    timer = setTimeout(() => send().catch(notify), 400);
  }

  function notify(err) {                       // a write that failed by itself (not asked for by Save): told once
    const msg = err && err.message ? err.message : String(err);
    if (msg !== notified) { notified = msg; fail(err); }
  }

  function send() {                            // resolves when the edits made so far are on the server, else rejects
    clearTimeout(timer);
    timer = null;
    wanted = true;
    return pumpNow();
  }

  function sendNote() {
    clearTimeout(noteTimer);
    noteTimer = null;
    noteWanted = true;
    return pumpNow();
  }

  function pumpNow() {
    clearTimeout(retryTimer);
    if (!pumping) pumping = pump().finally(() => { pumping = null; });
    return pumping;
  }

  async function pump() {
    let failure = null;
    while (!failure && (wanted || noteWanted)) {
      if (wanted) { wanted = false; try { await putConfig(false); } catch (err) { failure = err; } }
      if (noteWanted) { noteWanted = false; try { await putNote(false); } catch (err) { failure = failure || err; } }
    }
    if (failure) throw failure;
  }

  function conflict(err) { return err && err.status === 409 && err.data && err.data.conflict && err.data.current; }

  async function putConfig(second) {
    const sent = clone(model), rebuild = pendingRebuild;
    pendingRebuild = false;
    const k = sent.boards.findIndex((b) => { const nc = b.n_channels ?? 0; return !Number.isInteger(nc) || nc < 0 || nc > 16; });
    if (k >= 0) {                              // the server would refuse the whole configuration (400)
      pendingRebuild = pendingRebuild || rebuild;
      const err = new Error(t("The number of channels must be a whole number from {lo} to {hi}", { lo: 0, hi: 16 }));
      setUnsent(err.message);
      throw err;
    }
    let P;
    try {
      P = await put("/api/config", { config: sent, base: version }, { keepalive: leaving });
    } catch (err) {
      if (conflict(err) && !second) {
        rebase(err.data.current);
        pendingRebuild = pendingRebuild || rebuild;
        return putConfig(true);
      }
      if (conflict(err)) {
        adopt(err.data.current);
        setUnsent(null);
        toast(t("Someone else changed the configuration at the same time: your edit could not be applied"), "error");
        throw err;
      }
      pendingRebuild = pendingRebuild || rebuild;
      failed(err);
      throw err;
    }
    setUnsent(null);
    took(P, sent, rebuild);
    return undefined;
  }

  async function putNote(second) {
    let c;
    try {
      c = await put("/api/note", { note: noteInput.value, base: version }, { keepalive: leaving });
    } catch (err) {
      if (conflict(err) && !second) {          // the configuration changed meanwhile: onto it, and the note again
        rebase(err.data.current);
        if (!same(model, base)) wanted = true;
        return putNote(true);
      }
      if (conflict(err)) {
        adopt(err.data.current);
        toast(t("Someone else changed the configuration at the same time: your edit could not be applied"), "error");
      } else failed(err);
      throw err;
    }
    newest(c);
    base = clone(c.config);                    // a note changes only the note (no one else wrote, or it was a 409)
    version = c.version;
    if (app.state.config.version <= version) stale = false;
    showHeader();
    return undefined;
  }

  function failed(err) {                       // not on the server: kept here, and sent again when it may work
    setUnsent(err.message || String(err));
    if (!err.status || err.status >= 500) retryTimer = setTimeout(() => { if (unsent) flush().catch(notify); }, 5000);
  }

  function setUnsent(why) {
    unsent = why;
    if (!why) notified = null;
    showHeader();
  }

  function newest(c) {                         // the server's copy c, unless a newer one came meanwhile
    if (!app.state.config || !(c.version < app.state.config.version)) app.state.config = c;
    return app.state.config;
  }

  // the server took `sent` and answered with its configuration P
  function took(P, sent, rebuild) {
    newest(P);
    base = clone(P.config);
    version = P.version;
    if (app.state.config.version <= version) stale = false;
    if (timer !== null || wanted || !same(model, sent)) {   // edits made while it went: they go next, the rebuild with them
      pendingRebuild = pendingRebuild || rebuild;
      showProblems(); showPlans(); showInfo(); showHeader();
      return;
    }
    if (stale && !typing()) { adopt(); return; }          // someone else's newer change came meanwhile
    if (rebuild || !same(P.config, sent)) adopt(P); else { showProblems(); showPlans(); showInfo(); showHeader(); }
  }

  // someone else changed the configuration since `base`: this page's changes since then onto the server's copy now
  function rebase(current) {
    const theirs = newest(current);
    const merged = clone(theirs.config);
    mergeInto(merged.run, base.run, model.run);
    mergeInto(merged.trigger, base.trigger, model.trigger);
    merged.boards = mergeBoards(merged.boards, base.boards, model.boards);
    model = merged;
    base = clone(theirs.config);
    version = theirs.version;
    stale = false;
    redraw();
  }

  // the edits and the note still waiting go now (Save, Send to boards, a reload, the page closing); rejects when the
  // server did not take them
  function flush(keepalive = false) {
    if (keepalive) leaving = true;
    if (timer) { clearTimeout(timer); timer = null; wanted = true; }
    if (noteTimer) { clearTimeout(noteTimer); noteTimer = null; noteWanted = true; }
    if (unsent) { wanted = wanted || !same(model, base); noteWanted = noteWanted || noteInput.value !== (app.state.config.note || ""); }
    if (!wanted && !noteWanted && !pumping) {
      if (unsent) setUnsent(null);             // the edits that did not go were undone meanwhile: nothing waits
      return Promise.resolve();
    }
    return pumpNow();
  }

  function idle() { return !timer && !pumping && !noteTimer && !unsent && same(model, base); }

  function typing() {
    const el = document.activeElement;
    return form.contains(el) && ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);
  }

  // ---- form helpers ----
  function field(label, control, hint) {
    return [h("span.label", label), h("div.row.nowrap", control), hint ? h("span.hint.hint-cell", hint) : null].filter(Boolean);
  }

  function number(get, set, where, { lo = 0, hi = 1e12, step = 1, width, float = false, rebuild = false } = {}) {
    const el = h("input.input.num", { type: "number", min: String(lo), max: String(hi), step: String(step), value: String(get() ?? ""),
                                      disabled: !can,
                                      oninput: () => { const v = Number(el.value); if (el.value !== "" && Number.isFinite(v)) { set(float ? v : Math.round(v)); edited(rebuild); } } });
    if (width) el.style.width = width;
    if (where) inputs[where] = el;
    return el;
  }

  function optional(get, set, where, placeholder, opts = {}) {     // a number that may be empty (CAEN's default)
    const el = h("input.input.num", { type: "number", value: get() === null || get() === undefined ? "" : String(get()), disabled: !can,
                                      placeholder, style: `width:${opts.width || "110px"}`,
                                      oninput: () => { const v = el.value === "" ? null : Number(el.value); if (v === null || Number.isFinite(v)) { set(v === null ? null : opts.float ? v : Math.round(v)); edited(); } } });
    if (where) inputs[where] = el;
    return el;
  }

  function text(get, set, where, width) {
    const el = h("input.input", { value: get(), disabled: !can, oninput: () => { set(el.value.trim()); edited(); } });
    if (width) el.style.width = width;
    if (where) inputs[where] = el;
    return el;
  }

  function select(options, get, set, where, rebuild = true) {
    const el = h("select.input", { disabled: !can, onchange: () => { set(el.value); edited(rebuild); if (rebuild) build(); } },
                 options.map(([v, label]) => h("option", { value: String(v), selected: String(v) === String(get()) }, label)));
    if (where) inputs[where] = el;
    return el;
  }

  // ---- the form ----
  function hexText(get, set, where, width = "130px") {          // a 32-bit number in hex (a VME base address)
    const el = h("input.input.mono", { value: `0x${(get() >>> 0).toString(16).toUpperCase().padStart(8, "0")}`, disabled: !can, spellcheck: "false",
                                      style: `width:${width}`, oninput: () => {
                                        const s = el.value.trim().replace(/^0x/i, "");
                                        const ok = /^[0-9a-f]{1,8}$/i.test(s);
                                        el.classList.toggle("invalid", !ok);
                                        if (ok) { set(parseInt(s, 16)); edited(); }
                                      } });
    if (where) inputs[where] = el;
    return el;
  }

  const ownTrigger = (place) => {               // the setup lets the board's own channels trigger it
    const s = model.trigger.setup;
    return place !== null && place !== undefined && (s === "wavedump" || s === "logic_or" || (s === "master" && place === 0));
  };

  function build() {
    inputs = {};
    const c = app.state.config, r = model.run, g = model.trigger;
    const n = model.boards.filter((b) => b.enabled).length;
    // the run
    const runGrid = h("div.form-grid");
    const clock = segmented(c.clocks.map((x) => [x, t(CLOCK_NAMES[x] || x)]), r.clock,
                            (v) => { r.clock = v; if (v === "chain" && r.start === "software") r.start = "first_trigger"; edited(true); build(); },
                            { disabled: !can, label: t("clocks") });
    inputs["run.clock"] = clock;
    const start = segmented(c.starts.map((x) => [x, t(START_NAMES[x] || x)]), r.start, (v) => { r.start = v; edited(true); build(); },
                            { disabled: !can, label: t("start") });
    inputs["run.start"] = start;
    const dataDir = text(() => r.data_dir, (v) => { r.data_dir = v; }, "run.data_dir", "min(520px, 100%)");
    const dataPick = h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: async () => {
      const p = await choosePath({ title: t("Data folder"), want: "folder", start: model.run.data_dir });
      if (!p) return;
      model.run.data_dir = p;                    // the model and the input of now: the form may have been built again meanwhile
      if (inputs["run.data_dir"]) inputs["run.data_dir"].value = p;
      edited();
    } }, icon("folder"), t("Choose…"));
    runGrid.append(
      ...field(t("clocks"), clock, t(CLOCK_TEXT[r.clock] || "")),
      ...field(t("start"), start, t(START_TEXT[r.start] || "")),
      ...field(t("run time"), [number(() => r.duration_s, (v) => { r.duration_s = v; }, "run.duration_s", { lo: 0, hi: 1e7, width: "110px" }), h("span.text2", t("s")), h("span.live", { id: "live-duration" })],
               t("0: until someone presses Stop")),
      ...field(t("events"), [number(() => r.max_events, (v) => { r.max_events = v; }, "run.max_events", { lo: 0, hi: 1e12, width: "130px" })],
               t("stop when the first board has this many events; 0: no limit")),
      ...field(t("keep the data"), toggle(t("write each board's stream to its .raw file"), r.write_raw, (on) => { r.write_raw = on; edited(); }, { disabled: !can }),
               t("Off: only the live view; nothing is kept")),
      ...field(t("WaveDump files"), toggle(t("each board's wave0.txt … after the run"), r.wavedump_files, (on) => { r.wavedump_files = on; edited(); }, { disabled: !can }),
               t("WaveDump's own output files of each board, made from its data after the run, in RUN_BOARD_wavedump/ beside them: ASCII or BINARY, with or without the header, as each board's OUTPUT_FILE_FORMAT and OUTPUT_FILE_HEADER say (below)")),
      ...field(t("data folder"), [dataDir, dataPick], t("RUN_BOARD.raw for each board, e.g. run00012_b426.raw (the run number is one more than the highest run in this folder); a NAME.json next to each, NAME.root after the conversion")),
      ...field(t("file size"), [number(() => r.file_mb, (v) => { r.file_mb = v; }, "run.file_mb", { lo: 16, hi: 1 << 20, width: "110px" }), h("span.text2", "MB")],
               t("a new file (_001.raw, _002.raw, …) when a file reaches this size")),
      ...field(t("48-bit time tag"), toggle(t("the extended trigger time tag"), r.extended_ttt, (on) => { r.extended_ttt = on; edited(); }, { disabled: !can }),
               t("0x811C bits 22-21 = 10: the time tag has 48 bits (625 hours) instead of 31 (17 s, then it starts again); its upper 16 bits take the PATTERN field of the events")),
      ...field(t("housekeeping"), [h("span.text2", t("every")), number(() => r.hk_s, (v) => { r.hk_s = v; }, "run.hk_s", { lo: 1, hi: 3600, step: 1, float: true, width: "90px" }), h("span.text2", t("s"))],
               t("each board's ADC temperatures, status registers (PLL, clock source, memory full, over temperature) and events in its memory, into RUN_BOARD_hk.csv beside its data; Tools: Board housekeeping")),
      ...field(t("temperature warning"), [number(() => r.temp_warn_c, (v) => { r.temp_warn_c = v; }, "run.temp_warn_c", { lo: 0, hi: 127, step: 1, float: true, width: "90px" }), h("span.text2", "°C")],
               t("a warning when an ADC reaches this; 0: none. At 70 °C a 725/730 switches its channels off and stops (its temperature protection)")),
      ...field(t("sync window"), [number(() => r.sync_window_ns, (v) => { r.sync_window_ns = v; }, "run.sync_window_ns", { lo: 8, hi: 1e9, step: 8, width: "110px" }), h("span.text2", "ns")],
               t("two boards' events of one trigger agree within this time (the sync check and the event building)")),
      ...field(t("PLL lock wait"), [number(() => r.pll_timeout_s, (v) => { r.pll_timeout_s = v; }, "run.pll_timeout_s", { lo: 0.1, hi: 30, step: 0.1, float: true, width: "90px" }), h("span.text2", t("s"))],
               t("how long each board's PLL may take to show its lock (0x8104 bit 7) before the run, after the Reset and after the clock sync; the run stops only if it is still not locked then")));
    const runCard = h("div.card", h("div.card-head", h("h2.card-title", t("Run"))), h("div.card-body", runGrid));

    // the trigger
    const tg = h("div.form-grid");
    const setupSeg = segmented(c.setups.map((s) => [s, t(SETUP_NAMES[s] || s)]), g.setup, (v) => { g.setup = v; edited(true); build(); },
                               { disabled: !can, label: t("trigger setup") });
    inputs["trigger.setup"] = setupSeg;
    tg.append(...field(t("trigger setup"), setupSeg), h("span"), h("span.hint.hint-cell.explain-line", t(SETUP_TEXT[g.setup] || "")));
    if (g.setup === "external") {
      const cab = segmented((c.external_cablings || ["chain", "fanout"]).map((x) => [x, t(CABLING_NAMES[x] || x)]), g.external_cabling,
                            (v) => { g.external_cabling = v; edited(true); build(); }, { disabled: !can, label: t("cabling") });
      inputs["trigger.external_cabling"] = cab;
      tg.append(...field(t("cabling"), cab, t("board to board: the pulse into the first board's TRG-IN, each TRG-OUT into the next TRG-IN; fan-out: the pulse into every TRG-IN, cables of the same length")));
    }
    tg.append(...field(t("software triggers"), [number(() => g.software_rate_hz, (v) => { g.software_rate_hz = v; }, "trigger.software_rate_hz", { lo: 0, hi: 1000, step: 0.1, float: true, width: "100px" }), h("span.text2", t("per second"))],
                       g.setup === "software" ? t("sent by the DAQ program during the run (at most 1000 per second)")
                                              : t("also during the run, like WaveDump's continuous software trigger (T); 0: none. They go where a Force trigger goes")));
    if (g.setup === "software") {
      tg.append(...field(t("sent to"), segmented((c.software_targets_choices || ["each", "first"]).map((k) => [k, t(TARGET_NAMES[k] || k)]), g.software_target,
                                                 (v) => { g.software_target = v; edited(true); build(); }, { disabled: !can, label: t("sent to") }),
                         t("each board: no cables, every board records its own moments (pedestals); the first board: it passes them on TRG-OUT → TRG-IN, so every board records the same moment")));
    }
    const ft = (c.force_targets || []).map((k) => (c.plans[k] || {}).name).filter(Boolean);
    tg.append(...field(t("Force trigger"), h("span.text2", ft.length ? t("goes to {boards}", { boards: ft.join(", ") }) : t("not in this setup: the trigger comes from outside")),
                       t("a software trigger from the Run page during a run")));
    const trigCard = h("div.card", h("div.card-head", h("h2.card-title", t("Trigger"))), h("div.card-body", tg));

    // the boards
    const boardsBox = h("div.cfg-boards");
    model.boards.forEach((b, i) => boardsBox.appendChild(boardEditor(b, i)));
    const boardsCard = h("div.card",
      h("div.card-head", h("h2.card-title", t("Boards")),
        h("span.card-sub", n > 1 ? t("In the order of their cables: the first board switched on is the master.") : t("Each board on the bridge by its VME base address.")),
        h("span.spacer"),
        h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: adoptChecked, title: t("Each board's model and number of channels as the last Check boards read them") },
          icon("check"), t("Use what the boards said")),
        h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: sameWindow, title: t("The same record length in time and the same POST_TRIGGER on every board (a 725 samples every 4 ns, a 730 every 2 ns)") },
          icon("sliders"), t("Same window on all…")),
        h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: setAllThresholds, title: t("One TRIGGER_THRESHOLD for every channel of every board") },
          icon("sliders"), t("Set all thresholds…")),
        h("button.btn.btn-sm", { type: "button", disabled: !can || model.boards.length >= c.max_boards, onclick: () => importWaveDump(null),
                                 title: t("A board from a WaveDump configuration file (its OPEN line gives the address)") }, icon("file"), t("Import WaveDump file…")),
        h("button.btn.btn-sm", { type: "button", disabled: !can || model.boards.length >= c.max_boards, onclick: addBoard }, icon("plus"), t("Add board"))),
      h("div.card-body", boardsBox));
    clear(form, runCard, trigCard, boardsCard);
    showInfo();
    showProblems();
    showPlans();
    showHeader();
  }

  function addressFields(b, i) {
    const c = app.state.config;
    const links = (c.links || ["USB"]).map((x) => [x, `${x} · ${t(LINK_TEXT[x] || "")}`]);
    const out = [...field(t("link"), select(links, () => b.link, (v) => { b.link = v; }, `boards[${i}].link`),
                          t("OPEN in WaveDump: how the computer reaches the board"))];
    if (b.link === "ETH_V4718") {
      out.push(...field(t("host"), text(() => b.host, (v) => { b.host = v; }, `boards[${i}].host`, "200px"), t("the V4718's host name or IP address (192.168.1.254 by default)")));
    } else if (b.link === "USB_A4818" || b.link === "USB_V4718") {
      out.push(...field("PID", number(() => b.pid, (v) => { b.pid = v; }, `boards[${i}].pid`, { lo: 0, hi: 1e9, width: "120px" }), t("the product ID on its label")));
    } else {
      out.push(...field(t("link number"), number(() => b.link_num, (v) => { b.link_num = v; }, `boards[${i}].link_num`, { lo: 0, hi: 255, width: "80px" }),
                        b.link === "USB" ? t("which V1718 (or USB board): 0 for the first; every board of one crate has the same") : t("which optical link of the card")));
    }
    if (b.link !== "USB") {
      out.push(...field(t("CONET node"), number(() => b.node, (v) => { b.node = v; }, `boards[${i}].node`, { lo: 0, hi: 7, width: "80px" }), t("the place in the optical daisy chain: 0 for the first")));
    }
    out.push(...field(t("VME base address"), hexText(() => b.vme_base, (v) => { b.vme_base = v; }, `boards[${i}].vme_base`),
                      t("the 4 hex digits of the board's rotary switches, then 0000 (dials 3210 → 0x32100000; the runbook, step 1); 0 for a desktop or NIM board on its own link")));
    return out;
  }

  function boardEditor(b, i) {
    const c = app.state.config;
    const info = c.boards[i] || {};
    const n = model.boards.length;
    const plan = planFor(i);
    const move = (d) => { const j = i + d; [model.boards[i], model.boards[j]] = [model.boards[j], model.boards[i]]; reordered(); };
    const role = b.enabled && plan ? plan.role : null;
    const head = h("div.row.cfg-board-head",          // wraps on a narrow screen: the buttons stay in the card
      h("span.board-name", b.name || "?"),
      role ? chip(t(ROLE_NAMES[role] || role), role === "master" ? "accent" : "") : chip(t("switched off")),
      h("span.hint", b.model), h("span.hint.mono", info.address || ""),
      h("span.spacer"),
      toggle(t("in the run"), b.enabled, (on) => { b.enabled = on; reordered(); }, { disabled: !can }),
      h("button.btn.btn-sm", { type: "button", disabled: !can, title: t("Read a WaveDump configuration file into this board: its settings replace these, the ones it lacks stay"),
                               onclick: () => importWaveDump(b.name) }, icon("file"), t("Import…")),
      h("button.btn.btn-sm", { type: "button", title: t("This board as a WaveDump configuration file, to run it with wavedump by hand"),
                               onclick: () => exportWaveDump(b.name) }, icon("download"), t("Export")),
      h("button.btn.btn-sm.btn-icon", { type: "button", disabled: !can || i === 0, title: t("Move up (the first board is the master)"),
                                        "aria-label": t("Move up (the first board is the master)"), onclick: () => move(-1) }, icon("up")),
      h("button.btn.btn-sm.btn-icon", { type: "button", disabled: !can || i === n - 1, title: t("Move down"), "aria-label": t("Move down"), onclick: () => move(1) }, icon("down")),
      h("button.btn.btn-sm.btn-icon", { type: "button", disabled: !can || n >= c.max_boards, title: t("Copy this board"), "aria-label": t("Copy this board"),
                                        onclick: () => copyBoard(i) }, icon("copy")),
      h("button.btn.btn-sm.btn-icon", { type: "button", disabled: !can || n < 2, title: t("Remove this board"), "aria-label": t("Remove this board"),
                                        onclick: () => { model.boards.splice(i, 1); reordered(); } }, icon("trash")));
    const grid = h("div.form-grid.board-grid");
    const choices = c.model_choices.includes(b.model) ? c.model_choices : [b.model, ...c.model_choices];
    const fam = (c.models || []).find((m) => b.model.includes(m.family));
    const trig = (plan && plan.trigger) || {};
    const extNote = trig.external && trig.external !== b.external_trigger
      ? t("in this trigger setup it gets {mode}", { mode: trig.external }) : t(EXT_TEXT[b.external_trigger] || "");
    grid.append(
      ...field(t("name"), text(() => b.name, (v) => { b.name = v; }, `boards[${i}].name`, "120px"), t("in file names and on the page: letters, digits, _ . -")),
      ...addressFields(b, i),
      ...field(t("model"), select(choices.map((m) => [m, m]), () => b.model, (v) => { b.model = v; b.n_channels = 0; }, `boards[${i}].model`),
               fam ? `${t(fam.text)} · ${fmtNum(fam.sample_ns, 0)} ns ${t("per sample")}` : ""),
      ...field(t("channels"), channelCount(b, i, info), t("its inputs, as Check boards reads them: 16 on a VME board, 8 on a desktop or NIM one")),
      ...field("RECORD_LENGTH", [number(() => b.record_length, (v) => { b.record_length = v; }, `boards[${i}].record_length`, { lo: 10, hi: 655350, step: 10, width: "120px" }),
                                 h("span.text2", t("samples")), h("span.live", { id: `live-rec-${i}` })],
               t("the samples of each event (a multiple of 10)")),
      ...field("POST_TRIGGER", [number(() => b.post_trigger, (v) => { b.post_trigger = v; }, `boards[${i}].post_trigger`, { lo: 0, hi: 100, width: "80px" }),
                                h("span.text2", "%"), h("span.live", { id: `live-post-${i}` })],
               t("the part of the record after the trigger")),
      ...field("EXTERNAL_TRIGGER", select(c.external_modes.map((x) => [x, x]), () => b.external_trigger, (v) => { b.external_trigger = v; }, `boards[${i}].external_trigger`), extNote),
      ...field("FPIO_LEVEL", segmented(c.io_levels.map((x) => [x, x]), b.fpio_level, (v) => { b.fpio_level = v; edited(); }, { disabled: !can, label: "FPIO_LEVEL" }),
               t("NIM or TTL on TRG-IN, TRG-OUT and S-IN")),
      ...field("TEST_PATTERN", toggle(t("a triangular wave instead of the ADC data"), b.test_pattern, (on) => { b.test_pattern = on; edited(); }, { disabled: !can }), ""),
      ...(info.s_version ? [] : field(t("ADC calibration"), toggle(t("at the run start"), b.startup_calibration, (on) => { b.startup_calibration = on; edited(); }, { disabled: !can }),
                                      t("as WaveDump at its start (SKIP_STARTUP_CALIBRATION NO); with the clock chain always, after the clock sync"))),
      ...field("MAX_NUM_EVENTS_BLT", number(() => b.max_events_blt, (v) => { b.max_events_blt = v; }, `boards[${i}].max_events_blt`, { lo: 1, hi: 1023, width: "90px" }),
               t("events per block transfer")),
      ...field(t("WaveDump files"), [segmented(c.output_formats.map((x) => [x, x]), b.output_format, (v) => { b.output_format = v; edited(); }, { disabled: !can, label: "OUTPUT_FILE_FORMAT" }),
                                    toggle("OUTPUT_FILE_HEADER", b.output_header, (on) => { b.output_header = on; edited(); }, { disabled: !can })],
               t("OUTPUT_FILE_FORMAT and OUTPUT_FILE_HEADER of its WaveDump files after the run (Run: WaveDump files)")),
      ...field(t("run delay"), [optional(() => b.run_delay, (v) => { b.run_delay = v; }, `boards[${i}].run_delay`, String(trig.run_delay ?? 0), { width: "80px" }),
                               h("span.text2", t("steps of {ns} ns", { ns: fmtNum(info.run_delay_step_ns || 32, 0) }))],
               t("0x8170: how long the board waits after its start signal; empty: one step per board after it in a chained start (first_trigger, sin_chain), else 0. Tune it with the sync check")));
    return h("div.cfg-board", { dataset: { board: String(i) } }, head, grid, triggerEditor(b, i, info), channelEditor(b, i, info),
             registerEditor(b, i), planBox(b, i));
  }

  // a board's number of channels: sent when it is complete (Enter, or leaving the field), from 0 (the model's usual
  // number) to 16; fewer channels than now asks first, since the settings of the others go with them
  function channelCount(b, i, info) {
    const el = h("input.input.num", { type: "number", min: "0", max: "16", step: "1", disabled: !can, style: "width:90px",
                                      value: String(b.n_channels || info.channels || 0), onchange: () => changeCount(b, i, info, el) });
    inputs[`boards[${i}].n_channels`] = el;
    return el;
  }

  async function changeCount(b, i, info, el) {
    const v = Number(el.value), now = b.channels.length;
    const back = () => { el.value = String(b.n_channels || info.channels || now); };
    if (el.value.trim() === "" || !Number.isInteger(v) || v < 0 || v > 16) {
      toast(t("The number of channels must be a whole number from {lo} to {hi}", { lo: 0, hi: 16 }), "error");
      back();
      return;
    }
    const n = v || info.usual_channels || now;
    if (n < now && !(await confirmDialog(t("Fewer channels"), [t("Channels {a}–{b} of {name} will be removed, with their settings.", { a: n, b: now - 1, name: b.name })],
                                         t("Remove"), "danger"))) { back(); return; }
    b.n_channels = v;
    edited(true);
  }

  function reordered() {
    edited(true);
    build();
  }

  // what board i gets: its plan by name, else by its place in the run (a board renamed and not yet sent)
  function planFor(i) {
    const c = app.state.config, plans = c.plans || [], b = model.boards[i];
    const named = b && plans.find((p) => p.name === b.name);
    if (named) return named;
    const place = (c.boards[i] || {}).place;
    return b && b.enabled && place !== null && place !== undefined ? plans[place] || null : null;
  }

  // the board's own trigger, as WaveDump's CHANNEL_TRIGGER: the channels that trigger it (click them on or off; on
  // gets the mode chosen) and every channel's TRIGGER_THRESHOLD. The Channels table below edits the same values: after
  // an edit in either, the other shows it (data-mode, data-thr). skip: the input being typed in
  function syncChannel(i, k, skip = null) {
    const x = model.boards[i] && model.boards[i].channels[k];
    if (!x) return;
    form.querySelectorAll(`[data-mode="${i}:${k}"]`).forEach((el) => {
      if (el.tagName === "SELECT") { if (el !== skip) el.value = x.trigger; return; }
      const on = x.trigger !== "DISABLED";
      el.classList.toggle("on", on);
      el.setAttribute("aria-pressed", on ? "true" : "false");
      el.classList.toggle("dim", !x.enabled);
      el.title = `ch${k}: ${x.trigger}` + (!x.enabled ? ` · ${t("not read out, so it does not trigger")}` : "");
    });
    form.querySelectorAll(`[data-thr="${i}:${k}"]`).forEach((el) => { if (el !== skip) el.value = String(x.threshold); });
    showSummaries(i);
  }

  function syncBoard(i) { model.boards[i].channels.forEach((_, k) => syncChannel(i, k)); }

  function showSummaries(i) {
    const b = model.boards[i], [read, trig] = chanSummary(i);
    const sum = form.querySelector(`[data-trig-summary="${i}"]`);
    if (sum) setText(sum, trigSummary(b));
    const on = form.querySelector(`[data-ch-summary="${i}"]`), trg = form.querySelector(`[data-ch-trigger="${i}"]`);
    if (on) setText(on, read);
    if (trg) setText(trg, trig);
  }

  function chanSummary(i) {                  // the Channels section's title: how many are read out, and trigger
    const b = model.boards[i];
    const own = ownTrigger((app.state.config.boards[i] || {}).place);
    return [t("Channels: {on} of {n} read out", { on: b.channels.filter((x) => x.enabled).length, n: b.channels.length }),
            own ? ` · ${t("{k} trigger it", { k: b.channels.filter((x) => x.enabled && x.trigger !== "DISABLED").length })}` : ""];
  }

  function trigSummary(b) {
    const on = b.channels.filter((x) => x.trigger !== "DISABLED" && x.enabled);
    const thr = on.map((x) => x.threshold);
    const range = !thr.length ? t("no channel triggers") : Math.min(...thr) === Math.max(...thr)
      ? t("TRIGGER_THRESHOLD {t}", { t: thr[0] }) : t("TRIGGER_THRESHOLD {a} to {b}", { a: Math.min(...thr), b: Math.max(...thr) });
    return t("{k} of {n} channels trigger", { k: on.length, n: b.channels.length }) + ` · ${range}`;
  }

  let modeOn = "ACQUISITION_ONLY";               // what a channel clicked on gets
  function triggerEditor(b, i, info) {
    const plan = planFor(i), place = info.place;
    if (!ownTrigger(place)) {
      const why = !b.enabled ? t("this board is not in the run") : model.trigger.setup === "master"
        ? t("it takes the master's trigger on TRG-IN") : model.trigger.setup === "software"
          ? t("it takes software triggers") : t("it takes its trigger on TRG-IN");
      return h("div.cfg-trig-note.hint", icon("info"),
               t("Trigger: {why}, so its CHANNEL_TRIGGER settings are not used in this setup (they are kept, for the setup \"each board as its WaveDump settings say\")", { why }));
    }
    const ch = b.channels;
    const box = h("details.cfg-trig", { ontoggle: () => store(`config.trig.${i}`, box.open ? null : "0") },
      h("summary", icon("zoom"), t("Trigger"), h("span.hint", { dataset: { trigSummary: String(i) } }, trigSummary(b))));
    box.open = store(`config.trig.${i}`) !== "0";
    const all = (fn) => { ch.forEach((x, c) => fn(x, c)); edited(true); syncBoard(i); };
    const btn = (label, title, fn) => h("button.btn.btn-sm", { type: "button", disabled: !can, title, onclick: () => all(fn) }, label);
    const modes = (app.state.config.trigger_modes || []).filter((m) => m !== "DISABLED");
    const modeSel = h("select.input", { disabled: !can, "aria-label": t("a channel switched on gets"), onchange: () => { modeOn = modeSel.value; } },
                      modes.map((m) => h("option", { value: m, selected: m === modeOn }, `${m} · ${t(MODE_TEXT[m] || "")}`)));
    const maskGrid = h("div.chan-grid", { role: "group", "aria-label": t("channels that trigger the board") }, ch.map((x, c) => {
      const b2 = h("button.chan", { type: "button", disabled: !can, "aria-pressed": x.trigger !== "DISABLED" ? "true" : "false",
                                    dataset: { mode: `${i}:${c}` }, title: `ch${c}: ${x.trigger}`,
                                    onclick: () => { x.trigger = x.trigger === "DISABLED" ? modeOn : "DISABLED"; edited(true); syncChannel(i, c); } }, String(c));
      if (x.trigger !== "DISABLED") b2.classList.add("on");
      if (!x.enabled) b2.classList.add("dim");
      return b2;
    }));
    maskGrid.style.setProperty("--cols", Math.min(16, ch.length));
    const first = ch.find((x) => x.trigger !== "DISABLED") || ch[0];
    const sameThr = h("input.input.num", { type: "number", min: "0", max: "16383", disabled: !can, style: "width:90px",
                                           value: String(first ? first.threshold : 100), "aria-label": t("same threshold for all") });
    const thrGrid = h("div.thr-grid", ch.map((x, c) => {
      const el = h("input.input.num", { type: "number", min: "0", max: "16383", value: String(x.threshold), disabled: !can,
                                        "aria-label": t("threshold of ch{c}", { c }), dataset: { thr: `${i}:${c}` },
                                        oninput: () => { const v = Math.round(Number(el.value)); if (el.value !== "" && v >= 0 && v <= 16383) {
                                          x.threshold = v; edited(); syncChannel(i, c, el); } } });
      return h("label.thr-cell", h("span.small", `ch${c}`), el);
    }));
    const eff = plan && plan.trigger && plan.trigger.channels;
    const changed = eff && eff.some((m, c) => m !== ch[c].trigger);
    box.append(h("div.stack.cfg-trig-body",
      h("div.row.wrap", h("b.small", "CHANNEL_TRIGGER"),
        h("span.hint", t("the channels whose pulses make the board trigger; a 725/730 makes one trigger request per couple of channels (0-1, 2-3, …): as in WaveDump, a couple takes its even channel's mode, or its odd one's when the even one is off")),
        h("span.spacer"), h("span.label", t("a channel switched on gets")), modeSel,
        btn(t("Select all"), t("Every channel triggers the board"), (x) => { x.trigger = modeOn; }),
        btn(t("None"), t("No channel triggers the board"), (x) => { x.trigger = "DISABLED"; }),
        btn(t("Read out only"), t("The channels that are read out"), (x) => { x.trigger = x.enabled ? (x.trigger !== "DISABLED" ? x.trigger : modeOn) : "DISABLED"; })),
      maskGrid,
      changed ? h("p.hint", { style: "margin:0" }, icon("info"), t("In this trigger setup the board gets {modes}", { modes: [...new Set(eff)].join(", ") })) : null,
      h("div.row.wrap", h("b.small", "TRIGGER_THRESHOLD"),
        h("span.hint", t("with BASELINE_LEVEL: counts from the channel's measured baseline, in the pulse's direction (WaveDump's relative threshold); with DC_OFFSET: the ADC level itself")),
        h("span.spacer"), h("span.label", t("same for all")), sameThr,
        h("button.btn.btn-sm", { type: "button", disabled: !can, onclick: () => {
          const v = Math.round(Number(sameThr.value));          // an emptied field is not 0
          if (sameThr.value.trim() === "" || !(v >= 0 && v <= 16383)) {
            toast(t("The threshold must be a whole number from {lo} to {hi}", { lo: 0, hi: 16383 }), "error");
            return;
          }
          all((x) => { x.threshold = v; });
        } }, t("Set"))),
      thrGrid));
    return box;
  }

  function channelEditor(b, i, info) {
    const c = app.state.config;
    const chs = b.channels;
    const box = h("details.cfg-channels", { ontoggle: () => store(`config.channels.${i}`, box.open ? "1" : null) },
      h("summary", icon("grid"), h("span", { dataset: { chSummary: String(i) } }, chanSummary(i)[0]),
        h("span.hint", { dataset: { chTrigger: String(i) } }, chanSummary(i)[1])));
    box.open = store(`config.channels.${i}`) === "1";
    // set all: each field starts as the channels are (a box half ticked, a field empty, when they differ); only the
    // fields changed here go to every channel, never an empty one
    const touched = new Set();
    const one = (key) => (chs.length && chs.every((x) => x[key] === chs[0][key]) ? String(chs[0][key]) : "");
    const touch = (key) => () => { touched.add(key); apply.disabled = !can; };
    const allOn = h("input", { type: "checkbox", checked: chs.length > 0 && chs.every((x) => x.enabled), disabled: !can, "aria-label": t("read out"), onchange: touch("enabled") });
    allOn.indeterminate = chs.some((x) => x.enabled) && !chs.every((x) => x.enabled);
    const opts = (list, cur) => [["", "—"], ...list.map((x) => [x, x])].map(([v, l]) => h("option", { value: v, selected: v === cur }, l));
    const allMode = h("select.input", { disabled: !can, "aria-label": t("baseline"), onchange: touch("baseline") },
                      opts(["level", "offset"], one("baseline")));
    const allLevel = h("input.input.num", { type: "number", min: "0", max: "100", step: "1", value: one("baseline_level"), disabled: !can, style: "width:70px",
                                            "aria-label": "BASELINE_LEVEL", oninput: touch("baseline_level") });
    const allDc = h("input.input.num", { type: "number", min: "-50", max: "50", step: "1", value: one("dc_offset"), disabled: !can, style: "width:70px",
                                         "aria-label": "DC_OFFSET", oninput: touch("dc_offset") });
    const allThr = h("input.input.num", { type: "number", min: "0", max: "16383", value: one("threshold"), disabled: !can, style: "width:80px",
                                          "aria-label": "TRIGGER_THRESHOLD", oninput: touch("threshold") });
    const allTrig = h("select.input", { disabled: !can, "aria-label": "CHANNEL_TRIGGER", onchange: touch("trigger") }, opts(c.trigger_modes || [], one("trigger")));
    const allPol = h("select.input", { disabled: !can, "aria-label": "PULSE_POLARITY", onchange: touch("polarity") }, opts(c.polarities || [], one("polarity")));
    const apply = h("button.btn.btn-sm", { type: "button", disabled: true, onclick: () => {
      const lv = Number(allLevel.value), dc = Number(allDc.value), thr = Math.round(Number(allThr.value));
      if (touched.has("baseline_level") && (allLevel.value.trim() === "" || !(lv >= 0 && lv <= 100))) { toast(t("BASELINE_LEVEL is from 0 to 100 %"), "error"); return; }
      if (touched.has("dc_offset") && (allDc.value.trim() === "" || !(dc >= -50 && dc <= 50))) { toast(t("DC_OFFSET is from -50 to 50 %"), "error"); return; }
      if (touched.has("threshold") && (allThr.value.trim() === "" || !(thr >= 0 && thr <= 16383))) {
        toast(t("The threshold must be a whole number from {lo} to {hi}", { lo: 0, hi: 16383 }), "error"); return;
      }
      for (const ch of chs) {
        if (touched.has("enabled")) ch.enabled = allOn.checked;
        if (touched.has("baseline") && allMode.value) ch.baseline = allMode.value;
        if (touched.has("baseline_level")) ch.baseline_level = lv;
        if (touched.has("dc_offset")) ch.dc_offset = dc;
        if (touched.has("threshold")) ch.threshold = thr;
        if (touched.has("trigger") && allTrig.value) ch.trigger = allTrig.value;
        if (touched.has("polarity") && allPol.value) ch.polarity = allPol.value;
      }
      edited(true);
      build();
    } }, t("Apply to all channels"));
    box.appendChild(h("div.row.all-row", h("span.label", t("all channels:")), h("label.row.nowrap", allOn, t("read out")),
                      allMode, h("span.label", "BASELINE_LEVEL"), allLevel, h("span.label", "DC_OFFSET"), allDc,
                      h("span.label", t("threshold")), allThr, allTrig, allPol, apply));
    const eff = (planFor(i) || {}).trigger || {};
    const head = h("tr", h("th", t("ch")), h("th", "ENABLE_INPUT"),
                   h("th", { title: t("BASELINE_LEVEL: the baseline at this % of the full scale from the pulse's side (the run moves the DC offset until it is there; the threshold counts from it). DC_OFFSET: the input range shifted by this % (-50 to 50), the threshold an ADC level") }, t("baseline")),
                   h("th", { title: t("BASELINE_LEVEL in % (0-100), or DC_OFFSET in % (-50 to 50)") }, "%"),
                   h("th", { title: t("TRIGGER_THRESHOLD: counts from the baseline (BASELINE_LEVEL), or an ADC level (DC_OFFSET)") }, "TRIGGER_THRESHOLD"),
                   h("th", "CHANNEL_TRIGGER"), h("th", "PULSE_POLARITY"),
                   h("th", { title: t("Where the baseline should be, in ADC counts (0-16383); the run measures it") }, t("baseline ≈")),
                   h("th", { title: t("The CHANNEL_TRIGGER this board gets in the run's trigger setup") }, t("in this setup")));
    const rows = chs.map((ch, k) => {
      const w = `boards[${i}].channels[${k}]`;
      const enabled = h("input", { type: "checkbox", checked: ch.enabled, disabled: !can, "aria-label": `ENABLE_INPUT ch${k}`,
                                   onchange: () => { ch.enabled = enabled.checked; edited(true); syncChannel(i, k); } });
      const pct = ch.baseline === "level"
        ? number(() => ch.baseline_level, (v) => { ch.baseline_level = v; }, `${w}.baseline_level`, { lo: 0, hi: 100, step: 1, float: true, width: "70px", rebuild: true })
        : number(() => ch.dc_offset, (v) => { ch.dc_offset = v; }, `${w}.dc_offset`, { lo: -50, hi: 50, step: 1, float: true, width: "70px", rebuild: true });
      const thr = number(() => ch.threshold, (v) => { ch.threshold = v; }, `${w}.threshold`, { lo: 0, hi: 16383, width: "80px" });
      thr.dataset.thr = `${i}:${k}`;
      thr.addEventListener("input", () => syncChannel(i, k, thr));
      const trig = select((c.trigger_modes || []).map((x) => [x, x]), () => ch.trigger, (v) => { ch.trigger = v; }, `${w}.trigger`, true);
      trig.dataset.mode = `${i}:${k}`;
      const expect = (info.expected_baselines || [])[k];
      const got = eff.channels ? eff.channels[k] : null;
      return h("tr", h("th.rowh", String(k)), h("td", enabled),
               h("td", select([["level", "BASELINE_LEVEL"], ["offset", "DC_OFFSET"]], () => ch.baseline, (v) => { ch.baseline = v; }, `${w}.baseline`, true)),
               h("td", pct), h("td", thr), h("td", trig),
               h("td", select((c.polarities || []).map((x) => [x, x]), () => ch.polarity, (v) => { ch.polarity = v; }, `${w}.polarity`, true)),
               h("td.n.text2", expect === null || expect === undefined ? "—" : fmtInt(expect)),
               h("td.small.text2", got && got !== ch.trigger ? got : got ? "=" : "—"));
    });
    box.appendChild(h("div.table-wrap.ch-wrap", h("table.ch-table.ch-list", h("thead", head), h("tbody", rows))));
    return box;
  }

  // WRITE_REGISTER: one per line, ADDRESS DATA [MASK] in hex (WaveDump's syntax, the word itself optional), written
  // last; a line that is not one marks the field and nothing is sent until it is fixed
  function registerEditor(b, i) {
    const box = h("details.cfg-extra", { ontoggle: () => store(`config.extra.${i}`, box.open ? "1" : null) },
      h("summary", icon("tool"), "WRITE_REGISTER", b.registers.length ? h("span.hint", ` · ${b.registers.length}`) : null));
    box.open = store(`config.extra.${i}`) === "1" || b.registers.length > 0;
    const hx = (x, w) => (x >>> 0).toString(16).toUpperCase().padStart(w, "0");
    const area = h("textarea.input.mono", { rows: String(Math.max(3, b.registers.length + 1)), disabled: !can, spellcheck: "false",
                                            placeholder: "1080 1000 1000\n8028 1 FFFFFFFF",
                                            oninput: () => {
                                              const out = [];
                                              let bad = 0;
                                              for (const line of area.value.split("\n")) {
                                                const tok = line.split("#")[0].trim().split(/\s+/).filter(Boolean);
                                                if (!tok.length) continue;
                                                if (tok[0].toUpperCase() === "WRITE_REGISTER") tok.shift();
                                                const nums = tok.map((x) => (/^(0x)?[0-9a-f]{1,8}$/i.test(x) ? parseInt(x.replace(/^0x/i, ""), 16) : NaN));
                                                if ((nums.length === 2 || nums.length === 3) && nums.every(Number.isFinite)) out.push([nums[0], nums[1], nums.length === 3 ? nums[2] : 0xFFFFFFFF]);
                                                else bad += 1;
                                              }
                                              area.classList.toggle("invalid", bad > 0);
                                              if (!bad) { b.registers = out; edited(); }
                                            } });
    area.value = b.registers.map(([a, d, m]) => `${hx(a, 4)} ${hx(d, 1)} ${hx(m, 1)}`).join("\n");
    inputs[`boards[${i}].registers`] = area;
    box.append(h("p.hint", { style: "margin:4px 0 6px" }, t("One register per line: ADDRESS DATA MASK in hex, as WaveDump's WRITE_REGISTER (only the bits of the mask change; no mask: all). Written after everything else. The registers of the 725/730 are in CAEN's UM5118; Tools → Boards shows the board's own after a check.")), area);
    return box;
  }

  function planBox(b, i) {
    const box = h("details.cfg-plan", { dataset: { board: String(i) }, ontoggle: () => store(`config.plan.${i}`, box.open ? "1" : null) },
      h("summary", icon("list"), t("What this board gets")));
    box.open = store(`config.plan.${i}`) === "1";
    box.appendChild(h("div.plan-body"));
    return box;
  }

  function showPlans() {
    form.querySelectorAll(".cfg-plan").forEach((box) => {
      const p = planFor(Number(box.dataset.board));
      const body = box.querySelector(".plan-body");
      if (!p) { clear(body, h("p.hint", t("This board is not in the run (switched off), or its model is not known."))); return; }
      clear(body, h("p.hint", { style: "margin:4px 0" }, t("The CAENDigitizer calls, in this order (WaveDump's, then what several boards need):")),
            h("table.table.plan-table", h("tbody", p.settings.map(([call, why, tpl, vals]) => h("tr", h("td.mono", call),
              h("td.hint", tpl ? t(tpl, vals) : t(why)))))),
            h("p.hint", { style: "margin:8px 0 4px" }, t("Then, at the start of a run:")),
            h("ol.plan-steps", (p.run_steps || []).map((s) => h("li.small", t(s)))));
    });
  }

  // ---- whole-configuration helpers ----
  function adoptChecked() {
    const res = (app.state.boards && app.state.boards.results) || [];
    let n = 0;
    model.boards.forEach((b, i) => {
      const address = (app.state.config.boards[i] || {}).address;
      const r = res.find((x) => x.name === b.name && x.uri === address && x.ok && x.facts && !x.stale);   // checked at this address
      if (!r) return;
      const f = r.facts;
      if (f.version_name || f.model) b.model = (f.version_name || f.model).replace(/^V/, f.form_factor === "VME64X" ? "VX" : "V");
      if (f.channels) b.n_channels = f.channels;
      n += 1;
    });
    if (!n) { toast(t("No board answered the last check: press Check boards on the Run page first"), "error"); return; }
    edited(true);
    build();
    toast(t("Model and channels of {n} boards taken from the last check", { n }), "ok");
  }

  function newName() {
    const used = new Set(model.boards.map((b) => b.name));
    let k = model.boards.length;
    while (used.has(`b${k}`)) k++;
    return `b${k}`;
  }

  function addBoard() {
    if (model.boards.length >= app.state.config.max_boards) return;       // the server keeps no more
    const last = model.boards[model.boards.length - 1];
    const nb = last ? JSON.parse(JSON.stringify(last)) : { model: "V1725", link: "USB", link_num: 0, node: 0, vme_base: 0, pid: 0, host: "",
                                                          record_length: 1000, post_trigger: 50, channels: [], registers: [], enabled: true };
    nb.name = newName();
    nb.vme_base = 0;                             // its own address: the check says it is missing until it is given
    nb.run_delay = null;
    model.boards.push(nb);
    reordered();
  }

  function copyBoard(i) {
    if (model.boards.length >= app.state.config.max_boards) return;       // the server keeps no more
    const nb = JSON.parse(JSON.stringify(model.boards[i]));
    nb.name = newName();
    nb.vme_base = 0;
    model.boards.splice(i + 1, 0, nb);
    reordered();
  }

  async function sameWindow() {
    const first = app.state.config.boards[0] || {};
    const len = h("input.input.num", { type: "number", min: "0.04", step: "0.04", value: String(first.window_ns ? first.window_ns / 1000 : 0.8), style: "width:120px" });
    const post = h("input.input.num", { type: "number", min: "0", max: "100", step: "1", value: String((model.boards[0] || {}).post_trigger ?? 50), style: "width:90px" });
    const value = await dialog({
      title: t("The same window on every board"),
      body: h("div.stack", h("p", { style: "margin:0" }, t("Each board gets the record length that lasts this long at its own sample time (rounded to a multiple of 10 samples), and the same POST_TRIGGER.")),
              h("div.form-grid", h("span.label", t("record length")), h("div.row", len, h("span.text2", "µs")),
                                 h("span.label", "POST_TRIGGER"), h("div.row", post, h("span.text2", "%")))),
      actions: [{ label: t("Cancel"), value: null },
                { label: t("Apply to all boards"), kind: "primary", run: () => {
                  const L = Number(len.value) * 1000, P = Math.round(Number(post.value));
                  if (!(L > 0) || !(P >= 0 && P <= 100)) throw new Error(t("A record length more than 0 and POST_TRIGGER from 0 to 100 %"));
                  return [L, P];
                } }],
    });
    if (!value) return;
    model.boards.forEach((b, i) => {
      const ns = (app.state.config.boards[i] || {}).sample_ns || 4;
      b.record_length = Math.max(10, Math.round(value[0] / ns / 10) * 10);
      b.post_trigger = value[1];
    });
    edited(true);
    build();
    toast(t("Window set on all boards"), "ok");
  }

  async function setAllThresholds() {
    const first = (model.boards.find((b) => b.channels.length) || { channels: [] }).channels[0];
    const input = h("input.input.num", { type: "number", min: "0", max: "16383", value: String(first ? first.threshold : 100) });
    let submit = null;
    input.addEventListener("keydown", (e) => { if (e.key === "Enter" && submit) submit.click(); });
    const total = model.boards.reduce((a, b) => a + b.channels.length, 0);
    const value = await dialog({
      title: t("Threshold for every channel"),
      body: h("div.stack",
              h("p", { style: "margin:0" }, t("The same TRIGGER_THRESHOLD for all {c} channels of all {n} boards; each channel can still be changed afterwards.", { c: total, n: model.boards.length })),
              h("div.field", h("label", t("TRIGGER_THRESHOLD: counts from the baseline for BASELINE_LEVEL channels, an ADC level for DC_OFFSET ones")), input)),
      actions: [{ label: t("Cancel"), value: null },
                { label: t("Apply to all boards"), kind: "primary", run: () => {
                  const v = Number(input.value);                 // an emptied field is not 0
                  if (input.value.trim() === "" || !(Number.isInteger(v) && v >= 0 && v <= 16383)) {
                    throw new Error(t("The threshold must be a whole number from {lo} to {hi}", { lo: 0, hi: 16383 }));
                  }
                  return v;
                } }],
      onOpen: (m) => { submit = m.querySelector(".btn-primary"); input.select(); },
    });
    if (value === null || value === undefined) return;
    for (const b of model.boards) for (const ch of b.channels) ch.threshold = value;
    edited(true);
    build();
    toast(t("Threshold {v} on all {c} channels", { v: value, c: total }), "ok");
  }

  // a WaveDump configuration file into board `name` (null: a new board), from a file on the server, from this
  // computer, or pasted; the edits waiting go first, so the file's settings land on what the page shows
  async function importWaveDump(name) {
    try { await flush(); } catch (err) { fail(err); return; }
    const area = h("textarea.input.mono", { rows: "10", spellcheck: "false", placeholder: "[COMMON]\nOPEN USB 0 0x32100000\nRECORD_LENGTH 200\n…",
                                            style: "width:100%" });
    const local = h("input", { type: "file", accept: ".txt,text/plain", onchange: () => {
      const f = local.files && local.files[0];
      if (!f) return;
      if (f.size > 1 << 20) { toast(t("A WaveDump configuration file is smaller than 1 MB"), "error"); return; }
      const rd = new FileReader();
      rd.onload = () => { area.value = String(rd.result || ""); };
      rd.readAsText(f);
    } });
    let path = "";
    const pathLine = h("span.mono.small");
    const choose = h("button.btn.btn-sm", { type: "button", onclick: async () => {
      const p = await choosePath({ title: t("A WaveDump configuration file"), want: "file", start: app.state.settings.default_folder || "",
                                   filters: [[".txt", (e) => e.name.toLowerCase().endsWith(".txt")], ["all", () => true]] });
      if (p) { path = p; setText(pathLine, p); area.value = ""; }
    } }, icon("folder"), t("A file on the server…"));
    const nameInput = name ? null : h("input.input", { value: newName(), style: "width:120px", "aria-label": t("name") });
    const res = await dialog({
      title: name ? t("WaveDump file into {name}", { name }) : t("A new board from a WaveDump file"),
      wide: true,
      body: h("div.stack",
              h("p", { style: "margin:0" }, name ? t("Its settings replace this board's; the settings the file does not have stay as they are. The OPEN line gives the link and the VME base address.")
                                                 : t("A new board with the file's settings (the OPEN line gives its link and VME base address).")),
              name ? null : h("div.row", h("span.label", t("name")), nameInput),
              h("div.row.wrap", choose, pathLine, h("span.spacer"), h("label.row.nowrap", h("span.label", t("or from this computer")), local)),
              h("div.field", h("label", t("or paste the file here")), area)),
      actions: [{ label: t("Cancel"), value: null },
                { label: t("Read it"), kind: "primary", run: async () => {
                  const body = { board: name || "", base: version };
                  if (area.value.trim()) body.text = area.value;
                  else if (path) body.path = path;
                  else throw new Error(t("Choose a file, or paste its text"));
                  if (!name) body.name = nameInput.value.trim();
                  return post("/api/config/wavedump/import", body);
                } }],
    });
    if (!res) return;
    adopt(res);
    const notes = res.notes || [];
    if (notes.length) {
      dialog({ title: t("What was not used"), body: h("ul.problems", notes.map((x) => h("li.warning", icon("info"), h("span", x)))) });
    } else toast(t("WaveDump file read: every setting was used"), "ok");
  }

  async function exportWaveDump(name) {
    try { await flush(); } catch (err) { fail(err); return; }
    const a = h("a", { href: `/api/config/wavedump/export?board=${encodeURIComponent(name)}`, download: `${name}_wavedump.txt` });
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  // ---- what the form says ----
  function showInfo() {
    const c = app.state.config, r = model.run;
    const live = document.getElementById("live-duration");
    if (live) setText(live, r.duration_s ? `= ${fmtNs(r.duration_s * 1e9)}` : t("until Stop"));
    model.boards.forEach((b, i) => {
      const info = c.boards[i] || {};
      const ns = info.sample_ns || 4;
      const rec = document.getElementById(`live-rec-${i}`), post = document.getElementById(`live-post-${i}`);
      const bytes = 16 + 2 * b.record_length * b.channels.filter((x) => x.enabled).length;
      if (rec) setText(rec, t("= {time} · {ns} ns per sample · {b} per event", { time: fmtNs(b.record_length * ns), ns: fmtNum(ns, ns % 1 ? 1 : 0), b: fmtBytes(bytes) }));
      const pre = Math.max(0, b.record_length - Math.round(b.record_length * b.post_trigger / 100));
      if (post) setText(post, t("= {n} samples before the trigger ({time})", { n: fmtInt(pre), time: fmtNs(pre * ns) }));
    });
  }

  function showProblems() {
    const problems = app.state.config.problems;
    for (const el of Object.values(inputs)) if (el.classList) el.classList.remove("invalid");
    for (const p of problems) {
      const el = inputs[p.where];
      if (el && el.classList && p.level === "error") el.classList.add("invalid");
      const m = /^boards\[(\d+)\]\.channels\[(\d+)\]/.exec(p.where);
      if (m && p.level === "error") {             // a channel's error: open its table
        const box = form.querySelectorAll(".cfg-channels")[Number(m[1])];
        if (box) box.open = true;
      }
    }
    clear(problemsBox, problems.length ? problems.map((p) => h(`li.${p.level}`, icon(p.level === "error" ? "alert" : "info"),
                                                             h("span", `${p.level === "error" ? t("Error") : t("Warning")} · ${p.where}: ${p.message}`)))
                                       : h("li.ok", icon("check"), t("No problems: the DAQ program will accept this configuration.")));
  }

  function showHeader() {
    const c = app.state.config;
    setText(path, c.path ? t("File: {path}", { path: c.path }) : t("(not saved)"));
    clear(dirty, unsent ? chip(t("not sent to the server: {why}", { why: unsent }), "critical", "alert") : null,
          c.dirty ? chip(t("changed, not saved"), "warning") : null);
  }

  function showSendBtn() {                     // the boards are the DAQ's during a run or a sequence, the check's during one
    const busy = (app.state.run && app.state.run.active) || sequenceGoing(app) || (app.state.boards && app.state.boards.running);
    sendBtn.disabled = !can || Boolean(busy);
  }

  // ---- files ----
  // New, Open and Reload replace the configuration: edits not saved to a file, or not even on the server, are
  // discarded only when the user says so
  async function discardOk() {
    const waiting = Boolean(timer || pumping || unsent || noteTimer);
    if (!app.state.config.dirty && !waiting) return true;
    if (!(await confirmDialog(t("Unsaved changes"), [t("The configuration has unsaved changes. Discard them?")], t("Discard")))) return false;
    clearTimeout(timer);
    clearTimeout(noteTimer);
    clearTimeout(retryTimer);
    timer = noteTimer = null;
    wanted = noteWanted = false;
    setUnsent(null);
    if (pumping) await pumping.catch(() => {});      // the write going ends first: the new configuration comes after it
    return true;
  }

  async function newConfig() {
    if (!(await discardOk())) return;
    try { adopt(await post("/api/config/new")); } catch (err) { fail(err); }
  }

  async function openFile() {
    if (!(await discardOk())) return;
    const p = await choosePath({ title: t("Open a V17webDAQ configuration"), want: "file", filters: CONF_FILES,
                                start: app.state.settings.default_folder || app.state.config.path });   // the lab's data folder first
    if (!p) return;
    try { adopt(await post("/api/config/open", { path: p })); } catch (err) { fail(err); }
  }

  async function save(p) {
    try { await flush(); } catch (err) { fail(err); return; }     // the edits and the note first: else not saved
    if (!p && !app.state.config.path) { await saveAs(); return; }
    try {
      const r = await post("/api/config/save", p ? { path: p } : {});
      newest(r);
      if (same(r.config, base)) version = r.version;     // saving changed no setting: the edits still start from here
      toast(t("Saved {path}", { path: r.path }), "ok");
      showHeader();
    } catch (err) { fail(err); }
  }

  async function saveAs() {
    const c = app.state.config;
    const p = await choosePath({ title: t("Save the configuration"), want: "save", filters: CONF_FILES, start: c.path,
                                 name: c.path ? basename(c.path) : "v17webdaq.json" });
    if (p) await save(p);
  }

  // Send to boards: the edits still waiting go to the server first, so the boards get what the page shows; when they
  // do not go, nothing is sent
  function sendBoards() {
    return sendToBoards(app, () => flush());
  }

  async function reload() {
    if (!(await discardOk())) return;
    try { adopt(await post("/api/config/reload")); } catch (err) { fail(err); }
  }

  // the server's configuration c (or a newer one that came meanwhile) into the form
  function adopt(c = app.state.config) {
    const use = newest(c);
    model = clone(use.config);
    base = clone(use.config);
    version = use.version;
    stale = false;
    if (!noteTimer && !noteWanted && document.activeElement !== noteInput) noteInput.value = use.note || "";
    redraw();
  }

  function redraw() {                          // the form built again where it was: its scroll, and the field being typed in
    const el = document.activeElement, key = Object.keys(inputs).find((k) => inputs[k] === el);
    let caret = null;
    try { caret = el && typeof el.selectionStart === "number" ? [el.selectionStart, el.selectionEnd] : null; } catch (e) { caret = null; }
    const scroll = top.scrollTop;
    build();
    top.scrollTop = scroll;
    const now = key && inputs[key];
    if (now && now.focus) {
      now.focus();
      try { if (caret) now.setSelectionRange(caret[0], caret[1]); } catch (e) { /* a number field has no caret to set */ }
    }
  }

  // a newer configuration waited while a field had the focus: it comes when the field is left
  form.addEventListener("focusout", () => setTimeout(() => { if (stale && idle() && !typing()) adopt(); }, 0));

  build();
  showSendBtn();
  return {
    update(type) {
      if (type === "run" || type === "sequence" || type === "boards") showSendBtn();
      if (type !== "config" && type !== "settings") return;
      if (type === "config" && !noteTimer && !noteWanted && document.activeElement !== noteInput) noteInput.value = app.state.config.note || "";
      if (type === "config" && app.state.config.version > version) {     // someone's change (or this page's, echoed)
        if (idle() && !typing()) adopt();
        else { stale = true; showProblems(); showHeader(); }
      } else { showProblems(); showPlans(); showHeader(); }
    },
    flush,
    unmount() { flush().catch(notify); },
  };
}

// Tool: the boards, as they said at the last board check: model and board version, serial, firmware (ROC and AMC,
// waveform recording or DPP), channels, memory, the clock (internal or CLK-IN, PLL lock), temperatures and failure
// flags; and the registers of a board as that check read them (UM5118: the board's and each channel's), with a
// filter. The manual controller reads or writes one register of an idle board (address and value in hex) or sends it
// a command (operators; a click on a register fills it in). The next run resets every board and programs it from the
// configuration, so a register written here lasts until then (lasting writes: WRITE_REGISTER on the Configuration
// page).
import { SLOW_MS, get, post } from "../api.js";
import { T, t } from "../i18n.js";
import { clear, fail, fmtClock, fmtInt, fmtNum, h, icon, setText, store, toast } from "../ui.js";

const COMMANDS = [["SendSWtrigger", T("one software trigger")], ["Calibrate", T("calibrate the ADCs")],
                  ["ClockSync", T("software clock sync (0x813C)")], ["ClearData", T("clear the board's memory")],
                  ["Reset", T("software reset: every register to its default")]];
const MSPS = { 725: 250, 730: 500 };

function hex(v, digits = 8) {
  return v === null || v === undefined ? "—" : `0x${Number(v).toString(16).toUpperCase().padStart(digits, "0")}`;
}

export default {
  id: "boards",
  title: T("Boards"),
  icon: "board",
  summary: T("what each board said at the last check, and its registers"),
  open: false,
  badge(app) {
    const C = app.state.boards;
    if (!C || !C.results) return "";
    const bad = C.results.filter((r) => r.ok === false).length;
    return C.running ? t("checking…") : bad ? t("{n} did not answer", { n: bad }) : "";
  },
  make(body, ctx) {
    const app = ctx.app;
    const checkBtn = h("button.btn", { type: "button", onclick: check }, icon("link"), t("Check boards"));
    const when = h("span.hint");
    const factsBox = h("div.table-wrap");
    const boardSel = h("select.input", { "aria-label": t("Board"), onchange: () => { store("tools.tree.board", boardSel.value); loadTree(); } });
    const filter = h("input.input", { placeholder: t("filter: address, name or value"), style: "width:min(320px,100%)",
                                      oninput: () => renderTree() });
    const allCh = h("input", { type: "checkbox", onchange: () => renderTree() });
    const treeInfo = h("span.hint");
    const treeBox = h("div.table-wrap", { style: "max-height:60vh" });
    let tree = null;
    // the manual controller
    const mcAddr = h("input.input.mono", { placeholder: "8104", style: "width:110px", "aria-label": t("register address (hex)"),
                                          title: t("The register's address in hex, e.g. 8104 (Acquisition Status) or 1080 (threshold of channel 0; channel n: 1n80)") });
    const mcValue = h("input.input.mono", { placeholder: t("value (hex)"), style: "width:130px", "aria-label": t("value (hex)") });
    const mcRead = h("button.btn.btn-sm", { type: "button", onclick: () => mc("read") }, t("Read"));
    const mcWrite = h("button.btn.btn-sm", { type: "button", onclick: () => mc("write") }, t("Write"));
    const mcCmd = h("select.input", { "aria-label": t("command") }, COMMANDS.map(([c, what]) => h("option", { value: c, title: t(what) }, `${c} — ${t(what)}`)));
    const mcSend = h("button.btn.btn-sm", { type: "button", onclick: () => mc("cmd") }, t("Send command"));
    const mcOut = h("div.mono.small.mc-out");
    const mcBox = h("div.chan-box", { style: "margin-top:10px" },
      h("div.row.wrap", h("b.small", t("Manual controller")), h("span.hint", t("one register of the board chosen below, while no run is going; the next run resets the board and programs it from the configuration (lasting writes: WRITE_REGISTER)"))),
      h("div.row.wrap", h("span.small", t("register")), mcAddr, mcValue, mcRead, mcWrite),
      h("div.row.wrap", h("span.small", t("command")), mcCmd, mcSend), mcOut);
    body.append(h("div.row", checkBtn, when), factsBox, mcBox,
                h("div.row", { style: "margin-top:10px" }, h("b.small", t("Registers of")), boardSel, filter,
                  h("label.row.nowrap", allCh, t("every channel (else channel 0 only)")), h("span.spacer"), treeInfo),
                treeBox);

    // a run or a sequence of runs (also between two of its runs) has the boards: the server refuses a check then
    function busy() {
      return Boolean((app.state.run && app.state.run.active) || (app.state.sequence && app.state.sequence.state === "running"));
    }

    function clockText(f) {
      if (f.pll_ok === undefined) return "—";
      return `${f.clock_external ? t("CLK-IN") : t("internal")} · ${f.pll_ok ? t("PLL locked") : t("PLL not locked")}`;
    }

    function failText(f) {
      const bad = [f.pll_lock_loss && t("PLL lock lost"), f.temperature_failure && t("temperature"), f.adc_power_down && t("ADCs powered down"),
                   f.shutdown && t("shut down")].filter(Boolean);
      return bad.length ? bad.join(", ") : f.failure !== undefined ? t("none") : "—";
    }

    function showFacts() {
      const C = app.state.boards || {};
      const active = busy();
      checkBtn.disabled = !app.can("control") || Boolean(C.running) || active;
      checkBtn.title = !app.can("control") ? t("Operators check the boards") : active ? t("Not during a run: the Run page shows the boards") : "";
      setText(when, C.checked_at ? t("checked {time} by {who}", { time: fmtClock(C.checked_at), who: C.by }) + (C.simulator ? ` · ${t("simulated")}` : "") : t("not checked yet"));
      const rows = (C.results || []).map((r) => {
        const f = r.facts || {}, m = r.monitors || {};
        const temps = Object.entries(m).filter(([k, v]) => k.startsWith("temp_ch") && typeof v === "number");
        const model = [f.model, f.version_name && f.version_name !== f.model ? f.version_name : "", f.memory].filter(Boolean).join(" · ");
        const fw = `${f.firmware || "?"} · ROC ${f.roc_fw || "?"} · AMC ${f.amc_fw || "?"}`;
        const warn = (r.warnings || []).join(" · ");
        return h("tr", { title: warn },
                 h("td", h("span.row.nowrap", h(`span.led.small.${r.checking ? "busy.pulse" : r.ok ? (r.stale || warn ? "warn" : "ok") : r.ok === false ? "error" : ""}`), h("b", r.name))),
                 h("td.mono.small", r.address || r.uri || ""),
                 r.ok ? [h("td", model || "—"), h("td", f.serial ? String(f.serial) : "—"), h("td.small", fw), h("td.n", fmtInt(f.channels)),
                         h("td.n", f.adc_bits ? `${f.adc_bits} bit · ${fmtInt(MSPS[f.family] || 0) || "?"} MS/s` : "—"),
                         h("td.small", clockText(f)),
                         h("td.n", { title: temps.map(([k, v]) => `${k.replace("temp_", "")}: ${fmtNum(v, 1)} °C`).join(" · ") },
                           temps.length ? `${fmtNum(Math.max(...temps.map(([, v]) => v)), 0)} °C` : "—"),
                         h("td.small", failText(f))]
                      : h("td.board-msg", { colspan: "8" }, r.checking ? t("checking…") : r.error || t("not checked")));
      });
      clear(factsBox, h("table.table", h("thead", h("tr", h("th", t("Board")), h("th", t("address")), h("th", t("model")), h("th", t("serial")),
                                                        h("th", t("firmware")), h("th.n", t("channels")), h("th.n", t("ADC")),
                                                        h("th", { title: t("SW2 and the PLL: internal oscillator or CLK-IN (register 0x8104)") }, t("clock")),
                                                        h("th.n", t("hottest")),
                                                        h("th", { title: t("Board Failure Status, register 0x8178") }, t("failures")))),
                                     h("tbody", rows.length ? rows : h("tr", h("td.muted", { colspan: "10" }, t("No boards in the configuration."))))));
      const warns = (C.results || []).filter((r) => (r.warnings || []).length);
      if (warns.length) factsBox.append(h("ul.small.problems", warns.map((r) => h("li", `${r.name}: ${r.warnings.join(" · ")}`))));
      const keep = boardSel.value || store("tools.tree.board") || "";
      clear(boardSel, (C.results || []).map((r) => h("option", { value: r.name }, r.name)));
      if ([...boardSel.options].some((o) => o.value === keep)) boardSel.value = keep;
    }

    async function loadTree() {
      tree = null;
      if (!boardSel.value) { renderTree(); return; }
      try { tree = await get("/api/boards/tree", { name: boardSel.value }); } catch (err) { tree = { error: err.message }; }
      renderTree();
    }

    function renderTree() {
      if (!tree || tree.error) {
        setText(treeInfo, "");
        clear(treeBox, h("div.empty-state", icon("board"), tree && tree.error ? tree.error : t("Check the boards to see their registers.")));
        return;
      }
      const q = filter.value.trim().toLowerCase();
      const rows = tree.rows.filter((r) => (allCh.checked || !/\(ch(?!0\))\d+\)$/.test(r.name)) &&
                                           (!q || `${r.address} ${r.name} ${r.hex || ""} ${r.value ?? ""} ${r.error || ""}`.toLowerCase().includes(q)));
      setText(treeInfo, t("{n} of {m} registers · read {time}", { n: fmtInt(rows.length), m: fmtInt(tree.rows.length), time: fmtClock(tree.saved) })
                        + (tree.simulator ? ` · ${t("simulated")}` : ""));
      clear(treeBox, h("table.table.plan-table", h("thead", h("tr", h("th", t("address")), h("th", t("register")), h("th", t("value (hex)")), h("th.n", t("value")))),
        h("tbody", rows.map((r) => h("tr.pick", { title: t("Click: into the manual controller"), onclick: () => pick(r) },
                                       h("td.mono", r.address), h("td", r.name),
                                       r.error ? h("td.hint", { colspan: "2" }, r.error) : [h("td.mono", r.hex || "—"), h("td.n.mono", fmtInt(r.value))])))));
    }

    // a register of the table into the manual controller: its address and value
    function pick(r) {
      mcAddr.value = String(r.address || "").replace(/^0x/i, "");
      mcValue.value = r.hex || "";
      mcAddr.scrollIntoView({ block: "nearest" });
      mcValue.focus();
    }

    function showMc() {
      const C = app.state.boards || {}, active = busy();
      const ok = app.can("control") && !active && !C.running && boardSel.value;
      for (const b of [mcRead, mcWrite, mcSend]) b.disabled = !ok;
      mcBox.title = !app.can("control") ? t("Operators use the manual controller") : active ? t("Not during a run: the DAQ program has the boards") : "";
    }

    async function mc(action) {
      const addr = mcAddr.value.trim().replace(/^0x/i, "");
      const value = mcValue.value.trim();
      if (action !== "cmd" && !/^[0-9a-f]{1,4}$/i.test(addr)) { mcAddr.focus(); toast(t("A register address is 1 to 4 hex digits, e.g. 8104"), "error"); return; }
      if (action === "write" && !/^(0x)?[0-9a-f]{1,8}$/i.test(value)) { mcValue.focus(); toast(t("Give the value to write in hex (up to 8 digits)"), "error"); return; }
      if (action === "cmd" && mcCmd.value === "Reset" && !window.confirm(t("Reset {b}? Every register goes back to its default.", { b: boardSel.value }))) return;
      const path = action === "cmd" ? mcCmd.value : addr;
      setText(mcOut, t("asking {b}…", { b: boardSel.value }));
      try {
        const r = await post("/api/boards/param", { board: boardSel.value, action, path, value: action === "write" ? value : "" }, { timeout: SLOW_MS });
        const sim = r.simulator ? ` · ${t("simulated")}` : "";
        const where = `0x${addr.toUpperCase().padStart(4, "0")}`;
        if (r.ok && action !== "cmd") {
          mcValue.value = r.hex || hex(r.value);
          setText(mcOut, `${boardSel.value} ${where} = ${r.hex || hex(r.value)} (${fmtInt(r.value)})${action === "write" ? ` · ${t("read back")}` : ""}${sim}`);
        } else if (r.ok) setText(mcOut, t("{b}: command {c} sent", { b: boardSel.value, c: path }) + sim);
        else setText(mcOut, `${boardSel.value}: ${r.error}${sim}`);
        if (action !== "read") toast(r.ok ? t("Done: {m}", { m: mcOut.textContent }) : r.error, r.ok ? "ok" : "error");
      } catch (err) { setText(mcOut, err.message); fail(err); }
    }

    async function check() {
      try { await post("/api/boards/check"); } catch (err) { fail(err); }
    }

    showFacts();
    showMc();
    loadTree();
    return {
      update(type) {
        if (type === "boards") {
          const before = app.state.boards && app.state.boards.running;
          showFacts();
          if (!before) loadTree();
        }
        if (type === "run" || type === "config" || type === "boards" || type === "sequence") { showFacts(); showMc(); }
      },
    };
  },
};

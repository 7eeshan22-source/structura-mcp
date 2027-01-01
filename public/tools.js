/* The free tools: check a bill, compare quotes, work out quantities, compare two versions of a bill.
   Everything is worked out in the visitor's browser. Each tool starts only if its box is on the page.
   An Excel download sends the figures on the page to the server, which makes the workbook and keeps nothing. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const make = (tag, cls, ...kids) => { const e = document.createElement(tag); if (cls) e.className = cls; e.append(...kids.filter((k) => k !== null && k !== undefined)); return e; };
  const round = (v, d = 3) => Math.round((v + Number.EPSILON) * 10 ** d) / 10 ** d;

  // "1,250.500", "1 250", "OMR 1250", Arabic digits and a decimal comma. Words such as "excluded" mean no number.
  function num(text) {
    let s = String(text ?? "").replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d)).replace(/٫/g, ".").replace(/٬/g, ",");
    s = s.replace(/[^\d.,-]/g, "").replace(/^[.,]+|[.,]+$/g, "");
    if (!/\d/.test(s)) return null;
    if (/,\d{1,2}$/.test(s) && !/,.*,/.test(s)) s = s.replace(/\./g, "").replace(",", ".");
    const n = Number(s.replace(/,/g, ""));
    return Number.isFinite(n) && n >= 0 ? n : null;
  }
  // How many decimals someone typed, so that sums are shown and judged the way their bill is written.
  const places = (text) => { const m = String(text ?? "").replace(/٫/g, ".").match(/[.,](\d+)\s*$/); return m && m[1].length !== 3 ? m[1].length : m && /\.\d{3}\s*$/.test(String(text)) ? 3 : 0; };
  const show = (v, d = 0) => v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: Math.max(d, 3) });
  const list = (a) => a.length < 2 ? a[0] || "" : a.slice(0, -1).join(", ") + " and " + a[a.length - 1];
  const plural = (n, one, many) => n + " " + (n === 1 ? one : many || one + "s");

  // ---- Reading a block copied from Excel, a PDF or an e-mail -------------------------------------------------
  const UNIT = /^(m|m2|m3|m²|m³|sqm|cum|lm|rm|lin\.?\s?m|nr|no|nos|no\.|pcs?|ea|each|item|items|ls|l\.s\.|sum|set|sets|kg|t|ton|tons|tonne|tonnes|l|ltr|litre|litres|hr|hrs|day|days|wk|week|month|bag|bags|roll|rolls|box|boxes|sheet|sheets|ft|sqft|cft|lot|prov\.? sum)$/i;
  const HEAD = { code: /^(item|ref|no\.?|s\.?\s?no\.?|sr\.?\s?no\.?|code|item no\.?)$/i, text: /^(description|particulars|item description|details|work)$/i, unit: /^(unit|uom|u\/m)$/i,
                 qty: /^(qty|quantity|q'ty|quant\.?)$/i, rate: /^(rate|unit (price|rate)|price)( ?\(.*\))?$/i, amount: /^(amount|total|value|total (price|amount)|line total|ext\.?)( ?\(.*\))?$/i };
  const TOTAL = /^(grand |sub ?-?|stated |tender |bill )?total\b|carried (to|forward)|^sum total/i;
  const csvCells = (line) => line.match(/("([^"]|"")*"|[^,]*)(,|$)/g).slice(0, -1).map((c) => c.replace(/,$/, "").replace(/^"|"$/g, "").replace(/""/g, '"').trim());
  function split(line) {
    if (line.includes("\t")) return line.split("\t").map((c) => c.trim());
    if (line.includes("|")) return line.replace(/^\s*\||\|\s*$/g, "").split("|").map((c) => c.trim());
    if (/ {2,}/.test(line.trim())) return line.trim().split(/ {2,}/).map((c) => c.trim());
    if (/;/.test(line)) return line.split(";").map((c) => c.trim());
    // Plain words and numbers with single spaces: the last two or three numbers are quantity, rate and amount.
    const sum = line.trim().match(/^(\D*?)[\s:]+([\d.,]+)$/);
    if (sum && TOTAL.test(sum[1])) return [sum[1], sum[2]];
    const m = line.trim().match(/^(.*?)\s+((?:[\d.,]+\s+){1,2}[\d.,]+)$/);
    if (!m) return [line.trim()];
    const before = m[1].split(" "), cells = [], last = before[before.length - 1];
    const unit = UNIT.test(last) && before.length > 1 ? before.pop() : "";
    const code = /^[A-Z]{0,3}\d+([./-]\d+)*[A-Za-z]?$/.test(before[0]) && before.length > 1 ? before.shift() : "";
    if (code) cells.push(code);
    cells.push(before.join(" "));
    if (unit) cells.push(unit);
    return cells.concat(m[2].trim().split(/\s+/));
  }
  const MONEY = "(?:OMR|R\\.?\\s?O\\.?|AED|DHS?|USD|US\\$|SAR|SR|BHD|BD|KWD|KD|QAR|QR|EUR|GBP|INR|RS\\.?|PKR|EGP|[$€£₹]|ر\\.?ع\\.?)";
  const NUMBER = new RegExp(`^${MONEY}?\\s*[-]?[\\d٠-٩][\\d٠-٩.,٫٬\\s]*(?:/-)?\\s*${MONEY}?$`, "i");
  const numeric = (c) => NUMBER.test(c.trim()) && num(c) !== null;
  function parseBill(text) {
    const raw = String(text).replace(/\r/g, "").split("\n").filter((l) => l.trim());
    const first = raw.length ? csvCells(raw[0]) : [];   // a CSV file is known by its heading row: a comma inside a number looks the same otherwise
    const csv = !raw.join("").includes("\t") && first.length > 2 && first.some((c) => HEAD.text.test(c)) && first.some((c) => HEAD.qty.test(c) || HEAD.amount.test(c));
    const rows = raw.map(csv ? csvCells : split).filter((r) => r.some((c) => c));
    let map = null, total = "", skipped = 0;
    const lines = [];
    for (const r of rows) {
      if (!map || !lines.length) {
        const found = {};
        r.forEach((c, i) => { for (const k in HEAD) if (!(k in found) && HEAD[k].test(c)) { found[k] = i; break; } });
        if ("text" in found && ("qty" in found || "amount" in found)) { map = found; continue; }
      }
      const words = r.filter((c) => c && !numeric(c)), numbers = r.filter((c) => numeric(c));
      if (words.some((w) => TOTAL.test(w)) && numbers.length && numbers.length < 3) { total = numbers[numbers.length - 1]; continue; }
      const l = { code: "", text: "", unit: "", qty: "", rate: "", amount: "" };
      if (map) for (const k in map) l[k] = r[map[k]] || "";
      else {
        let cells = r.slice();
        if (cells.length > 3 && (/^[A-Z]{0,3}\d+([./-]\d+)*[A-Za-z]?$/.test(cells[0]) || /^[A-Z]$/.test(cells[0]))) l.code = cells.shift();
        const nums = [];
        for (const c of cells) {
          if (!c) continue;
          if (numeric(c)) nums.push(c);
          else if (!l.unit && l.text && UNIT.test(c)) l.unit = c;
          else if (!l.text || c.length > l.text.length) l.text = c;
        }
        const last = nums.slice(-3);
        if (last.length === 3) [l.qty, l.rate, l.amount] = last;
        else if (last.length === 2) [l.qty, l.rate] = last;
        else if (last.length === 1) l.amount = last[0];
      }
      if (num(l.qty) === null && num(l.rate) === null && num(l.amount) === null) { skipped++; continue; }   // a heading or a note
      lines.push(l);
    }
    return { lines, total, skipped };
  }

  // ---- Checking ----------------------------------------------------------------------------------------------
  // A line is right when the amount is quantity times rate, rounded the way the bill rounds.
  function checkBill(lines, totalText) {
    const d = Math.max(0, ...lines.map((l) => places(l.amount)), places(totalText));
    const out = lines.map((l) => {
      const q = num(l.qty), r = num(l.rate), a = num(l.amount);
      if (q === null && r === null && a === null) return { state: "empty" };
      if (q === null || r === null) return { state: a === null ? "unpriced" : "only", amount: a };
      const should = round(q * r, 3);
      if (a === null) return { state: "missing", should, q, r };
      const slack = 0.5 * 10 ** -Math.min(places(l.amount), 3) + 1e-9;
      return { state: Math.abs(should - a) <= Math.max(slack, 0.0055) ? "right" : "wrong", should, amount: a, q, r };
    });
    const used = out.filter((o) => o.state !== "empty");
    const wrong = out.filter((o) => o.state === "wrong").length, missing = out.filter((o) => o.state === "missing").length, unpriced = out.filter((o) => o.state === "unpriced").length;
    const asWritten = round(out.reduce((t, o) => t + (o.amount ?? 0), 0));
    const correct = round(out.reduce((t, o) => t + (o.should ?? o.amount ?? 0), 0));
    const total = num(totalText);
    const totalRight = total === null ? null : Math.abs(total - asWritten) <= 0.0055 || (d < 3 && Math.abs(total - asWritten) <= 0.5 * 10 ** -d + 1e-9);
    return { lines: out, used: used.length, wrong, missing, unpriced, asWritten, correct, total, totalRight, places: d };
  }

  // ---- Comparing two versions ---------------------------------------------------------------------------------
  const plain = (s) => String(s || "").toLowerCase().replace(/&/g, " and ").replace(/[^a-z0-9\u0600-\u06ff]+/g, " ").trim();
  function diffBills(a, b) {
    const worth = (l) => num(l.amount) ?? (num(l.qty) !== null && num(l.rate) !== null ? round(num(l.qty) * num(l.rate)) : 0);
    const left = a.map((l, i) => ({ l, i, used: false }));
    const find = (x) => {
      const free = left.filter((o) => !o.used);
      return free.find((o) => plain(o.l.code) === plain(x.code) && plain(o.l.text) === plain(x.text)) || free.find((o) => plain(o.l.text) && plain(o.l.text) === plain(x.text))
        || (x.code ? free.find((o) => o.l.code && plain(o.l.code) === plain(x.code) && !b.some((y) => y !== x && plain(y.text) === plain(o.l.text))) : null) || null;
    };
    const rows = [];
    b.forEach((l) => {
      const m = find(l);
      if (!m) { rows.push({ kind: "added", now: l, change: worth(l) }); return; }
      m.used = true;
      const fields = ["qty", "rate", "amount", "unit"].filter((k) => k === "unit" ? plain(m.l.unit) !== plain(l.unit) : num(m.l[k]) !== num(l[k]));
      const reworded = plain(m.l.text) !== plain(l.text);
      rows.push({ kind: fields.length || reworded ? "changed" : "same", was: m.l, now: l, fields, reworded, change: round(worth(l) - worth(m.l)), at: m.i });
    });
    left.filter((o) => !o.used).forEach((o) => {
      const at = rows.findIndex((r) => r.at !== undefined && r.at > o.i);
      rows.splice(at < 0 ? rows.length : at, 0, { kind: "removed", was: o.l, change: -worth(o.l) });
    });
    const sum = (x) => round(x.reduce((t, l) => t + worth(l), 0));
    return { rows, before: sum(a), after: sum(b), count: (k) => rows.filter((r) => r.kind === k).length };
  }

  // ---- Quantities ----------------------------------------------------------------------------------------------
  const JOBS = {
    concrete: { name: "Concrete", hint: "Slab, footing or column", shape: "box", fields: [["l", "Length", "m", 12], ["w", "Width", "m", 8], ["t", "Thickness", "mm", 150], ["n", "How many", "", 1], ["x", "Extra for waste", "%", 5]],
      work: (v) => { const net = v.l * v.w * v.t / 1000 * v.n; return { qty: net, unit: "m³", text: `Concrete, ${show(v.l)} × ${show(v.w)} m, ${show(v.t)} mm thick${v.n > 1 ? `, ${show(v.n)} nr` : ""}`, extra: [`Order ${show(round(net * (1 + v.x / 100), 2))} m³ with ${show(v.x)}% for waste`] }; } },
    dig: { name: "Excavation", hint: "And the lorry loads", shape: "pit", fields: [["l", "Length", "m", 14], ["w", "Width", "m", 10], ["t", "Depth", "m", 1.2], ["x", "Soil swells by", "%", 25], ["k", "One lorry holds", "m³", 12]],
      work: (v) => { const net = v.l * v.w * v.t, loose = net * (1 + v.x / 100); return { qty: net, unit: "m³", text: `Excavation, ${show(v.l)} × ${show(v.w)} m, ${show(v.t)} m deep`, extra: [`${show(round(loose, 1))} m³ once it is loose`, ...(v.k > 0 ? [plural(Math.ceil(loose / v.k - 1e-9), "lorry load")] : [])] }; } },
    block: { name: "Blockwork", hint: "Wall area and blocks", shape: "wall", fields: [["l", "Wall length", "m", 24], ["h", "Wall height", "m", 3], ["o", "Doors and windows", "m²", 9.5], ["bl", "Block length", "mm", 400], ["bh", "Block height", "mm", 200], ["x", "Extra for waste", "%", 5]],
      work: (v) => { const net = Math.max(0, v.l * v.h - v.o), each = (v.bl + 10) * (v.bh + 10) / 1e6, n = each > 0 ? net / each : 0; return { qty: net, unit: "m²", text: `Blockwork, ${show(v.l)} × ${show(v.h)} m, openings taken off`, extra: [`${show(Math.ceil(n * (1 + v.x / 100) - 1e-9))} blocks with ${show(v.x)}% for waste`, "10 mm joints"] }; } },
    tiles: { name: "Tiles", hint: "Floor or wall", shape: "floor", fields: [["l", "Room length", "m", 6], ["w", "Room width", "m", 4.5], ["tl", "Tile length", "mm", 600], ["tw", "Tile width", "mm", 600], ["x", "Extra for cuts", "%", 10]],
      work: (v) => { const net = v.l * v.w, each = v.tl * v.tw / 1e6, n = each > 0 ? net / each : 0; return { qty: net, unit: "m²", text: `Tiles ${show(v.tl)} × ${show(v.tw)} mm, room ${show(v.l)} × ${show(v.w)} m`, extra: [`${show(Math.ceil(n * (1 + v.x / 100) - 1e-9))} tiles with ${show(v.x)}% for cuts`, `${show(round(net * (1 + v.x / 100), 2))} m² to order`] }; } },
    paint: { name: "Plaster and paint", hint: "Walls of a room", shape: "room", fields: [["l", "Room length", "m", 6], ["w", "Room width", "m", 4.5], ["h", "Wall height", "m", 3], ["o", "Doors and windows", "m²", 5.2], ["c", "Coats of paint", "", 2], ["k", "One litre covers", "m²", 10]],
      work: (v) => { const net = Math.max(0, 2 * (v.l + v.w) * v.h - v.o); return { qty: net, unit: "m²", text: `Plaster and paint to walls, room ${show(v.l)} × ${show(v.w)} m, ${show(v.h)} m high`, extra: v.k > 0 ? [`${show(round(net * v.c / v.k, 1))} litres for ${plural(v.c, "coat")}`] : [] }; } },
    steel: { name: "Steel bars", hint: "Weight of reinforcement", shape: "bars", fields: [["d", "Bar size", "mm", 12], ["l", "Length of each", "m", 11.5], ["n", "How many bars", "", 84], ["x", "Extra for laps", "%", 8]],
      work: (v) => { const net = v.d * v.d / 162 * v.l * v.n; return { qty: net, unit: "kg", text: `Steel bars ${show(v.d)} mm, ${show(v.n)} nr at ${show(v.l)} m`, extra: [`${show(round(net * (1 + v.x / 100), 1))} kg with ${show(v.x)}% for laps`, `${show(round(v.l * v.n, 1))} m of bar`] }; } },
  };

  // ---- Excel --------------------------------------------------------------------------------------------------
  async function workbook(url, body, name) {
    const r = await fetch(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error("no workbook");
    const a = document.createElement("a"); a.href = URL.createObjectURL(await r.blob()); a.download = name;
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  }
  const asBill = (lines, total) => ({ schema: "boq", document: { items: lines.filter((l) => num(l.qty) !== null || num(l.amount) !== null).map((l, i) => ({
    item_code: l.code || String(i + 1), description: l.text || "Line " + (i + 1), unit: l.unit || null, qty: num(l.qty), rate: num(l.rate),
    amount: num(l.amount) ?? (num(l.qty) !== null && num(l.rate) !== null ? round(num(l.qty) * num(l.rate)) : null) })), stated_total: total ?? null } });
  async function saveBill(btn, msg, lines, total, name) {
    btn.disabled = true; msg.textContent = "Making the workbook…";
    try { await workbook("/v1/export/xlsx", asBill(lines, total), name); msg.textContent = "Downloaded, with the sums as live formulas. We didn't keep your figures."; }
    catch { msg.textContent = "The workbook didn't download. Try again in a minute."; }
    btn.disabled = false;
  }

  // ---- Tool 1: check a bill -----------------------------------------------------------------------------------
  function billTool(box) {
    const EXAMPLE = [["A1.1", "Excavation", "m³", "420", "3.250", "1,365.000"], ["A1.2", "Blinding, 75 mm", "m²", "180", "4.800", "864.000"], ["A1.3", "Concrete in footings", "m³", "64", "58.500", "3,474.000"],
                     ["A1.4", "Formwork to footings", "m²", "96", "6.250", "600.000"], ["A1.5", "Damp proof course", "m", "310", "0.900", "279.000"]].map(([code, text, unit, qty, rate, amount]) => ({ code, text, unit, qty, rate, amount }));
    const body = $("bt-body"), totalBox = $("bt-total"), say = $("bt-say"), why = $("bt-why"), msg = $("bt-msg");
    let lines = EXAMPLE.map((l) => ({ ...l })), total = "6,582.000", example = true;
    const field = (l, k, label, mode) => {
      const i = document.createElement("input"); i.value = l[k]; i.autocomplete = "off"; i.setAttribute("aria-label", label); if (mode) i.inputMode = mode;
      i.oninput = () => { l[k] = i.value; example = false; judge(); };
      i.onpaste = (e) => { const t = (e.clipboardData || window.clipboardData).getData("text"); if (/[\t\n]/.test(t.trim())) { e.preventDefault(); take(t); } };
      return i;
    };
    function draw() {
      body.replaceChildren(...lines.map((l, n) => {
        const id = l.code || "Line " + (n + 1), tr = make("tr");
        const td = (cls, k, label, mode) => { const c = make("td", cls, field(l, k, `${id}, ${label}`, mode)); return c; };
        tr.append(td("bt-code", "code", "item number"), td("bt-text", "text", "description"), td("bt-unit", "unit", "unit"), td("bt-n bt-qty", "qty", "quantity", "decimal"), td("bt-n bt-rate", "rate", "rate", "decimal"), td("bt-n bt-amt", "amount", "amount", "decimal"), make("td", "bt-chk"));
        return tr;
      }));
      totalBox.value = total;
      judge();
    }
    function judge() {
      const c = checkBill(lines, total), d = c.places;
      [...body.rows].forEach((tr, n) => {
        const o = c.lines[n], chk = tr.lastChild;
        tr.className = o.state === "wrong" || o.state === "missing" ? "is-" + o.state : o.state === "unpriced" ? "is-unpriced" : "";
        if (o.state === "right") chk.replaceChildren(make("span", "tick", "Right"));
        else if (o.state === "wrong" || o.state === "missing") {
          const b = make("button", "fix", "Fix it"); b.type = "button"; b.setAttribute("aria-label", `Fix ${lines[n].code || "line " + (n + 1)}: put ${show(o.should, d)}`);
          b.onclick = () => { lines[n].amount = show(o.should, Math.max(d, 2)); example = false; tr.cells[5].firstChild.value = lines[n].amount; judge(); tr.cells[5].firstChild.focus(); };
          chk.replaceChildren(make("span", "pen", (o.state === "wrong" ? "should be " : "comes to ") + show(o.should, d)), b);
        } else chk.replaceChildren(o.state === "unpriced" ? make("span", "pen", "no price yet") : "");
      });
      const totalRow = totalBox.closest("tr"), chk = $("bt-total-chk");
      totalRow.className = c.totalRight === false ? "bt-tot is-wrong" : "bt-tot";
      chk.replaceChildren(c.totalRight === false ? make("span", "pen", "lines add up to " + show(c.asWritten, d)) : c.totalRight ? make("span", "tick", "Adds up") : "");
      const fixes = c.wrong + c.missing, gap = c.total === null ? null : round(c.correct - c.total);
      box.dataset.state = !c.used ? "empty" : fixes || c.totalRight === false ? "wrong" : "right";
      if (!c.used) { say.textContent = "Paste a bill, or type a line."; why.textContent = "Quantity, rate and amount are enough. Each line is checked as you type."; }
      else if (fixes || c.totalRight === false) {
        say.textContent = fixes ? `${plural(c.wrong || c.missing, "line")} ${c.wrong ? (c.wrong === 1 ? "is wrong" : "are wrong") : (c.missing === 1 ? "has no amount" : "have no amount")}.` : "The total is wrong.";
        why.textContent = gap === null ? `Worked out line by line, the bill comes to ${show(c.correct, d)}.`
          : gap === 0 ? "The mistakes cancel out, so the total still comes to the same." : `The bill should come to ${show(c.correct, d)}. That is ${show(Math.abs(gap), d)} ${gap > 0 ? "more" : "less"} than it says.`;
      } else { say.textContent = "Every line is right."; why.textContent = c.total === null ? `The lines add up to ${show(c.asWritten, d)}. Type the bill's total to check that too.` : "The total matches the lines. This bill can go out."; }
      if (example) why.textContent += " This is an example: change any number, or paste your own.";
      $("bt-fix").hidden = !(fixes || c.totalRight === false);
      $("bt-xlsx").disabled = !c.used;
    }
    function take(text) {
      const got = parseBill(text);
      if (!got.lines.length) { msg.textContent = "I couldn't see any figures there. Copy the rows with their quantity, rate and amount, then paste again."; return false; }
      lines = got.lines.slice(0, 300); total = got.total; example = false; draw();
      msg.textContent = `${plural(lines.length, "line")} pasted` + (got.skipped ? `, ${plural(got.skipped, "heading")} left out` : "") + (got.lines.length > 300 ? ". This page holds 300 lines: use the app for longer bills." : ". Check that each number sits in the right column.");
      $("bt-paste").hidden = true; $("bt-open").setAttribute("aria-expanded", "false");
      return true;
    }
    totalBox.oninput = () => { total = totalBox.value; example = false; judge(); };
    $("bt-open").onclick = () => { const p = $("bt-paste"); p.hidden = !p.hidden; $("bt-open").setAttribute("aria-expanded", String(!p.hidden)); if (!p.hidden) $("bt-area").focus(); };
    $("bt-take").onclick = () => { if (take($("bt-area").value)) { $("bt-area").value = ""; say.parentNode.scrollIntoView({ block: "nearest" }); } };
    $("bt-fix").onclick = () => {
      const c = checkBill(lines, total), d = Math.max(c.places, 2);
      lines.forEach((l, n) => { const o = c.lines[n]; if (o.state === "wrong" || o.state === "missing") l.amount = show(o.should, d); });
      if (num(total) !== null) total = show(c.correct, d);
      example = false; draw(); msg.textContent = "Fixed. Every change is on the page: download it, or keep editing.";
    };
    $("bt-add").onclick = () => { lines.push({ code: "", text: "", unit: "", qty: "", rate: "", amount: "" }); example = false; draw(); body.lastChild.cells[1].firstChild.focus(); };
    $("bt-clear").onclick = () => { const back = box.dataset.cleared === "1"; box.dataset.cleared = back ? "0" : "1"; $("bt-clear").textContent = back ? "Clear the example" : "Bring the example back";
      lines = back ? EXAMPLE.map((l) => ({ ...l })) : [0, 1, 2].map(() => ({ code: "", text: "", unit: "", qty: "", rate: "", amount: "" })); total = back ? "6,582.000" : ""; example = back; msg.textContent = ""; draw(); if (!back) body.rows[0].cells[1].firstChild.focus(); };
    $("bt-xlsx").onclick = () => saveBill($("bt-xlsx"), msg, lines, num(total), "checked-bill.xlsx");
    draw();
  }

  // ---- Tool 2: who is really cheapest --------------------------------------------------------------------------
  function quoteTool() {
    const MAX_SUP = 6, MAX_LINES = 60;
    let sup = ["Supplier A", "Supplier B", "Supplier C"];
    let lines = [["Floor tiles, 450 m²", "3,150", "3,060", "3,180"], ["Tile adhesive", "540", "562.5", "575"], ["Laying the tiles", "1,350", "1,417.5", ""], ["Skirting", "380", "364.5", "395"]];
    let example = true;
    function work() {
      const rows = lines.map((l) => sup.map((_, i) => num(l[i + 1] || "")));
      const used = rows.filter((r) => r.some((v) => v !== null));
      const missing = sup.map((_, i) => used.filter((r) => r[i] === null).length);
      const quoted = sup.map((_, i) => used.reduce((t, r) => t + (r[i] || 0), 0));
      const added = sup.map((_, i) => used.reduce((t, r) => t + (r[i] === null ? Math.max(...r.filter((v) => v !== null)) : 0), 0));
      const total = quoted.map((q, i) => Math.round((q + added[i]) * 1000) / 1000);   // rounded so that two equal totals stay equal
      const live = sup.map((_, i) => used.some((r) => r[i] !== null));   // a supplier with no price at all isn't in the race
      const shared = used.some((r) => r.filter((v) => v !== null).length > 1);
      return { rows, missing, quoted, added, total, live, shared };
    }
    const lowest = (values, live) => { const v = values.filter((_, i) => live[i]); return v.length ? Math.min(...v) : null; };
    const names = (values, low, live) => sup.filter((_, i) => live[i] && values[i] === low);
    function field(value, label, on, extra) {
      const i = document.createElement("input");
      i.value = value; i.setAttribute("aria-label", label); i.autocomplete = "off";
      if (extra) i.inputMode = "decimal";
      i.oninput = () => { on(i.value); example = false; sums(); };
      return i;
    }
    function draw() {
      const head = make("tr", "", make("th", "", ""));
      head.firstChild.setAttribute("aria-label", "Line");
      sup.forEach((s, i) => head.append(make("th", "", field(s, "Name of supplier " + (i + 1), (v) => { sup[i] = v; }))));
      $("cq-head").parentNode.style.setProperty("--n", sup.length);
      $("cq-head").replaceChildren(head);
      $("cq-body").replaceChildren(...lines.map((l, r) => {
        const first = field(l[0], "What line " + (r + 1) + " is for", (v) => { l[0] = v; });
        first.placeholder = "What it is for"; first.onpaste = (e) => paste(e, r, 0);
        const tr = make("tr", "", make("td", "cq-item", first));
        sup.forEach((_, i) => {
          const f = field(l[i + 1] || "", `Line ${r + 1}, supplier ${i + 1}: price`, (v) => { l[i + 1] = v; }, true);
          f.onpaste = (e) => paste(e, r, i + 1);
          tr.append(make("td", "cq-n", f));
        });
        return tr;
      }));
      sums();
    }
    function sums() {
      const w = work(), low = lowest(w.total, w.live), paper = lowest(w.quoted, w.live);
      [...$("cq-body").rows].forEach((tr, r) => sup.forEach((_, i) => {
        const td = tr.cells[i + 1], have = w.rows[r].filter((v) => v !== null), gap = w.rows[r][i] === null && have.length > 0;
        td.className = "cq-n" + (have.length > 1 && w.rows[r][i] === Math.min(...have) ? " cq-low" : "") + (gap ? " cq-gap" : "");
        td.firstChild.placeholder = gap ? "+ " + show(Math.max(...have)) : "";
      }));
      const row = (label, values, cls, best) => {
        const th = make("th", "", label); th.scope = "row";
        const tr = make("tr", cls || "", th);
        values.forEach((v, i) => tr.append(make("td", best && best[i] ? "cq-best" : "", v)));
        return tr;
      };
      $("cq-foot").replaceChildren(row("As quoted", w.quoted.map((v) => show(v))), row("Added for lines left out", w.added.map((v, i) => w.missing[i] ? show(v) : "0")),
        row("Same work", w.total.map((v) => show(v)), "cq-sum", w.shared ? w.total.map((v, i) => w.live[i] && v === low) : null));
      const running = w.live.filter(Boolean).length;
      let say = "Type two suppliers' prices to compare them.", why = "You need at least one line that both of them priced.";
      if (running > 1 && w.shared) {
        const best = names(w.total, low, w.live), cheap = names(w.quoted, paper, w.live);
        say = best.length > 1 ? `${list(best)} cost the same for the same work.` : `${best[0] || "This supplier"} is cheapest for the same work.`;
        const trap = cheap.filter((n) => !best.includes(n)), gaps = sup.filter((_, i) => w.live[i] && w.missing[i]);
        const n = trap.length ? w.missing[sup.indexOf(trap[0])] : 0;
        const others = w.total.filter((v, i) => w.live[i] && v > low), next = others.length ? Math.min(...others) : null;
        why = trap.length ? `${trap[0]} has the lowest total, but it left out ${plural(n, "line")}.`
          : gaps.length ? `${list(gaps)} left something out. Ask for a price before you order.`
          : next !== null ? `The next one costs ${show(Math.round((next - low) * 1000) / 1000)} more, and everyone priced every line.` : "Everyone priced every line.";
      }
      $("cq-say").textContent = say;
      $("cq-why").textContent = why + (example ? " This is an example: type over it." : "");
      $("cq-xlsx").disabled = !(running > 1 && w.shared);
      $("cq-sup").disabled = sup.length >= MAX_SUP;
      $("cq-line").disabled = lines.length >= MAX_LINES;
    }
    // A block copied from a spreadsheet fills the boxes from where it is pasted.
    function paste(e, r, c) {
      const text = (e.clipboardData || window.clipboardData).getData("text");
      if (!/[\t\n]/.test(text.trim())) return;
      e.preventDefault();
      const block = text.replace(/\r/g, "").replace(/\n+$/, "").split("\n").map((x) => x.split("\t"));
      let cut = false;
      block.forEach((cells, y) => {
        if (r + y >= MAX_LINES) { cut = true; return; }
        while (lines.length <= r + y) lines.push([""]);
        cells.forEach((v, x) => {
          if (c + x > MAX_SUP) { cut = true; return; }
          while (sup.length < c + x) sup.push("Supplier " + "ABCDEF"[sup.length]);
          lines[r + y][c + x] = v.trim();
        });
      });
      example = false;
      draw();
      $("cq-msg").textContent = cut ? `Pasted what fits: this holds ${MAX_SUP} suppliers and ${MAX_LINES} lines.` : "Pasted. Check that each price sits under the right supplier.";
    }
    $("cq-line").onclick = () => { lines.push([""]); draw(); $("cq-body").lastChild.cells[0].firstChild.focus(); };
    $("cq-sup").onclick = () => { sup.push("Supplier " + "ABCDEF"[sup.length]); draw(); $("cq-head").rows[0].lastChild.firstChild.focus(); };
    $("cq-clear").onclick = () => { example = false; sup = ["Supplier A", "Supplier B", "Supplier C"]; lines = [[""], [""], [""], [""]]; draw(); $("cq-body").rows[0].cells[0].firstChild.focus(); };
    $("cq-xlsx").onclick = async () => {
      const w = work(), msg = $("cq-msg"), btn = $("cq-xlsx");
      const quotes = sup.map((s, i) => ({ supplier: { name: s.trim() || "Supplier " + (i + 1) }, items: lines.map((l, r) => ({ item_code: String(r + 1), description: (l[0] || "").trim() || "Line " + (r + 1), v: w.rows[r][i] }))
        .filter((x) => x.v !== null).map(({ v, ...x }) => ({ ...x, qty: 1, unit_price: v, amount: v })) })).filter((q) => q.items.length);
      btn.disabled = true; msg.textContent = "Making the workbook…";
      try { await workbook("/v1/export/xlsx/compare", quotes, "quote-comparison.xlsx"); msg.textContent = "Downloaded. We made the file from the figures on this page and didn't keep them."; }
      catch { msg.textContent = "The workbook didn't download. Try again in a minute."; }
      btn.disabled = false;
    };
    draw();
  }

  // ---- Tool 3: work out quantities ------------------------------------------------------------------------------
  // A small measured drawing that follows the numbers. Sizes are kept in proportion, within limits that stay readable.
  function drawing(shape, v) {
    const clamp = (x, a, b) => Math.min(b, Math.max(a, x)), ratio = (a, b) => a > 0 && b > 0 ? a / b : 1;
    const dim = (x1, y1, x2, y2, text, dx = 0, dy = 0) => {
      const a = Math.atan2(y2 - y1, x2 - x1), t = (x, y) => `M${(x - 5 * Math.cos(a + .8)).toFixed(1)} ${(y - 5 * Math.sin(a + .8)).toFixed(1)}L${(x + 5 * Math.cos(a + .8)).toFixed(1)} ${(y + 5 * Math.sin(a + .8)).toFixed(1)}`;
      return `<path class="dm" d="M${x1.toFixed(1)} ${y1.toFixed(1)}L${x2.toFixed(1)} ${y2.toFixed(1)}${t(x1, y1)}${t(x2, y2)}"/><text class="dt" x="${((x1 + x2) / 2 + dx).toFixed(1)}" y="${((y1 + y2) / 2 + dy).toFixed(1)}" text-anchor="middle">${text}</text>`;
    };
    const P = (...p) => "M" + p.map(([x, y]) => x.toFixed(1) + " " + y.toFixed(1)).join("L") + "Z";
    let s = "";
    if (shape === "box" || shape === "pit") {
      const L = 170, W = clamp(95 * ratio(v.w, v.l), 34, 120), T = shape === "pit" ? clamp(70 * v.t, 20, 74) : clamp(v.t / 5, 12, 66);
      const c = Math.cos(.44), q = Math.sin(.44), x0 = 160 - (L - W) * c / 2 - 6, y0 = 172 - (74 - T) / 3;
      const a = [x0, y0], b = [x0 + L * c, y0 - L * q], d = [x0 - W * c, y0 - W * q], e = [b[0] - W * c, b[1] - W * q], up = ([x, y]) => [x, y - T];
      s = shape === "box" ? `<path class="f2" d="${P(a, b, up(b), up(a))}"/><path class="f3" d="${P(a, d, up(d), up(a))}"/><path class="f1" d="${P(up(a), up(b), up(e), up(d))}"/>`
        : `<path class="f1" d="${P([a[0], a[1] - T + 16], [b[0] + 18, b[1] - T], [e[0], e[1] - T - 14], [d[0] - 18, d[1] - T])}"/><path class="f3" d="${P(up(b), up(e), e, b)}"/><path class="f2" d="${P(up(d), up(e), e, d)}"/><path class="f4" d="${P(a, b, e, d)}"/><path class="ol" d="${P(up(a), up(b), up(e), up(d))}M${a[0]} ${a[1]}L${a[0]} ${a[1] - T}"/>`;
      s += dim(a[0] + 9, a[1] + 15, b[0] + 9, b[1] + 15, show(v.l) + " m", 20, 15) + dim(a[0] - 9, a[1] + 15, d[0] - 9, d[1] + 15, show(v.w) + " m", -22, 15)
        + dim(b[0] + 15, b[1], b[0] + 15, b[1] - T, show(v.t) + (shape === "pit" ? " m" : " mm"), 32, 5);
    } else if (shape === "wall") {
      const L = 232, H = clamp(L * ratio(v.h, v.l) * 1.8, 48, 140), x = 32, y = 172 - H, bh = 14, bw = clamp(bh * ratio(v.bl, v.bh), 12, 44);
      let p = ""; for (let r = 0, yy = y + H - bh; yy > y - bh; r++, yy -= bh) { p += `M${x} ${Math.max(yy, y)}h${L}`; for (let xx = x + (r % 2 ? bw / 2 : bw); xx < x + L - 1; xx += bw) p += `M${xx.toFixed(1)} ${Math.max(yy, y).toFixed(1)}V${(yy + bh).toFixed(1)}`; }
      const hole = v.o > 0 ? clamp(Math.sqrt(v.o / Math.max(v.l * v.h, .01) * L * H), 0, H * .78) : 0;
      s = `<path class="f1" d="M${x} ${y}h${L}v${H}h${-L}Z"/><path class="jt" d="${p}"/>` + (hole > 8 ? `<path class="op" d="M${x + L * .62} ${y + (H - hole) / 2}h${hole}v${hole}h${-hole}Z"/>` : "") + `<path class="ol" d="M${x} ${y}h${L}v${H}h${-L}Z"/>`
        + dim(x, y + H + 16, x + L, y + H + 16, show(v.l) + " m", 0, 18) + dim(x + L + 14, y + H, x + L + 14, y, show(v.h) + " m", 24, 5);
    } else if (shape === "floor") {
      const L = 222, W = clamp(L * ratio(v.w, v.l), 60, 146), x = 34, y = 176 - W, sx = clamp(v.tl / 1000 / Math.max(v.l, .01) * L, 7, L), sy = clamp(v.tw / 1000 / Math.max(v.w, .01) * W, 7, W);
      let p = ""; for (let xx = x + sx; xx < x + L - 1; xx += sx) p += `M${xx.toFixed(1)} ${y}v${W}`; for (let yy = y + sy; yy < y + W - 1; yy += sy) p += `M${x} ${yy.toFixed(1)}h${L}`;
      s = `<path class="f1" d="M${x} ${y}h${L}v${W}h${-L}Z"/><path class="f4" d="M${x} ${y}h${Math.min(sx, L).toFixed(1)}v${Math.min(sy, W).toFixed(1)}h${-Math.min(sx, L).toFixed(1)}Z"/><path class="jt" d="${p}"/><path class="ol" d="M${x} ${y}h${L}v${W}h${-L}Z"/>`
        + dim(x, y + W + 16, x + L, y + W + 16, show(v.l) + " m", 0, 18) + dim(x + L + 14, y + W, x + L + 14, y, show(v.w) + " m", 26, 5);
    } else if (shape === "room") {
      const L = 132, W = clamp(L * ratio(v.w, v.l), 48, 132), H = clamp(v.h * 24, 44, 88), c = .86, q = .36, a = [150 - (L - W) * c / 2, 184], b = [a[0] + L * c, a[1] - L * q], d = [a[0] - W * c, a[1] - W * q], e = [b[0] - W * c, b[1] - W * q], up = ([x, y]) => [x, y - H];
      s = `<path class="f4" d="${P(a, b, e, d)}"/><path class="f1" d="${P(d, e, up(e), up(d))}"/><path class="f2" d="${P(e, b, up(b), up(e))}"/>` + (v.o > 0 ? `<path class="op" d="${P([e[0] + (b[0] - e[0]) * .5, e[1] + (b[1] - e[1]) * .5], [e[0] + (b[0] - e[0]) * .76, e[1] + (b[1] - e[1]) * .76], [e[0] + (b[0] - e[0]) * .76, e[1] + (b[1] - e[1]) * .76 - H * .66], [e[0] + (b[0] - e[0]) * .5, e[1] + (b[1] - e[1]) * .5 - H * .66])}"/>` : "")
        + dim(a[0] + 7, a[1] + 11, b[0] + 7, b[1] + 11, show(v.l) + " m", 18, 16) + dim(a[0] - 7, a[1] + 11, d[0] - 7, d[1] + 11, show(v.w) + " m", -20, 16) + dim(b[0] + 14, b[1], b[0] + 14, b[1] - H, show(v.h) + " m", 24, 5);
    } else {
      const n = clamp(Math.round(v.n), 1, 9), t = clamp(v.d / 2.6, 3, 13), gap = 116 / Math.max(n, 2);
      for (let i = 0; i < n; i++) { const y = 46 + i * gap; s += `<path class="bar" style="stroke-width:${t}" d="M34 ${y}H258"/><path class="rib" d="${Array.from({ length: 22 }, (_, k) => `M${40 + k * 10} ${y + t / 2}l4 ${-t}`).join("")}"/>`; }
      s += dim(34, 46 + (n - 1) * gap + 22, 258, 46 + (n - 1) * gap + 22, show(v.l) + " m each", 0, 18) + `<text class="dt" x="276" y="${46 + (n - 1) * gap / 2 + 5}" text-anchor="start">× ${show(v.n)}</text>`;
    }
    return `<svg viewBox="0 0 320 222" role="img" aria-label="A drawing with the sizes you typed">${s}</svg>`;
  }
  function quantityTool() {
    const picks = $("qt-picks"), fields = $("qt-fields"), fig = $("qt-fig"), out = $("qt-out"), body = $("qt-body"), msg = $("qt-msg");
    const values = {}; for (const k in JOBS) values[k] = Object.fromEntries(JOBS[k].fields.map((f) => [f[0], String(f[3])]));
    let job = "concrete", example = true;
    let bill = [{ text: "Excavation, 14 × 10 m, 1.2 m deep", unit: "m³", qty: "168", rate: "3.25" }, { text: "Blockwork, 24 × 3 m, openings taken off", unit: "m²", qty: "62.5", rate: "8.4" }];
    for (const k in JOBS) {
      const b = make("button", "", make("b", "", JOBS[k].name), make("span", "", JOBS[k].hint)); b.type = "button"; b.dataset.job = k; b.setAttribute("aria-pressed", String(k === job));
      b.onclick = () => { job = k; picks.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x === b))); form(); };
      picks.append(b);
    }
    function form() {
      fields.replaceChildren(...JOBS[job].fields.map(([k, label, unit]) => {
        const i = document.createElement("input"); i.value = values[job][k]; i.inputMode = "decimal"; i.autocomplete = "off"; i.id = "qt-" + k;
        i.oninput = () => { values[job][k] = i.value; result(); };
        const l = make("label", "", make("span", "", label), make("span", "qt-in", i, unit ? make("i", "", unit) : null)); l.htmlFor = i.id;
        return l;
      }));
      result();
    }
    const nowWork = () => { const v = {}; let gap = ""; for (const [k, label] of JOBS[job].fields) { v[k] = num(values[job][k]); if (v[k] === null) { gap = gap || label; v[k] = 0; } } return { v, gap, r: JOBS[job].work(v) }; };
    function result() {
      const { v, gap, r } = nowWork();
      fig.innerHTML = drawing(JOBS[job].shape, v);
      const ok = !gap && r.qty > 0;
      out.replaceChildren(make("strong", "", ok ? show(round(r.qty, 2)) : "–", make("i", "", " " + r.unit)), make("span", "", gap ? `Type a number for ${gap.toLowerCase()}.` : ok ? r.extra.join(". ") + "." : "These sizes come to nothing. Check the numbers."));
      $("qt-add").disabled = !ok;
    }
    function table() {
      body.replaceChildren(...bill.map((l, n) => {
        const f = (k, label, mode) => { const i = document.createElement("input"); i.value = l[k]; i.autocomplete = "off"; if (mode) i.inputMode = mode; i.setAttribute("aria-label", `Line ${n + 1}, ${label}`); i.oninput = () => { l[k] = i.value; example = false; total(); }; return i; };
        const x = make("button", "qt-x", "Remove"); x.type = "button"; x.setAttribute("aria-label", `Remove line ${n + 1}`); x.onclick = () => { bill.splice(n, 1); example = false; table(); };
        return make("tr", "", make("td", "qt-t", f("text", "description")), make("td", "n", f("qty", "quantity", "decimal")), make("td", "qt-u", l.unit), make("td", "n", f("rate", "rate", "decimal")), make("td", "n qt-a", ""), make("td", "", x));
      }));
      total();
    }
    function total() {
      let t = 0; bill.forEach((l, n) => { const q = num(l.qty), r = num(l.rate), a = q !== null && r !== null ? round(q * r) : null; t += a || 0; body.rows[n].cells[4].textContent = a === null ? "no rate" : show(a, 2); });
      $("qt-total").textContent = show(round(t), 2); $("qt-xlsx").disabled = !bill.length;
      $("qt-note").textContent = !bill.length ? "Your bill is empty. Work something out above, then add it." : example ? "An example with example rates. Type your own rates, or remove these lines." : "";
    }
    $("qt-add").onclick = () => { const { r } = nowWork(); bill.push({ text: r.text, unit: r.unit, qty: String(round(r.qty, 2)), rate: "" }); table(); msg.textContent = "Added. Type a rate for it below."; const i = body.lastChild.cells[3].firstChild; i.focus({ preventScroll: true }); body.lastChild.classList.add("is-new"); };
    $("qt-clear").onclick = () => { bill = []; example = false; table(); msg.textContent = ""; };
    $("qt-xlsx").onclick = () => saveBill($("qt-xlsx"), msg, bill.map((l) => ({ ...l, code: "", amount: "" })), null, "my-bill.xlsx");
    form(); table();
  }

  // ---- Tool 4: what changed between two versions -------------------------------------------------------------------
  function versionTool() {
    const A = "A1.1\tExcavation\tm³\t420\t3.250\t1,365.000\nA1.2\tBlinding, 75 mm\tm²\t180\t4.800\t864.000\nA1.3\tConcrete in footings\tm³\t64\t58.500\t3,744.000\nA1.4\tFormwork to footings\tm²\t96\t6.250\t600.000";
    const B = "A1.1\tExcavation\tm³\t450\t3.250\t1,462.500\nA1.2\tBlinding, 75 mm\tm²\t180\t4.800\t864.000\nA1.4\tFormwork to footings\tm²\t96\t6.750\t648.000\nA1.5\tConcrete ground beams\tm³\t28\t61.000\t1,708.000";
    const a = $("vt-a"), b = $("vt-b"), out = $("vt-body"), say = $("vt-say"), why = $("vt-why");
    const sign = (v) => v === 0 ? "0" : (v > 0 ? "+" : "−") + show(Math.abs(v), 2);
    let example = true;
    function run() {
      const x = parseBill(a.value).lines, y = parseBill(b.value).lines;
      if (!x.length || !y.length) { say.textContent = "Paste both versions to compare them."; why.textContent = "Copy the rows from Excel or the PDF, with quantity, rate and amount."; out.replaceChildren(); $("vt-tot").textContent = ""; return; }
      const d = diffBills(x, y), diff = round(d.after - d.before);
      say.textContent = diff === 0 ? "The total didn't change." : `The bill went ${diff > 0 ? "up" : "down"} by ${show(Math.abs(diff), 2)}.`;
      why.textContent = list([d.count("added") ? `${plural(d.count("added"), "line")} added` : "", d.count("removed") ? `${d.count("removed")} removed` : "", d.count("changed") ? `${d.count("changed")} changed` : ""].filter(Boolean)).replace(/^./, (c) => c.toUpperCase()) + (d.rows.every((r) => r.kind === "same") ? "Every line is the same" : "") + "." + (example ? " This is an example: paste your own two versions." : "");
      const was = (r, k) => r.kind === "changed" && r.fields.includes(k) ? make("s", "", r.was[k] || "none") : null;
      out.replaceChildren(...d.rows.map((r) => {
        const l = r.now || r.was;
        return make("tr", "vt-" + r.kind, make("td", "vt-code", l.code), make("td", "vt-text", r.reworded ? make("s", "", r.was.text) : null, l.text), make("td", "n", was(r, "qty"), l.qty), make("td", "n", was(r, "rate"), l.rate), make("td", "n", was(r, "amount"), l.amount),
          make("td", "vt-what", make("b", "", { added: "Added", removed: "Removed", changed: "Changed", same: "Same" }[r.kind]), r.kind === "same" ? null : make("span", "", sign(r.change))));
      }));
      $("vt-tot").textContent = `Before ${show(d.before, 2)}, now ${show(d.after, 2)}`;
    }
    a.value = A; b.value = B;
    a.oninput = b.oninput = () => { example = false; run(); };
    $("vt-clear").onclick = () => { example = false; a.value = b.value = ""; run(); $("vt-edit").open = true; a.focus(); };
    run();
  }

  // ---- The row of tabs above the tools --------------------------------------------------------------------------------
  function tabs(row) {
    const all = [...row.querySelectorAll("[role=tab]")];
    const pick = (t, focus) => { all.forEach((x) => { const on = x === t; x.setAttribute("aria-selected", String(on)); x.tabIndex = on ? 0 : -1; $(x.getAttribute("aria-controls")).hidden = !on; }); if (focus) t.focus(); };
    all.forEach((t, i) => {
      t.onclick = () => pick(t);
      t.onkeydown = (e) => { const d = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key]; if (d) { e.preventDefault(); pick(all[(i + d + all.length) % all.length], true); } };
    });
    const go = () => { const t = all.find((x) => "#" + x.getAttribute("aria-controls") === location.hash); if (t) { pick(t); row.scrollIntoView({ block: "start" }); } };
    window.addEventListener("hashchange", go); go();
  }

  const start = () => {
    if ($("bt")) billTool($("bt"));
    if ($("cq")) quoteTool();
    if ($("qt")) quantityTool();
    if ($("vt")) versionTool();
    document.querySelectorAll("[data-tabs]").forEach(tabs);
  };
  window.Structura = { num, places, parseBill, checkBill, diffBills, JOBS, drawing };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();

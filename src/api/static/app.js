"use strict";
const $ = id => document.getElementById(id);
let tb, schemas, confirmed = false, suggestions = [], overrides = {};
const entities = ["company_schedule_iii", "llp", "partnership", "proprietorship", "npo"];
entities.forEach(e => $("entity").add(new Option(e, e)));
function status(message) { $("status").textContent = message; }
async function response(r) {
  if (!r.ok) throw new Error(JSON.stringify(await r.json()));
  return r;
}
async function action(fn) {
  try { await fn(); } catch (e) { status(e.message); }
}
function json(body) { return {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)}; }
function enable() {
  ["suggest", "compile", "pdf", "xlsx"].forEach(id => $(id).disabled = !confirmed);
}
function invalidate() {
  confirmed = false; suggestions = []; overrides = {}; $("rows").replaceChildren();
  $("preview").textContent = ""; enable();
}
$("entity").onchange = invalidate;
$("layout").onchange = () => { confirmed = false; enable(); };
function select(values, value, change) {
  const s = document.createElement("select");
  ["", ...values].forEach(v => s.add(new Option(v || "Pending CA Review", v)));
  s.value = value || ""; s.onchange = () => change(s.value); return s;
}
function render() {
  $("rows").replaceChildren();
  const names = new Set(tb.lines.map(l => l.account_name));
  JSON.parse($("adjustments").value).forEach(a => a.lines.forEach(l => names.add(l.account_name)));
  for (const name of names) {
    const suggestion = suggestions.find(s => s.ledger_name === name);
    const m = overrides[name] ||= {head:suggestion?.head || "", sub_head:suggestion?.sub_head || "General", ca_approved:false, is_contra:false};
    const tr = document.createElement("tr");
    tr.className = !m.ca_approved && (!suggestion || suggestion.requires_review) ? "review" : "";
    const add = node => { const td = document.createElement("td"); td.append(node); tr.append(td); };
    const l = tb.lines.find(l => l.account_name === name);
    add(document.createTextNode(name + (l ? " · " + l.current_year_debit + " / " + l.current_year_credit : " · adjustment")));
    add(select(schemas[$("entity").value].heads, m.head, v => {m.head=v; m.ca_approved=false; render();}));
    add(select(schemas[$("entity").value].sub_heads, m.sub_head, v => m.sub_head=v));
    add(document.createTextNode(suggestion ? suggestion.confidence + " · " + suggestion.rationale : "Manual review required"));
    for (const flag of ["ca_approved", "is_contra"]) {
      const c = document.createElement("input"); c.type="checkbox"; c.checked=m[flag];
      c.setAttribute("aria-label", name + " " + flag);
      c.onchange=() => {m[flag]=c.checked; render();}; add(c);
    }
    $("rows").append(tr);
  }
}
$("upload").onsubmit = event => {
  event.preventDefault();
  action(async () => {
    invalidate(); status("Reading Trial Balance…");
    const data = new FormData(event.target);
    for (const [key,value] of [...data.entries()]) if (value === "") data.delete(key);
    tb = await (await response(await fetch("/ingest", {method:"POST",body:data}))).json();
    const detected = await (await response(await fetch("/detect-entity", json({trial_balance:tb})))).json();
    schemas = detected.schemas;
    if (!detected.ambiguous) $("entity").value=detected.entity_type;
    $("detection").textContent = detected.ambiguous ? "Ambiguous legal form. Select and confirm an entity." :
      detected.entity_type + " · confidence " + detected.confidence + " · " + detected.reason +
      (detected.confidence < "0.90" ? " · CA confirmation required" : "");
    $("confirm").disabled=false; status("Confirm entity and layout to continue.");
  });
};
$("confirm").onclick = () => action(async () => {
  if (!tb) throw new Error("Upload a Trial Balance first.");
  if (["company_schedule_iii","llp"].includes($("entity").value) && $("layout").value === "horizontal")
    throw new Error("Companies and LLPs require vertical layout.");
  confirmed=true; render(); enable(); status("Entity and layout confirmed. Review ledger mappings.");
});
$("suggest").onclick = () => action(async () => {
  status("Requesting mapping suggestions…");
  const ledger_context = Object.fromEntries(tb.lines.map(l => [l.account_name, "CY debit " + l.current_year_debit + ", credit " + l.current_year_credit]));
  const result = await (await response(await fetch("/suggest-mappings", json({
    ledger_context, entity_type:$("entity").value, user_id:$("user").value,
    source_doc_id:tb.lines[0].source_doc_id
  })))).json();
  suggestions=result.suggestions;
  for (const s of suggestions) if (!overrides[s.ledger_name]?.ca_approved) delete overrides[s.ledger_name];
  render(); status("Suggestions ready. Review highlighted rows.");
});
$("adjustments").onchange = () => action(async () => {if (confirmed) render();});
function body() {
  if (!confirmed) throw new Error("Confirm entity and layout first.");
  const mappings = Object.fromEntries(Object.entries(overrides).filter(([,m]) => m.head));
  return {trial_balance:tb, entity_type:$("entity").value, mappings,
    suggestions:suggestions.map(({ledger_name,head,confidence,sub_head}) => ({ledger_name,head,confidence,sub_head})),
    adjustments:JSON.parse($("adjustments").value), partners:JSON.parse($("partners").value), mode:$("mode").value};
}
$("compile").onclick = () => action(async () => {
  const result = await (await response(await fetch("/compile", json(body())))).json();
  $("preview").textContent=JSON.stringify(result,null,2);
  status("Preview compiled. Inspect Pending CA Review, warnings and reconciliation before exporting.");
});
for (const format of ["pdf","xlsx"]) $(format).onclick = () => action(async () => {
  const query = new URLSearchParams({allow_draft:$("mode").value === "draft" ? "true":"false"});
  if ($("layout").value) query.set("layout",$("layout").value);
  const r = await response(await fetch(`/export/${format}?${query}`, json(body())));
  const url = URL.createObjectURL(await r.blob()), a=document.createElement("a");
  a.href=url; a.download="financial-statements."+format; a.click();
  setTimeout(() => URL.revokeObjectURL(url),1000); status("Export downloaded.");
});

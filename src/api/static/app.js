"use strict";
const $ = id => document.getElementById(id);
const entities = ["company_schedule_iii", "llp", "partnership", "proprietorship", "npo"];
entities.forEach(e => $("entity").add(new Option(e.replaceAll("_", " "), e)));
$("entity").value = "proprietorship";
const india = new Intl.DateTimeFormat("en-CA", {timeZone:"Asia/Kolkata",year:"numeric",month:"2-digit",day:"2-digit"}).formatToParts(new Date());
const part = type => Number(india.find(p => p.type === type).value);
const year = part("year") - (part("month") < 4 ? 1 : 0);
$("fy-start").value = `${year}-04-01`; $("fy-end").value = `${year+1}-03-31`;
let tb, schemas, suggestions = [], overrides = {}, assumptions = [], revision = 0, pdfURL, pdfRevision = -1, refreshTimer;
function status(message) { $("status").textContent = message; }
async function action(fn) { try { await fn(); } catch (e) { $("mode").value="draft"; $("mode").options[1].disabled=true; status(e.message); } }
async function response(r) {
  if (!r.ok) { const data = await r.json(); throw new Error(typeof data.detail === "string" ? data.detail : "Check the entered dates, journal and ledger mappings."); }
  return r;
}
function json(body) { return {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)}; }
function enable(ready) { ["confirm","suggest","refresh","pdf","xlsx"].forEach(id => $(id).disabled = !ready); }
function select(values, value, change, placeholder) {
  const s = document.createElement("select");
  ["", ...values].forEach(v => s.add(new Option(v || placeholder, v)));
  s.value = value || ""; s.onchange = () => action(async () => {change(s.value); render(); await edited();}); return s;
}
function ledgerNames() {
  const names = new Set(tb.lines.map(l => l.account_name));
  JSON.parse($("adjustments").value).forEach(a => a.lines.forEach(l => names.add(l.account_name)));
  return [...names];
}
function subHeads(head) {
  const schema=schemas[$("entity").value];
  const partnerHead={partnership:["Partners' drawings","Partners' capital accounts","Partners' current accounts"],llp:["Contribution","Current Account"]};
  if (!(partnerHead[$("entity").value] || []).includes(head)) return schema.sub_heads;
  const names=Object.keys(JSON.parse($("partners").value) || {});
  return names.length ? names : schema.partner_names;
}
function render() {
  const names = ledgerNames(); // Validate the journal before changing the visible rows.
  $("rows").replaceChildren();
  for (const name of names) {
    const suggestion = suggestions.find(s => s.ledger_name === name);
    const m = overrides[name] ||= {head:suggestion?.head || "", sub_head:suggestion?.sub_head || "General", ca_approved:false, is_contra:false};
    const subs=subHeads(m.head);
    if(subs !== schemas[$("entity").value].sub_heads && !subs.includes(m.sub_head)) {m.sub_head=subs[0]; m.ca_approved=false;}
    const tr = document.createElement("tr"); tr.id = `ledger-${names.indexOf(name)}`;
    tr.className = !m.ca_approved ? "review" : "";
    const add = node => { const td = document.createElement("td"); td.append(node); tr.append(td); };
    const l = tb.lines.find(l => l.account_name === name);
    add(document.createTextNode(name + (l ? " · " + l.current_year_debit + " / " + l.current_year_credit : " · adjustment")));
    add(select(schemas[$("entity").value].heads, m.head, v => {m.head=v; m.ca_approved=false;}, "Select head"));
    add(select(subs, m.sub_head, v => {m.sub_head=v; m.ca_approved=false;}, "Select sub-head"));
    add(document.createTextNode(suggestion ? suggestion.confidence + " · " + suggestion.rationale : "CA classification required"));
    for (const flag of ["ca_approved", "is_contra"]) {
      const c = document.createElement("input"); c.type="checkbox"; c.checked=m[flag]; c.setAttribute("aria-label", name + " " + flag);
      c.onchange=() => action(async () => {m[flag]=c.checked; render(); await edited();}); add(c);
    }
    $("rows").append(tr);
  }
}
function body() {
  if (!tb) throw new Error("Upload a Trial Balance first.");
  tb.header.entity_name = $("entity-name").value;
  tb.header.financial_year_start = $("fy-start").value; tb.header.financial_year_end = $("fy-end").value;
  return {trial_balance:tb, entity_type:$("entity").value,
    mappings:Object.fromEntries(Object.entries(overrides).filter(([,m]) => m.head)),
    suggestions:suggestions.map(({ledger_name,head,confidence,sub_head}) => ({ledger_name,head,confidence,sub_head})),
    adjustments:JSON.parse($("adjustments").value), partners:JSON.parse($("partners").value), mode:$("mode").value, require_ca_approval:true};
}
function attention(result) {
  const items = assumptions.map(text => [text, "confirm"]);
  for (const [i, name] of ledgerNames().entries()) if (!overrides[name]?.head || !overrides[name]?.ca_approved)
    items.push([`${name} · Review classification · Choose a head and approve`, `ledger-${i}`]);
  for (const reason of result.final_ready_reasons || []) {
    const listed=ledgerNames().some(name => (!overrides[name]?.head || !overrides[name]?.ca_approved) && reason.startsWith(name+": "));
    const warning=(result.warnings || []).some(w => reason === `${w.ledger_name}: ${w.code}`);
    if(!listed && !warning) items.push([reason, reason.startsWith("Partner terms") ? "partners" : "preview"]);
  }
  for (const text of new Set((result.warnings || []).map(w => `${w.ledger_name} · ${w.code} · Review statement`))) items.push([text, "preview"]);
  $("attention").textContent = `${items.length} items need your attention`;
  $("attention-list").replaceChildren();
  for (const [text,target] of items) { const p=document.createElement("p"), a=document.createElement("a"); a.href="#"+target; a.textContent=text; p.append(a); $("attention-list").append(p); }
}
function statement(result) {
  $("preview").replaceChildren();
  const unit=document.createElement("p"); unit.textContent="Amounts in INR · rupees"; $("preview").append(unit);
  const money = value => {
    if(value == null) return "—";
    const negative=String(value).startsWith("-");
    const [whole,fraction="00"] = String(value).replace(/^-/, "").split(".");
    const grouped=whole.slice(0,-3).replace(/\B(?=(\d{2})+(?!\d))/g, ",");
    return (negative ? "−" : "") + (grouped ? grouped + "," : "") + whole.slice(-3) + "." + fraction;
  };
  for (const node of [...result.sections, result.profit_and_loss]) {
    if (!node) continue;
    const h=document.createElement("h3"); h.textContent=node.name; $("preview").append(h);
    const table=document.createElement("table"), thead=table.createTHead(), headers=thead.insertRow();
    for (const title of ["Particulars", "CY", "PY"]) { const th=document.createElement("th"); th.textContent=title; th.scope="col"; if(title!=="Particulars") th.className="amount"; headers.append(th); }
    function row(n, depth) {
      const tr=document.createElement("tr"); if(depth) tr.className="node-child";
      for (const [i, text] of [n.name,money(n.amounts.cy),money(n.amounts.py)].entries()) {
        const td=document.createElement("td"); td.textContent=text; if(i) td.className="amount"; else td.style.paddingLeft=`${6 + depth*16}px`; tr.append(td);
      }
      table.append(tr); for(const child of n.children || []) row(child, depth+1);
    }
    row(node,0); $("preview").append(table);
  }
  attention(result);
  $("mode").options[1].disabled = result.final_ready_reasons.length > 0 || assumptions.length > 0 || (result.warnings || []).length > 0 || ledgerNames().some(name => !overrides[name]?.head || !overrides[name]?.ca_approved);
}
async function compile(version) {
  const result = await (await response(await fetch("/compile", json(body())))).json();
  if (version === revision) statement(result);
  return result;
}
async function edited() {
  revision++; const version=revision;
  $("mode").value="draft"; $("mode").options[1].disabled=true;
  $("pdf-state").textContent="PDF is stale · Refresh PDF to update";
  const result=await compile(version);
  clearTimeout(refreshTimer);
  if ($("auto").checked) refreshTimer=setTimeout(() => action(refreshPDF),200);
  return result;
}
async function exported(format) {
  const query = new URLSearchParams({allow_draft:$("mode").value === "draft" ? "true":"false"});
  if ($("layout").value) query.set("layout",$("layout").value);
  return response(await fetch(`/export/${format}?${query}`, json(body())));
}
async function refreshPDF() {
  const version=revision;
  $("pdf-state").textContent="Refreshing PDF…";
  let blob;
  try { blob = await (await exported("pdf")).blob(); }
  catch(e) { $("pdf-state").textContent="PDF refresh failed · Retry Refresh PDF"; throw e; }
  if(version !== revision) return;
  const old=pdfURL; pdfURL=URL.createObjectURL(blob); pdfRevision=version;
  $("pdf-frame").src=pdfURL+"#navpanes=0&view=FitH";
  if(old) URL.revokeObjectURL(old);
  $("pdf-state").textContent="PDF is up to date";
}
async function upload(file) {
  if(!file) return;
  status("Reading Trial Balance…");
  const data=new FormData(); data.set("file",file); data.set("source_doc_id",file.name); data.set("user_id",$("user").value.trim() || "local-ca");
  let r, incoming;
  try {r=await response(await fetch("/ingest", {method:"POST",body:data})); incoming=await r.json();}
  catch(e) {status(e.message); return;}
  enable(false); $("mode").options[1].disabled=true; revision++; tb=incoming;
  suggestions=[]; overrides={}; assumptions=[]; $("mode").value="draft";
  $("adjustments").value="[]"; $("partners").value="null"; $("layout").value="";
  if(r.headers.get("X-FY-Assumed") === "true") assumptions.push("FY inferred · Confirm or edit April–March dates");
  $("entity-name").value=tb.header.entity_name; $("fy-start").value=tb.header.financial_year_start; $("fy-end").value=tb.header.financial_year_end;
  $("source").textContent="Source · " + tb.lines[0].source_doc_id;
  const detected=await (await response(await fetch("/detect-entity",json({trial_balance:tb})))).json();
  schemas=detected.schemas; $("entity").value=detected.ambiguous ? "proprietorship" : detected.entity_type;
  if(detected.ambiguous || Number(detected.confidence)<0.90) assumptions.push("Entity needs confirmation · Provisional legal form · Confirm or edit entity");
  $("detection").textContent=detected.ambiguous ? "Provisional Proprietorship · legal form not inferable" : `${detected.entity_type} · confidence ${detected.confidence} · ${detected.reason}`;
  render(); await compile(revision); enable(true); await refreshPDF(); status("Preview ready. Review attention items alongside your statement.");
}
$("upload").onsubmit=e => e.preventDefault();
$("upload").querySelector("input").onchange=e => action(() => upload(e.target.files[0]));
$("upload").ondragover=e => {e.preventDefault(); $("upload").classList.add("drag");};
$("upload").ondragleave=() => $("upload").classList.remove("drag");
$("upload").ondrop=e => {e.preventDefault(); $("upload").classList.remove("drag"); action(() => upload(e.dataTransfer.files[0]));};
for(const id of ["entity-name","fy-start","fy-end","layout","adjustments","partners"]) $(id).onchange=() => action(async () => {if(tb) {render(); await edited();}});
$("entity").onchange=() => action(async () => {
  if(!tb) return; suggestions=[]; overrides={};
  if(["company_schedule_iii","llp"].includes($("entity").value)) $("layout").value="vertical";
  render(); await edited();
});
$("confirm").onclick=() => action(async () => {const version=revision+1; const result=await edited(); if(version!==revision) return; assumptions=[]; statement(result); status("FY, entity and layout confirmed.");});
$("refresh").onclick=() => action(refreshPDF);
$("auto").onchange=() => {clearTimeout(refreshTimer); if($("auto").checked && tb && pdfRevision!==revision) action(refreshPDF);};
$("mode").onchange=() => action(async () => {revision++; await compile(revision); $("pdf-state").textContent="PDF is stale · Refresh PDF to update"; if($("auto").checked) await refreshPDF();});
$("suggest").onclick=() => action(async () => {
  const ledger_context=Object.fromEntries(tb.lines.map(l => [l.account_name,`CY debit ${l.current_year_debit}, credit ${l.current_year_credit}`]));
  const result=await (await response(await fetch("/suggest-mappings",json({ledger_context, entity_type:$("entity").value,user_id:$("user").value.trim() || "local-ca",source_doc_id:tb.lines[0].source_doc_id})))).json();
  suggestions=result.suggestions;
  for(const s of suggestions) if(!overrides[s.ledger_name]?.ca_approved) delete overrides[s.ledger_name];
  render(); await edited();
});
for(const format of ["pdf","xlsx"]) $(format).onclick=() => action(async () => {
  const url=URL.createObjectURL(await (await exported(format)).blob()), a=document.createElement("a");
  a.href=url; a.download="financial-statements."+format; a.click(); setTimeout(() => URL.revokeObjectURL(url),1000);
  status("Export downloaded.");
});

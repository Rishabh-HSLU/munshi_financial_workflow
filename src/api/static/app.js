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
let activeView = "statement";
const viewMap = new Map();
const views = ["statement", "pl", "appropriation", "cash-flow", "working-notes"];
function setStage(text) { $("diagnostics-stage").textContent = text; }
function money(value) {
  if (value == null || value === "") return "—";
  const negative = String(value).startsWith("-");
  const [whole, fraction = "00"] = String(value).replace(/^-/, "").split(".");
  const grouped = whole.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",");
  return (negative ? "−" : "") + (grouped ? grouped + "," : "") + whole.slice(-3) + "." + fraction;
}
async function track(route, response) {
  $("diagnostics-route").textContent = route.split("?")[0];
  const started = Date.now();
  try {
    const result = await response;
    const cost = result?.headers?.get?.("X-AI-Cost-INR");
    if (cost != null) $("diagnostics-cost").textContent = "₹" + money(cost);
    return result;
  } finally {
    $("diagnostics-latency").textContent = (Date.now() - started) + " ms";
  }
}
function drCrPair(data) {
  const clean = value => String(value).replaceAll(",", "").replace(/[^\d.-]/g, "");
  if (data && typeof data === "object" && !Array.isArray(data) && data.debit_sum != null && data.credit_sum != null) return [clean(data.debit_sum), clean(data.credit_sum)];
  const text = typeof data === "string" ? data : typeof data?.detail === "string" ? data.detail
    : Array.isArray(data?.detail) ? data.detail.map(error => error.msg || "").join("; ") : "";
  for (const pattern of [
    /debits?\s+(-?[\d.,]+)\s*!=\s*credits?\s+(-?[\d.,]+)/i,
    /total_dr=(-?[\d.,]+)[,\s]+total_cr=(-?[\d.,]+)/i,
    /Line totals \(Dr (-?[\d.,]+), Cr (-?[\d.,]+)\)/i,
  ]) {
    const match = text.match(pattern);
    if (match) return [clean(match[1]), clean(match[2])];
  }
  return null;
}
function exactDiff(debit, credit) {
  const values = [String(debit), String(credit)];
  const scale = Math.max(...values.map(value => (value.split(".")[1] || "").length));
  const scaled = value => {
    const negative = value.startsWith("-");
    const [whole, fraction = ""] = value.replace(/^-/, "").split(".");
    const magnitude = BigInt((whole || "0") + fraction.padEnd(scale, "0"));
    return negative ? -magnitude : magnitude;
  };
  const difference = scaled(values[0]) - scaled(values[1]);
  const digits = (difference < 0n ? -difference : difference).toString().padStart(scale + 1, "0");
  return (difference < 0n ? "-" : "") + (scale ? digits.slice(0, -scale) + "." + digits.slice(-scale) : digits);
}
function showRecovery(data) {
  const names = tb?.lines.map(line => line.account_name) || [];
  const detail = typeof data === "string" ? data
    : typeof data?.rejection_reason === "string" && data.rejection_reason ? data.rejection_reason
    : typeof data?.reason === "string" && data.reason ? data.reason
    : typeof data?.detail === "string" ? data.detail
    : Array.isArray(data?.detail) ? data.detail.map(error => error.msg || "").join("; ") : "";
  const message = caWording(detail.trim() || "The uploaded Trial Balance was rejected. Check the file and try again.", names);
  $("recovery-reason").textContent = "Why · " + message;
  const pair = drCrPair(data);
  $("recovery-diff").textContent = pair ? "Exact Dr / Cr difference · Dr " + money(pair[0]) + " − Cr " + money(pair[1]) + " = " + money(exactDiff(pair[0], pair[1])) : "";
  $("recovery-panel").hidden = false;
  setStage("Upload rejected");
  return message;
}
function applyView() {
  const preview=$("preview"), notes=$("working-notes-pane");
  if(notes) notes.hidden = activeView !== "working-notes";
  if(preview) {
    preview.hidden = activeView === "working-notes";
    for(const child of preview.children) { const view=viewMap.get(child); if(view) child.hidden = view !== activeView; }
  }
  for(const view of views) { const tab=$("tab-"+view); if(tab) tab.setAttribute("aria-selected", String(view === activeView)); }
}
function selectTab(view) { activeView=view; applyView(); }
function caWording(text,names=[]) {
  const wording=text => text.replace(/\bF6\b/gi,"Suggestion").replace(/deterministic compiler/gi,"statement checks").replace(/quarantine/gi,"pending review").replace(/abnormal_contra_sign/gi,"unexpected contra balance sign").replace(/abnormal_sign/gi,"unexpected balance sign");
  const sorted=names.filter(Boolean).sort((a,b)=>b.length-a.length);let rest=String(text),out="",buffer="";
  while(rest) {
    const name=sorted.find(n=>rest.startsWith(n));
    if(name) {out+=wording(buffer)+name;buffer="";rest=rest.slice(name.length);}
    else {buffer+=rest[0];rest=rest.slice(1);}
  }
  return out+wording(buffer);
}
function status(message) { $("status").textContent = caWording(message,tb?.lines.map(l=>l.account_name) || []); }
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
    add(document.createTextNode(suggestion ? suggestion.confidence + " · " + caWording(suggestion.rationale,names) : "CA classification required"));
    for (const flag of ["ca_approved", "is_contra"]) {
      const c = document.createElement("input"); c.type="checkbox"; c.checked=m[flag]; c.setAttribute("aria-label", name + " " + flag);
      c.onchange=() => action(async () => {m[flag]=c.checked; render(); await edited();}); add(c);
    }
    const wrapper=document.createElement("span"); wrapper.innerHTML='<button type="button" data-testid="edit-ledger">Edit ledger</button>';
    const button=wrapper.querySelector("button"); button.setAttribute("aria-controls",tr.id);
    button.onclick=()=>openEditor(tr.id,button); tr.children[0].append(button);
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
function jumpTo(target) {
  const node=$(target);
  if(!node) return;
  node.hidden=false;
  for(let parent=node.parentElement; parent; parent=parent.parentElement) {parent.hidden=false; if(parent.tagName === "DETAILS") parent.open=true;}
  const notes=$("working-notes-pane"), preview=$("preview");
  for(let current=node; current; current=current.parentElement) {
    if(current === notes) {selectTab("working-notes");break;}
    if(current === preview) {selectTab("statement");break;}
    const view=viewMap.get(current);
    if(view) {selectTab(view);break;}
  }
  node.setAttribute("tabindex","-1"); node.focus({preventScroll:true}); node.scrollIntoView({block:"center",behavior:"instant"});
}
function ledgerTarget(result,name) {
  const contains=n => n && ((!n.children && n.name===name) || (n.children || []).some(contains));
  const i=ledgerNames().indexOf(name);
  return i<0 ? "preview" : [...(result.sections || []),result.profit_and_loss].some(contains) ? `statement-ledger-${i}` : `ledger-${i}`;
}
function attentionItems(result) {
  const items=[], names=ledgerNames(), reasons=result.final_ready_reasons || [];
  const add=(group,what,why,fix,target) => items.push({group,what,why,fix,target});
  for(const text of assumptions) {
    const fy=text.startsWith("FY");
    add("FY and entity",fy ? "FY needs confirmation" : "Entity needs confirmation",
      fy ? "The Trial Balance did not supply a complete FY; April–March dates were inferred." : "The legal form is provisional or detection confidence is below 0.90.",
      "Review the header, then confirm FY / entity / layout",fy ? "fy-start" : "entity");
  }
  const pending=new Map();
  function collect(node) {
    if(!node) return;
    if(node.name && node.quarantine_reason) pending.set(node.name,[pending.get(node.name),node.quarantine_reason].filter(Boolean).join("; "));
    (node.children || []).forEach(collect);
  }
  collect(result.pending_ca_review);
  for(const name of names) {
    const mapping=overrides[name], suggestion=suggestions.find(s => s.ledger_name===name);
    const compiler=reasons.filter(r => r.startsWith(name+": ") && !(result.warnings || []).some(w => r===`${w.ledger_name}: ${w.code}`));
    if(mapping?.head && mapping.ca_approved && !pending.has(name) && !compiler.length) continue;
    let why=!mapping?.head ? "No statement head is assigned to this Trial Balance ledger." : "This classification requires explicit CA approval.";
    if(pending.get(name)) why+=" " + pending.get(name)+".";
    if(compiler.length) why+=" " + compiler.join("; ");
    if(suggestion) why+=` Suggestion confidence ${suggestion.confidence}${Number(suggestion.confidence)<0.80 ? " (below 0.80)" : ""}.` + (suggestion.rationale ? " Suggestion rationale: " + suggestion.rationale : "");
    add("Ledger classification",name+" · CA review",why,"Choose the head and sub-head, review contra treatment and explicitly approve",ledgerTarget(result,name));
  }
  for(const reason of new Set(reasons)) {
    if(names.some(name => reason.startsWith(name+": ")) || (result.warnings || []).some(w => reason===`${w.ledger_name}: ${w.code}`)) continue;
    const partner=reason.startsWith("Partner terms"), suspense=/suspense/i.test(reason);
    add("Statement checks",reason,partner ? "Partner allocation requires named ratios totaling exactly 100%." : suspense ? "Suspense must be reconciled before Final; draft pending review remains in the review metadata." : "The statement requires this check to be resolved before Final.",
      partner ? "Review partner names and ratios" : suspense ? "Review the Trial Balance and year-end adjustments" : "Review the statement and its ledger classifications",partner ? "partners" : suspense ? "adjustments" : "preview");
  }
  const seen=new Set();
  for(const w of result.warnings || []) {
    const key=JSON.stringify([w.ledger_name,w.code]); if(seen.has(key)) continue; seen.add(key);
    const why={abnormal_sign:"The ledger balance has the opposite sign to its statement head.",abnormal_contra_sign:"The contra ledger balance has the opposite sign to its expected treatment."}[w.code] || "The deterministic accounting checks flagged this ledger for CA review.";
    add("Statement checks",`${w.ledger_name} · ${{abnormal_sign:"Unexpected balance sign",abnormal_contra_sign:"Unexpected contra balance sign"}[w.code] || "Balance review"}`,why,"Review balance, classification and contra treatment",ledgerTarget(result,w.ledger_name));
  }
  for(const item of items) {item.why=caWording(item.why,names);item.what=caWording(item.what,names);}
  return items;
}
function attention(result) {
  $("badge-fy").textContent=`FY ${$("fy-start").value} to ${$("fy-end").value}`;
  $("badge-entity").textContent=$("entity-name").value+" · "+$("entity").value.replaceAll("_"," ");
  $("badge-layout").textContent="Layout · "+($("layout").value || "Entity default");
  const items=attentionItems(result);
  $("attention").textContent = `${items.length} items need your attention`;
  $("attention-list").replaceChildren();
  for(const group of new Set(items.map(item => item.group))) {
    const section=document.createElement("section"), h=document.createElement("h3"), list=document.createElement("ul");
    h.textContent=group; section.append(h,list);
    for(const item of items.filter(item => item.group===group)) {
      const li=document.createElement("li"), what=document.createElement("p"), why=document.createElement("p"), a=document.createElement("a");
      what.textContent="What · " + item.what; why.textContent="Why · " + item.why;
      a.href="#"+item.target; a.textContent="1-Click Fix · " + item.fix;
      a.onclick=e => {e.preventDefault(); jumpTo(item.target);};
      li.append(what,why,a); list.append(li);
    }
    $("attention-list").append(section);
  }
}
function statement(result) {
  $("preview").replaceChildren();
  const unit=document.createElement("p"); unit.textContent="Amounts in INR · rupees"; $("preview").append(unit); viewMap.set(unit,"statement");
  const parts=[...result.sections.map(section => [section,"statement"]), [result.profit_and_loss,"pl"], [result.appropriation,"appropriation"]];
  const filled=new Set();
  for (const [node, view] of parts) {
    if (!node) continue;
    filled.add(view);
    const h=document.createElement("h3"); h.textContent=node.name; $("preview").append(h); viewMap.set(h,view);
    const table=document.createElement("table"), thead=table.createTHead(), headers=thead.insertRow();
    for (const title of ["Particulars", "CY", "PY"]) { const th=document.createElement("th"); th.textContent=title; th.scope="col"; if(title!=="Particulars") th.className="amount"; headers.append(th); }
    function row(n, depth) {
      const tr=document.createElement("tr"); if(depth) tr.className="node-child";
      const index=ledgerNames().indexOf(n.name), leaf=!n.children && index>=0;
      if(leaf) tr.id=`statement-ledger-${index}`;
      for (const [i, text] of [n.name,money(n.amounts.cy),money(n.amounts.py)].entries()) {
        const td=document.createElement("td"); td.textContent=text; if(i) td.className="amount"; else td.style.paddingLeft=`${6 + depth*16}px`;
        if(!i && leaf) {
          const a=document.createElement("a"); a.href=`#ledger-${index}`; a.textContent=text; a.title="Review ledger classification";
          a.onclick=e => {e.preventDefault();openEditor(`ledger-${index}`,a);}; td.textContent=""; td.append(a);
        }
        tr.append(td);
      }
      table.append(tr); for(const child of n.children || []) row(child, depth+1);
    }
    row(node,0); $("preview").append(table); viewMap.set(table,view);
  }
  if(result.cash_flow) {
    const flow=result.cash_flow, section=document.createElement("section"), title=document.createElement("h3"), table=document.createElement("table");
    title.textContent="Cash Flow Statement";section.append(title,table);
    for(const [key,label] of [["profit_before_tax","Profit before tax"],["non_cash_adjustments","Non-cash and non-operating adjustments"],
      ["working_capital_changes","Working capital changes and tax refunds"],["tax_paid","Income tax paid"],["operating","Operating cash flow"],
      ["investing","Investing cash flow"],["financing","Financing cash flow"],["interest_paid","Of financing: interest paid"],
      ["investment_income_received","Of investing: interest/dividends received"],["net_change","Net change in cash"],
      ["opening_cash","Opening cash and cash equivalents"],["closing_cash","Closing cash and cash equivalents"]]) {
      const tr=table.insertRow(),labelCell=document.createElement("td"),value=document.createElement("td");
      labelCell.textContent=label;value.textContent=money(flow[key]);value.className="amount";tr.append(labelCell,value);
    }
    for(const text of [flow.note,flow.review_reason].filter(Boolean)) {const p=document.createElement("p");p.textContent=text;section.append(p);}
    $("preview").append(section); viewMap.set(section,"cash-flow"); filled.add("cash-flow");
  }
  for(const [view,text] of [["pl","No P&L section is available yet."],["appropriation","No appropriation section is available yet."],["cash-flow","No cash flow statement is available yet."]]) {
    if(filled.has(view)) continue;
    const empty=document.createElement("p"); empty.textContent=text; $("preview").append(empty); viewMap.set(empty,view);
  }
  attention(result);
  applyView();
  $("mode").options[1].disabled = result.final_ready_reasons.length > 0 || assumptions.length > 0 || (result.warnings || []).length > 0 || ledgerNames().some(name => !overrides[name]?.head || !overrides[name]?.ca_approved);
}
async function compile(version) {
  setStage("Compiling");
  const result = await (await response(await track("/compile", fetch("/compile", json(body()))))).json();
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
  return response(await track(`/export/${format}?${query}`, fetch(`/export/${format}?${query}`, json(body()))));
}
async function refreshPDF() {
  const version=revision;
  setStage("Rendering preview");
  $("pdf-state").textContent="Refreshing PDF…";
  let blob;
  try { blob = await (await exported("pdf")).blob(); }
  catch(e) { $("pdf-state").textContent="PDF refresh failed · Retry Refresh PDF"; throw e; }
  if(version !== revision) return;
  const old=pdfURL; pdfURL=URL.createObjectURL(blob); pdfRevision=version;
  $("pdf-frame").src=pdfURL+"#navpanes=0&view=FitH";
  if(old) URL.revokeObjectURL(old);
  $("pdf-state").textContent="PDF is up to date"; setStage("Ready");
}
async function upload(file) {
  if(!file) return;
  const drop=$("upload"); if(drop.classList) drop.classList.remove("retry");
  status("Reading Trial Balance…"); setStage("Ingesting file");
  const data=new FormData(); data.set("file",file); data.set("source_doc_id",file.name); data.set("user_id",$("user").value.trim() || "local-ca");
  let r, incoming;
  try {r=await track("/ingest", fetch("/ingest", {method:"POST",body:data})); incoming=await r.json();}
  catch(e) {showRecovery(e.message); status(e.message); return;}
  if(!r.ok) {status(showRecovery(incoming)); return;}
  $("recovery-panel").hidden=true;
  enable(false); $("mode").options[1].disabled=true; revision++; tb=incoming;
  suggestions=[]; overrides={}; assumptions=[]; $("mode").value="draft";
  $("adjustments").value="[]"; $("partners").value="null"; $("layout").value="";
  if(r.headers?.get?.("X-FY-Assumed") === "true") assumptions.push("FY inferred · Confirm or edit April–March dates");
  $("entity-name").value=tb.header.entity_name; $("fy-start").value=tb.header.financial_year_start; $("fy-end").value=tb.header.financial_year_end;
  $("source").textContent="Source · " + tb.lines[0].source_doc_id;
  setStage("Detecting entity");
  const detected=await (await response(await track("/detect-entity", fetch("/detect-entity",json({trial_balance:tb}))))).json();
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
for(const view of views) $("tab-"+view).onclick=() => selectTab(view);
$("recovery-retry").onclick=() => {
  const input=$("upload").querySelector("input");
  input.value="";
  const drop=$("upload"); if(drop.classList) drop.classList.add("retry");
  if(input.focus) input.focus();
  if(drop.scrollIntoView) drop.scrollIntoView({block:"center",behavior:"smooth"});
  status("Choose or drop a corrected Trial Balance to retry.");
};
$("recovery-override").onclick=() => {
  $("recovery-panel").hidden=true;
  status(tb ? "Upload rejected · previous statement retained." : "Recovery panel dismissed. Drop a corrected Trial Balance to begin.");
};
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
  setStage("Suggesting mappings");
  const ledger_context=Object.fromEntries(tb.lines.map(l => [l.account_name,`CY debit ${l.current_year_debit}, credit ${l.current_year_credit}`]));
  const r=await track("/suggest-mappings", fetch("/suggest-mappings",json({ledger_context, entity_type:$("entity").value,user_id:$("user").value.trim() || "local-ca",source_doc_id:tb.lines[0].source_doc_id})));
  const result=await (await response(r)).json();
  suggestions=result.suggestions;
  for(const s of suggestions) if(!overrides[s.ledger_name]?.ca_approved) delete overrides[s.ledger_name];
  render(); await edited(); setStage("Ready");
});
for(const format of ["pdf","xlsx"]) $(format).onclick=() => action(async () => {
  const url=URL.createObjectURL(await (await exported(format)).blob()), a=document.createElement("a");
  a.href=url; a.download="financial-statements."+format; a.click(); setTimeout(() => URL.revokeObjectURL(url),1000);
  status("Export downloaded.");
});

function openEditor(id, opener) {
  const editor=$(id); editor.hidden=false; jumpTo(id);
  const field=editor.querySelector("input,select,textarea,button"); if(field) field.focus();
  editor.onkeydown=e=>{if(e.key==="Escape") {e.preventDefault();if(!id.startsWith("ledger-")) editor.hidden=true;opener.focus();}};
}
for(const name of ["fy","entity","layout"]) $("badge-"+name).onclick=()=>openEditor("editor-"+name,$("badge-"+name));
let journalSequence=0;
function journalEntry(purpose, text, type="accrual_provision") {
  if(!["depreciation","accrual_provision","deferred_tax"].includes(type)) throw new Error("Choose an adjustment type.");
  if(!purpose.trim()) throw new Error("A written purpose is required.");
  const lines=JSON.parse(text);
  if(!Array.isArray(lines) || !lines.length) throw new Error("Enter non-zero balanced journal lines.");
  const values=[];
  for(const line of lines) {
    if(typeof line.account_name!=="string" || !line.account_name.trim()) throw new Error("Each line requires a ledger name.");
    for(const side of ["debit","credit"]) {
      if(typeof line[side]!=="string" || !/^\d+(?:\.\d+)?$/.test(line[side])) throw new Error("Amounts must be non-negative decimal strings.");
      values.push(line[side]);
    }
  }
  const scale=Math.max(...values.map(v=>(v.split(".")[1] || "").length));
  const exact=v=>{const [whole,fraction=""]=v.split(".");return BigInt(whole+fraction.padEnd(scale,"0"));};
  let total=0n,nonzero=false;
  for(const line of lines) {
    const dr=exact(line.debit),cr=exact(line.credit);
    if(dr && cr) throw new Error("Use only one side per journal line.");
    total+=dr-cr; nonzero ||= !!(dr || cr);
  }
  if(!nonzero) throw new Error("Enter a non-zero journal.");
  if(total!==0n) throw new Error("The journal must be balanced exactly.");
  return {adjustment_id:"year-end-"+Date.now()+"-"+(++journalSequence),adjustment_type:type,source:"human",purpose:purpose.trim(),lines};
}
$("add-adjustment").onclick=()=>{
  if(!tb) {status("Upload a Trial Balance first.");return;}
  $("journal-purpose").value="";$("journal-lines").value="[]";$("journal-error").textContent="";
  openEditor("journal-editor",$("add-adjustment"));
};
$("cancel-journal").onclick=()=>{$("journal-editor").hidden=true;$("add-adjustment").focus();};
let savingJournal=false;
$("save-journal").onclick=async ()=>{
  if(savingJournal) return;
  try {
    const entry=journalEntry($("journal-purpose").value,$("journal-lines").value,$("journal-type").value);
    const adjustments=[...JSON.parse($("adjustments").value),entry];
    savingJournal=true;$("save-journal").disabled=true;
    const version=revision, candidate={...body(),mode:"draft",adjustments};
    await response(await track("/compile", fetch("/compile",json(candidate))));
    if(version!==revision) throw new Error("The statement changed. Review and save again.");
    $("adjustments").value=JSON.stringify(adjustments); render(); await edited();
    $("journal-editor").hidden=true;$("add-adjustment").focus();status("Year-end adjustment saved.");
  } catch(e) {$("journal-error").textContent=e.message;}
  finally {savingJournal=false;$("save-journal").disabled=false;}
};

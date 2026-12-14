"use strict";

(function () {
  const ENTITIES = [
    { id: "company_schedule_iii", label: "Company · Schedule III Div I" },
    { id: "llp", label: "LLP · Statement of Account" },
    { id: "partnership", label: "Partnership Firm" },
    { id: "proprietorship", label: "Proprietorship" },
    { id: "npo", label: "NPO / Trust / Institution" },
  ];
  const ENTITY_LABEL = Object.fromEntries(ENTITIES.map(e => [e.id, e.label]));
  const PARTNER_HEADS = {
    partnership: ["Partners' drawings", "Partners' capital accounts", "Partners' current accounts"],
    llp: ["Contribution", "Current Account"],
  };

  const state = {
    booksMode: false,
    view: "dashboard", // 'dashboard' | 'workspace' | 'triage'
    splitPct: 41,
    filterStatus: "all",
    searchQuery: "",
    activeJobId: null,
    leftTab: "inspect", // 'inspect' | 'adjustments' | 'settings' | 'signoff'
    rightTab: "bs", // 'bs' | 'pl' | 'appropriation' | 'cf' | 'notes' | 'pdf'
    showAutoMatched: false,
    unitMode: "rupees", // 'rupees' | 'lakhs' | 'crores'
    selectedHead: null, // statement node name clicked on Right Pane
    selectedCfRow: null, // { key, label } clicked on Cash Flow tab
    quickLedgerSearch: "",
    costInr: "0.00",
    userId: "local-ca",
    uploadBoxes: [{ id: "box-1", label: "Company 1", files: [], conflict: null }],
    activeUploadBoxId: "box-1",
    jobs: [], // live ingested pipelines in memory
    jvForm: {
      type: "accrual_provision",
      drAccount: "",
      crAccount: "",
      amount: "",
      purpose: "",
    },
    jvSeq: 0,
    triage: {
      exceptions: [],
      draft: null,
      activeTab: "bank_cash",
      postingDate: "2026-03-31",
      rowEdits: {},
      batchEdits: {},
      postedResult: null,
      loading: false,
      error: "",
    },
  };

  const TRIAGE_TABS = [
    { id: "bank_cash", label: "Bank / Cash" },
    { id: "gst", label: "GST" },
    { id: "tds_26as", label: "26AS / AIS" },
    { id: "msme_43bh", label: "MSME 43B(h)" },
  ];

  const TRIAGE_LEDGER_HEADS = [
    "Cash in Hand",
    "Drawings",
    "Bank Charges",
    "Input GST",
    "Output GST",
    "TDS Receivable",
    "Income",
    "MSME 43B(h)",
    "Office Cash",
    "Office Petty Cash",
    "Partner Drawings",
    "Bank Account",
    "GST Payable",
    "TDS Payable",
    "Sundry Creditors",
  ];

  function esc(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function caWording(text, names = []) {
    const clean = t => t
      .replace(/AI PDF extraction returned invalid JSON.*/gi, "Could not read the trial balance. Try a clearer PDF or an Excel file.")
      .replace(/\bJSON\b/gi, "file format")
      .replace(/\bHTTP\s*422\b|\b422 Unprocessable (?:Entity|Content)\b/gi, "Check the entries")
      .replace(/\bStage 00\b/gi, "Books")
      .replace(/\btriage(?: cockpit)?\b/gi, "review")
      .replace(/\bcockpit\b/gi, "workspace")
      .replace(/\bF6\b/gi, "Suggestion")
      .replace(/deterministic compiler/gi, "statement checks")
      .replace(/quarantine/gi, "pending review")
      .replace(/abnormal_contra_sign/gi, "unexpected contra balance sign")
      .replace(/abnormal_sign/gi, "unexpected balance sign");
    const sorted = names.filter(Boolean).sort((a, b) => b.length - a.length);
    let rest = String(text ?? ""), out = "", buf = "";
    while (rest) {
      const hit = sorted.find(n => rest.startsWith(n));
      if (hit) { out += clean(buf) + hit; buf = ""; rest = rest.slice(hit.length); }
      else { buf += rest[0]; rest = rest.slice(1); }
    }
    return out + clean(buf);
  }

  function formatIndianNumber(valStr, decimals = 2) {
    const neg = valStr.startsWith("-");
    const raw = valStr.replace(/^-/, "");
    const [wholeRaw, fracRaw = ""] = raw.split(".");
    const whole = wholeRaw || "0";
    const grouped = whole.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",");
    const intPart = (grouped ? grouped + "," : "") + whole.slice(-3);
    const frac = decimals > 0 ? "." + fracRaw.padEnd(decimals, "0").slice(0, decimals) : "";
    return neg ? `(${intPart}${frac})` : `${intPart}${frac}`;
  }

  function formatMoney(value, unit = state.unitMode) {
    if (value == null || value === "") return "—";
    const str = String(value).trim();
    if (!/^-?\d+(?:\.\d+)?$/.test(str)) return str;
    if (unit === "rupees") {
      return formatIndianNumber(str, 2);
    }
    const num = Number(str);
    if (!Number.isFinite(num)) return str;
    const divisor = unit === "crores" ? 10000000 : 100000;
    const scaled = (num / divisor).toFixed(2);
    return formatIndianNumber(scaled, 2);
  }

  function formatCompactINR(decimalStr) {
    const num = Math.abs(Number(decimalStr || 0));
    if (!Number.isFinite(num)) return "₹0";
    if (num >= 10000000) return `₹${(num / 10000000).toFixed(2)} Cr`;
    if (num >= 100000) return `₹${(num / 100000).toFixed(2)} L`;
    return `₹${formatIndianNumber(String(decimalStr || "0"), 2)}`;
  }

  function exactSumDecimals(values) {
    const clean = values.map(v => String(v ?? "0").trim()).filter(v => /^-?\d+(?:\.\d+)?$/.test(v));
    if (!clean.length) return "0.00";
    const scale = Math.max(2, ...clean.map(v => (v.split(".")[1] || "").length));
    let total = 0n;
    for (const v of clean) {
      const neg = v.startsWith("-");
      const [w, f = ""] = v.replace(/^-/, "").split(".");
      const mag = BigInt((w || "0") + f.padEnd(scale, "0"));
      total += neg ? -mag : mag;
    }
    const neg = total < 0n;
    const digits = (neg ? -total : total).toString().padStart(scale + 1, "0");
    return (neg ? "-" : "") + digits.slice(0, -scale) + "." + digits.slice(-scale);
  }

  function exactDiff(a, b) {
    const negB = String(b).startsWith("-") ? String(b).slice(1) : "-" + String(b);
    return exactSumDecimals([a, negB]);
  }

  function drCrPair(data) {
    const clean = v => String(v).replaceAll(",", "").replace(/[^\d.-]/g, "");
    if (data && typeof data === "object" && !Array.isArray(data) && data.debit_sum != null && data.credit_sum != null) {
      return [clean(data.debit_sum), clean(data.credit_sum)];
    }
    const text = typeof data === "string" ? data : typeof data?.detail === "string" ? data.detail
      : Array.isArray(data?.detail) ? data.detail.map(e => e.msg || "").join("; ") : "";
    for (const pat of [
      /debits?\s+(-?[\d.,]+)\s*!=\s*credits?\s+(-?[\d.,]+)/i,
      /total_dr=(-?[\d.,]+)[,\s]+total_cr=(-?[\d.,]+)/i,
      /Line totals \(Dr (-?[\d.,]+), Cr (-?[\d.,]+)\)/i,
    ]) {
      const m = text.match(pat);
      if (m) return [clean(m[1]), clean(m[2])];
    }
    return null;
  }

  function showToast(msg, tone = "") {
    const box = document.getElementById("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${tone}`;
    el.textContent = caWording(msg);
    box.append(el);
    setTimeout(() => el.remove(), 3400);
  }

  function openModal(title, subtitle, bodyHtml, confirmLabel, onConfirm) {
    const backdrop = document.getElementById("modalBackdrop");
    document.getElementById("modalTitle").textContent = title;
    document.getElementById("modalSubtitle").textContent = subtitle;
    document.getElementById("modalBody").innerHTML = bodyHtml;
    const btn = document.getElementById("modalConfirmBtn");
    if (confirmLabel) {
      btn.hidden = false;
      btn.textContent = confirmLabel;
      btn.onclick = () => { closeModal(); if (onConfirm) onConfirm(); };
    } else {
      btn.hidden = true;
    }
    backdrop.hidden = false;
  }

  function closeModal() {
    document.getElementById("modalBackdrop").hidden = true;
  }

  function updateCost(resp) {
    const cost = resp?.headers?.get?.("X-AI-Cost-INR");
    if (cost != null) {
      state.costInr = cost;
      const pill = document.getElementById("costPill");
      if (pill) pill.textContent = "AI cost ₹" + formatIndianNumber(cost, 2);
    }
  }

  async function apiJson(resp) {
    updateCost(resp);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const msg = typeof data.detail === "string"
        ? data.detail
        : Array.isArray(data.detail)
          ? data.detail.map(e => e.msg || "").join("; ")
          : "Request failed. Check your inputs and try again.";
      const err = new Error(msg);
      err.payload = data;
      throw err;
    }
    return data;
  }

  function postJson(payload) {
    return {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    };
  }

  function getJob(id = state.activeJobId) {
    return state.jobs.find(j => j.id === id) || null;
  }

  function jobLedgerNames(job) {
    if (!job?.tb) return [];
    const names = new Set(job.tb.lines.map(l => l.account_name));
    (job.adjustments || []).forEach(a => (a.lines || []).forEach(l => names.add(l.account_name)));
    return [...names];
  }

  function jobSubHeads(job, head) {
    const schema = job.schemas?.[job.entityType];
    if (!schema) return ["General"];
    if (!(PARTNER_HEADS[job.entityType] || []).includes(head)) return schema.sub_heads;
    const partnerNames = Object.keys(job.partners || {});
    return partnerNames.length ? partnerNames : (schema.partner_names || schema.sub_heads);
  }

  function ensureMappings(job) {
    const names = jobLedgerNames(job);
    for (const name of names) {
      const s = (job.suggestions || []).find(item => item.ledger_name === name);
      if (!job.mappings[name]) {
        job.mappings[name] = {
          head: s?.head || "",
          sub_head: s?.sub_head || "General",
          ca_approved: false,
          is_contra: false,
        };
      }
      const m = job.mappings[name];
      const subs = jobSubHeads(job, m.head);
      if (subs.length && !subs.includes(m.sub_head)) {
        m.sub_head = subs[0];
      }
    }
  }

  function buildCompilePayload(job, modeOverride = null) {
    const cleanMappings = Object.fromEntries(
      Object.entries(job.mappings || {}).filter(([, m]) => m && m.head)
    );
    return {
      trial_balance: job.tb,
      entity_type: job.entityType,
      mappings: cleanMappings,
      suggestions: (job.suggestions || []).map(({ ledger_name, head, confidence, sub_head }) => ({
        ledger_name,
        head,
        confidence: String(confidence),
        sub_head: sub_head || "General",
      })),
      adjustments: job.adjustments || [],
      partners: job.partners || null,
      mode: modeOverride || job.mode || "draft",
      require_ca_approval: true,
    };
  }

  function collectPendingReasons(node, out = new Map()) {
    if (!node) return out;
    if (node.name && node.quarantine_reason) {
      out.set(node.name, [out.get(node.name), node.quarantine_reason].filter(Boolean).join("; "));
    }
    (node.children || []).forEach(c => collectPendingReasons(c, out));
    return out;
  }

  function jobAttentionCount(job) {
    if (!job || job.status === "blocked" || !job.tb) return 0;
    const names = jobLedgerNames(job);
    const pending = collectPendingReasons(job.statement?.pending_ca_review);
    let count = (job.assumptions || []).length;
    for (const name of names) {
      const m = job.mappings[name];
      if (!m?.head || !m.ca_approved || pending.has(name)) count += 1;
    }
    count += (job.statement?.warnings || []).length;
    return count;
  }

  function recomputeJobStatus(job) {
    if (!job || job.status === "blocked") return;
    const names = jobLedgerNames(job);
    const allApproved = names.length > 0 && names.every(n => job.mappings[n]?.head && job.mappings[n]?.ca_approved);
    const ready = Boolean(
      job.statement?.is_final_ready &&
      allApproved &&
      !(job.assumptions || []).length &&
      !(job.statement?.warnings || []).length
    );
    job.canFinal = ready;
    job.status = ready ? "ready" : "needs_review";
  }

  async function compileJob(job) {
    if (!job?.tb) return;
    ensureMappings(job);
    job.revision = (job.revision || 0) + 1;
    const ver = job.revision;
    job.pdfStale = true;
    const resp = await fetch("/compile", postJson(buildCompilePayload(job, "draft")));
    const result = await apiJson(resp);
    if (ver !== job.revision) return;
    job.statement = result;
    recomputeJobStatus(job);
    render();
  }

  async function refreshJobPdf(job) {
    if (!job?.tb) return;
    const query = new URLSearchParams({
      allow_draft: job.mode === "final" && job.canFinal ? "false" : "true",
      unit: state.unitMode,
    });
    if (job.layout) query.set("layout", job.layout);
    const format = "pdf";
    const resp = await fetch(`/export/${format}?${query}`, postJson(buildCompilePayload(job, job.mode === "final" && job.canFinal ? "final" : "draft")));
    updateCost(resp);
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(typeof data.detail === "string" ? data.detail : "Could not render PDF.");
    }
    const blob = await resp.blob();
    if (job.pdfUrl) URL.revokeObjectURL(job.pdfUrl);
    job.pdfUrl = URL.createObjectURL(blob);
    job.pdfStale = false;
    render();
  }

  async function downloadJobExport(job, format) {
    if (!job?.tb) return;
    const useFinal = job.mode === "final" && job.canFinal;
    const query = new URLSearchParams({
      allow_draft: useFinal ? "false" : "true",
      unit: state.unitMode,
    });
    if (job.layout) query.set("layout", job.layout);
    const resp = await fetch(`/export/${format}?${query}`, postJson(buildCompilePayload(job, useFinal ? "final" : "draft")));
    updateCost(resp);
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(typeof data.detail === "string" ? data.detail : `Export ${format.toUpperCase()} failed.`);
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const safeName = (job.tb.header.entity_name || "financial-statements").replace(/[^a-z0-9]+/gi, "_");
    a.href = url;
    a.download = `${safeName}.${format}`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`Downloaded ${safeName}.${format}`, "emerald");
  }

  async function suggestJobMappings(job, { silent = false } = {}) {
    if (!job?.tb) return;
    job.suggesting = true;
    render();
    try {
      const ledger_context = Object.fromEntries(
        job.tb.lines.map(l => [l.account_name, `CY debit ${l.current_year_debit}, credit ${l.current_year_credit}`])
      );
      const resp = await fetch("/suggest-mappings", postJson({
        ledger_context,
        entity_type: job.entityType,
        user_id: state.userId || "local-ca",
        source_doc_id: job.tb.lines[0]?.source_doc_id || job.fileName,
      }));
      const data = await apiJson(resp);
      job.suggestions = data.suggestions || [];
      for (const s of job.suggestions) {
        if (!job.mappings[s.ledger_name]?.ca_approved) {
          job.mappings[s.ledger_name] = {
            head: s.head || "",
            sub_head: s.sub_head || "General",
            ca_approved: false,
            is_contra: false,
          };
        }
      }
      await compileJob(job);
      if (!silent) showToast(`Applied ${job.suggestions.length} mapping suggestions for CA review.`, "emerald");
    } catch (err) {
      if (silent) {
        await compileJob(job);
      } else {
        showToast(err.message, "amber");
      }
    } finally {
      job.suggesting = false;
      render();
    }
  }

  async function ingestSingleFile(file) {
    const fd = new FormData();
    fd.set("file", file);
    fd.set("source_doc_id", file.name);
    fd.set("user_id", state.userId || "local-ca");
    const resp = await fetch("/ingest", { method: "POST", body: fd });
    const fyAssumed = resp.headers?.get?.("X-FY-Assumed") === "true";
    try {
      const tb = await apiJson(resp);
      return { ok: true, fileName: file.name, sourceFile: file, tb, fyAssumed };
    } catch (err) {
      return { ok: false, fileName: file.name, sourceFile: file, error: err.message, payload: err.payload };
    }
  }

  async function launchJobFromIngest(ingested) {
    const id = `job-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    if (!ingested.ok) {
      const draft = ingested.payload?.review_draft || null;
      const pair = drCrPair(ingested.payload || ingested.error);
      const isCaReview = draft && draft.status === "needs_ca_review" && Array.isArray(draft.rows) && draft.rows.length > 0;
      const isHardBlock = draft && draft.status === "hard_integrity_block";
      const sourcePdfUrl = ingested.sourceFile && /\.pdf$/i.test(ingested.fileName || "")
        ? URL.createObjectURL(ingested.sourceFile)
        : null;
      const firstFlagPage = draft?.flagged_rows?.[0]?.page_number || draft?.rows?.[0]?.page_number || 1;
      const jobObj = {
        id,
        clientName: (draft?.entity_name || ingested.fileName.replace(/\.[^/.]+$/, "")),
        fileName: ingested.fileName,
        sourceFile: ingested.sourceFile || null,
        sourcePdfUrl,
        entityType: "proprietorship",
        status: isCaReview ? "ca_review" : "blocked",
        hardIntegrityBlock: Boolean(isHardBlock),
        blockReason: caWording(draft?.plain_english_summary || ingested.error),
        uploadError: ingested.error,
        blockDiff: draft?.diff != null ? String(draft.diff) : (pair ? exactDiff(pair[0], pair[1]) : null),
        reviewDraft: draft,
        reviewRows: isCaReview ? draft.rows.map(r => ({
          row_index: r.row_index,
          page_number: r.page_number || 1,
          account_name: r.account_name || "",
          debit: r.debit && r.debit !== "0" ? String(r.debit) : "0",
          credit: r.credit && r.credit !== "0" ? String(r.credit) : "0",
          needs_side_choice: Boolean(r.needs_side_choice),
          flagged: Boolean(r.flagged),
          flag_reason: r.flag_reason || null,
        })) : [],
        reviewPage: firstFlagPage,
        tb: null,
        statement: null,
        mappings: {},
        suggestions: [],
        adjustments: [],
        partners: null,
        assumptions: [],
        mode: "draft",
        layout: "",
      };
      state.jobs.unshift(jobObj);
      if (isCaReview) {
        state.activeJobId = id;
        state.view = "workspace";
        showToast("CA review needed — fix highlighted rows alongside the PDF to compile.", "amber");
      } else if (isHardBlock) {
        openModal(
          "Accounting integrity block · Cannot compile",
          jobObj.fileName,
          `<div style="padding:12px 14px;border-radius:8px;background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;font-weight:500;">${esc(jobObj.blockReason)}</div>`,
          null,
          null
        );
      }
      render();
      return;
    }

    const tb = ingested.tb;
    const sumDr = exactSumDecimals(tb.lines.map(l => l.current_year_debit));
    const hasPY = tb.lines.some(l => l.previous_year_debit != null);
    const job = {
      id,
      clientName: tb.header.entity_name,
      fileName: ingested.fileName,
      entityType: "proprietorship",
      status: "processing",
      tb,
      sumDr,
      hasPY,
      schemas: null,
      statement: null,
      mappings: {},
      suggestions: [],
      adjustments: [],
      partners: null,
      assumptions: ingested.fyAssumed ? ["FY inferred — confirm April–March dates in Settings."] : [],
      mode: "draft",
      layout: "",
      pdfUrl: null,
      pdfStale: true,
      canFinal: false,
      revision: 0,
    };
    state.jobs.unshift(job);
    render();

    try {
      const detResp = await fetch("/detect-entity", postJson({ trial_balance: tb }));
      const det = await apiJson(detResp);
      job.schemas = det.schemas;
      job.entityType = det.ambiguous ? "proprietorship" : det.entity_type;
      if (det.ambiguous || Number(det.confidence) < 0.90) {
        job.assumptions.push("Entity type is provisional — confirm in Settings.");
      }
      if (["company_schedule_iii", "llp"].includes(job.entityType)) {
        job.layout = "vertical";
      }
      await suggestJobMappings(job, { silent: true });
      showToast(`${job.clientName} auto-mapped and ready for review.`, "emerald");
    } catch (err) {
      job.status = "blocked";
      job.blockReason = caWording(err.message);
      render();
      showToast(err.message, "amber");
    }
  }

  async function handleBoxUpload(boxId, fileList) {
    const box = state.uploadBoxes.find(b => b.id === boxId);
    if (!box || !fileList?.length) return;
    const files = Array.from(fileList);
    box.files = files.map(f => ({ fileName: f.name }));
    box.loading = true;
    render();

    // Run real /ingest calls in parallel for all files dropped in this box
    const results = await Promise.all(files.map(ingestSingleFile));
    box.loading = false;

    const succeeded = results.filter(r => r.ok);
    const failed = results.filter(r => !r.ok);

    // Group successful files by detected entity_name from /ingest
    const byCompany = new Map();
    for (const r of succeeded) {
      const key = (r.tb.header.entity_name || "Unknown Company").trim();
      const norm = key.toLowerCase();
      if (!byCompany.has(norm)) {
        byCompany.set(norm, { name: key, shortName: key.split(/\s+/).slice(0, 2).join(" "), items: [] });
      }
      byCompany.get(norm).items.push(r);
    }

    // Launch any rejected files directly as Blocked rows so CA sees exact Dr-Cr diff
    for (const f of failed) await launchJobFromIngest(f);

    const groups = [...byCompany.values()];
    if (groups.length > 1) {
      box.conflict = { companies: groups };
      render();
      openModal(
        "Multiple companies detected in one box",
        `${box.label} contains files from ${groups.length} different companies. Close this dialog to review below the box, or split them now.`,
        groups.map(g => `
          <div style="padding:10px 12px;border-radius:7px;background:#fafaf9;border:1px solid #e7e5e4;display:flex;justify-content:space-between;align-items:center;gap:10px;">
            <div>
              <div style="font-weight:600;color:#1c1917;">${esc(g.name)}</div>
              <div class="mono-num" style="font-size:11px;color:#78716c;">${esc(g.items.map(i => i.fileName).join(", "))}</div>
            </div>
            <span style="font-size:11px;color:#78716c;">${g.items.length} file</span>
          </div>
        `).join(""),
        "Separate companies",
        () => resolveConflictSplit(box.id)
      );
      return;
    }

    // Single company — launch cleanly and reset box
    if (groups.length === 1) {
      for (const item of groups[0].items) await launchJobFromIngest(item);
    }
    box.files = [];
    box.conflict = null;
    render();
  }

  async function resolveConflictSplit(boxId) {
    const box = state.uploadBoxes.find(b => b.id === boxId);
    if (!box?.conflict) return;
    const groups = box.conflict.companies;
    box.files = [];
    box.conflict = null;
    render();
    for (const g of groups) {
      for (const item of g.items) await launchJobFromIngest(item);
    }
    showToast(`Split into ${groups.length} companies.`, "emerald");
  }

  async function resolveConflictKeep(boxId, keepIdx) {
    const box = state.uploadBoxes.find(b => b.id === boxId);
    if (!box?.conflict) return;
    const chosen = box.conflict.companies[keepIdx];
    box.files = [];
    box.conflict = null;
    render();
    if (chosen) {
      for (const item of chosen.items) await launchJobFromIngest(item);
      showToast(`Kept ${chosen.name} for review.`, "emerald");
    }
  }

  // PAGE 1: Multi-Client Batch Dashboard
  function saveBooksFile(blob, name) {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  async function closeBooks(payload, decisions = {}, posting_date = null) {
    const response = await fetch("/api/books/close-and-compile", postJson({...payload, decisions, posting_date}));
    let data;
    try {
      data = await apiJson(response);
    } catch (error) {
      const draft = error.payload?.review_draft;
      if (response.status !== 422 || !draft) throw error;
      state.triage = {
        books: payload, draft, exceptions: error.payload.exceptions,
        activeTab: Object.keys(draft.tabs).find(key => draft.tabs[key].items.length),
        postingDate: payload.books.period_end, rowEdits: {}, batchEdits: {},
        loading: false, postedResult: null, error: "",
      };
      state.view = "triage";
      render();
      document.querySelector(".triage-ledger-input")?.focus();
      return;
    }
    const tb = data.trial_balance;
    const job = {
      id: crypto.randomUUID(), clientName: tb.header.entity_name, fileName: "Books · " + payload.books.period_end,
      entityType: data.entity_type, tb, sumDr: exactSumDecimals(tb.lines.map(l => l.current_year_debit)),
      hasPY: false, schemas: data.schemas, statement: data.statement, mappings: data.mappings,
      suggestions: [], adjustments: [], partners: data.partners, mode: "draft", layout: "",
      assumptions: data.triage.client_queries ? [data.triage.client_queries] : [],
      pdfUrl: null, pdfStale: true, revision: 0, books: data,
    };
    ensureMappings(job);
    recomputeJobStatus(job);
    state.jobs.unshift(job);
    Object.assign(state, {activeJobId: job.id, view: "workspace", leftTab: "inspect", rightTab: "bs",
      selectedHead: null, selectedCfRow: null, quickLedgerSearch: ""});
    if (state.triage.books === payload) {
      state.triage.loading = false;
      state.triage.postedResult = data.triage;
      state.triage.books = null;
      state.triage.closed = true;
      state.triage.jobId = job.id;
    }
    render();
  }

  function renderBooksTab(job) {
    const data = job.books;
    const notice = job.revision ? "<p>These figures reflect the original books before workspace edits.</p>" : "";
    if (state.rightTab === "cma") {
      const rows = [["DSCR", "dscr"], ["Current Ratio", "current_ratio"], ["TOL/TNW", "tol_tnw"],
        ["Debt/Equity", "debt_equity"], ["Tandon II MPBF (₹)", "tandon_ii"], ["Nayak MPBF (₹)", "nayak"]];
      const years = data.spread.years;
      return `<div class="paper-sheet books-paper"><h2>Bank Loan (CMA)</h2>
        <button id="downloadCma" class="btn btn-primary">Download 6-Form CMA Excel</button>
        ${notice}<p>Based on supplied annual figures. Blank cells indicate unavailable ratios or limits.</p>
        <div class="stmt-table-wrap"><table class="stmt-table"><thead><tr><th>Measure</th>
          ${years.map(y => `<th class="num-col">FY ${esc(y.inputs.year)}<br>${esc(y.inputs.kind)}</th>`).join("")}
        </tr></thead><tbody>${rows.map(([label, key]) => `<tr><td>${label}</td>
          ${years.map(y => `<td class="num-col mono-num">${esc(y.ratios[key] ?? y[key])}</td>`).join("")}
        </tr>`).join("")}</tbody></table></div></div>`;
    }
    const names = {AS10: "Fixed assets", Ageing: "Receivables and payables", AS2: "Inventory",
      AS9: "Revenue", AS22: "Income taxes", AS5: "Prior periods", AS18: "Related parties", AS29: "Provisions and contingencies"};
    function rows(value, label = "") {
      if (value && typeof value === "object" && Object.keys(value).length) {
        return Object.entries(value).map(([key, child]) =>
          rows(child, [label, key.replaceAll("_", " ")].filter(Boolean).join(" · "))).join("");
      }
      return `<tr><td>${esc(label)}</td><td class="num-col mono-num">${value == null || typeof value === "object" ? "—" : esc(value)}</td></tr>`;
    }
    return `<div class="paper-sheet books-paper"><h2>AS Schedules · ₹</h2>
      <button id="downloadSnapshot" class="btn btn-primary">Download next year’s opening balances</button>
      ${notice}${data.triage.client_queries ? `<p>Pending client queries<br>${esc(data.triage.client_queries)}</p>` : ""}
      ${Object.entries(data.schedules).map(([key, schedule]) => `
        <h3 data-schedule="${esc(key)}">${esc(key)} · ${names[key]}</h3>
        <table class="stmt-table"><tbody>${rows(schedule)}</tbody></table>`).join("")}</div>`;
  }

  function bindBooks() {
    const sample = document.getElementById("booksSample");
    if (sample) {
      document.getElementById("trialDoor").onclick = () => { state.booksMode = false; render(); };
      document.getElementById("booksDoor").onclick = () => { state.booksMode = true; render(); };
      const file = document.getElementById("booksUpload");
      const entity = document.getElementById("booksEntity");
      async function load(upload) {
        file.disabled = sample.disabled = entity.disabled = true;
        try {
          const payload = upload ? JSON.parse(await upload.text())
            : await apiJson(await fetch(`/api/books/sample/${entity.value}`));
          const expected = {company_schedule_iii: "company_sch3_div1", npo: "npo_trust"}[entity.value] || entity.value;
          if (payload.books?.entity !== expected) throw new Error("Choose the entity type shown in the books file.");
          await closeBooks(payload);
        } catch (err) {
          showToast(err instanceof SyntaxError ? "Please upload a completed books template." : err.message, "amber");
        } finally {
          file.value = "";
          file.disabled = sample.disabled = entity.disabled = false;
        }
      }
      sample.onclick = () => load();
      document.getElementById("browseBooks").onclick = () => file.click();
      file.onchange = () => { if (file.files.length) load(file.files[0]); };
      document.getElementById("booksTemplate").onclick = async () => {
        try {
          const payload = await apiJson(await fetch(`/api/books/sample/${entity.value}`));
          saveBooksFile(new Blob([JSON.stringify(payload, null, 2)], {type: "application/json"}), "books-template.json");
        } catch (err) { showToast(err.message, "amber"); }
      };
    }
    const snapshot = document.getElementById("downloadSnapshot");
    if (snapshot) snapshot.onclick = () => saveBooksFile(
      new Blob([JSON.stringify(getJob().books.snapshot, null, 2)], {type: "application/json"}), "fy-opening.json");
    const cma = document.getElementById("downloadCma");
    if (cma) cma.onclick = async () => {
      cma.disabled = true;
      try {
        const response = await fetch("/api/credit/spread/excel", postJson(getJob().books.cma));
        if (!response.ok) await apiJson(response);
        saveBooksFile(await response.blob(), "cma.xlsx");
      } catch (err) { showToast(err.message, "amber"); }
      finally { cma.disabled = false; }
    };
  }

  function renderDashboard() {
    const total = state.jobs.length;
    const readyCount = state.jobs.filter(j => j.status === "ready").length;
    const reviewCount = state.jobs.filter(j => j.status === "needs_review").length;
    const runningCount = state.jobs.filter(j => j.status === "processing").length;
    const blockedCount = state.jobs.filter(j => j.status === "blocked").length;

    const q = state.searchQuery.trim().toLowerCase();
    const filtered = state.jobs.filter(j => {
      const okStatus = state.filterStatus === "all" || j.status === state.filterStatus;
      const okQuery = !q ||
        (j.clientName || "").toLowerCase().includes(q) ||
        (j.fileName || "").toLowerCase().includes(q) ||
        (ENTITY_LABEL[j.entityType] || "").toLowerCase().includes(q);
      return okStatus && okQuery;
    });

    const boxesHtml = state.uploadBoxes.map((box, idx) => {
      const hasConflict = Boolean(box.conflict);
      const chips = box.files.length
        ? `<div class="file-chips">${box.files.map(f => `<span class="file-chip mono-num">${esc(f.fileName)}</span>`).join("")}</div>`
        : "";
      const conflictHtml = hasConflict ? `
        <div class="conflict-bar">
          <div class="conflict-text">
            <strong>Multiple companies detected:</strong>
            ${box.conflict.companies.map(c => `${esc(c.name)} (${c.items.length})`).join(" · ")}
          </div>
          <div class="conflict-actions">
            <button type="button" class="btn btn-primary btn-xs" data-conflict-split="${box.id}">Separate companies</button>
            ${box.conflict.companies.map((c, cIdx) => `
              <button type="button" class="btn btn-outline btn-xs" data-conflict-keep="${box.id}" data-keep-idx="${cIdx}">Keep ${esc(c.shortName)}</button>
            `).join("")}
            <button type="button" class="btn btn-ghost btn-xs" data-conflict-clear="${box.id}">Re-upload</button>
          </div>
        </div>
      ` : "";

      return `
        <div>
          <div class="drop-box ${hasConflict ? "has-conflict" : ""}" data-drop-box="${box.id}">
            <div class="drop-box-row">
              <div class="drop-box-left">
                <span class="box-idx mono-num">${String(idx + 1).padStart(2, "0")}</span>
                <span class="box-label">${esc(box.label)} — ${box.loading ? "Reading Trial Balance…" : "drop Trial Balance files"}</span>
                <span class="box-hint">XLSX · XLS · PDF</span>
              </div>
              <div class="drop-box-right">
                <button type="button" class="btn btn-subtle btn-xs" data-browse-box="${box.id}">Browse</button>
                ${state.uploadBoxes.length > 1 ? `<button type="button" class="icon-btn" data-remove-box="${box.id}" title="Remove box">✕</button>` : ""}
              </div>
            </div>
            ${chips}
          </div>
          ${conflictHtml}
        </div>
      `;
    }).join("");

    const rowsHtml = filtered.map(job => {
      const attn = jobAttentionCount(job);
      const statusHtml = job.status === "ready"
        ? `<span class="status-inline"><span class="dot dot-emerald"></span>Ready</span>`
        : job.status === "needs_review"
          ? `<span class="status-inline"><span class="dot dot-amber"></span>Review (${attn})</span>`
          : job.status === "ca_review"
            ? `<span class="status-inline"><span class="dot dot-amber"></span>PDF Review (${(job.reviewDraft?.flagged_rows || []).length || "Fix"})</span>`
            : job.status === "processing"
              ? `<span class="status-inline"><span class="dot dot-stone"></span>Running</span>`
              : `<span class="status-inline blocked"><span class="dot dot-rose"></span>${job.hardIntegrityBlock ? "Integrity Block" : "Blocked"}</span>`;

      const tbCell = job.status === "blocked"
        ? `<span class="mono-num" style="color:#be123c;">${job.blockDiff && job.blockDiff !== "0" ? `Diff ${formatCompactINR(job.blockDiff)}` : "Rejected"}</span>`
        : job.status === "ca_review"
          ? `<span class="mono-num" style="color:#b45309;">${job.blockDiff ? `Diff ${formatCompactINR(job.blockDiff)}` : "Fix rows"}</span>`
          : `<span class="mono-num" style="color:#1c1917;">${formatCompactINR(job.sumDr)}</span>`;

      const actionBtn = job.status === "blocked"
        ? `<button type="button" class="btn btn-danger-outline btn-xs" data-action="inspect-blocked" data-job-id="${job.id}">Details</button>`
        : job.status === "ca_review"
          ? `<button type="button" class="btn btn-primary btn-xs" data-action="open-job" data-job-id="${job.id}">Review entries</button>`
          : `<button type="button" class="btn btn-outline btn-xs" data-action="open-job" data-job-id="${job.id}">Open</button>`;

      return `
        <tr>
          <td>
            <button type="button" class="client-name-btn" data-action="${job.status === "blocked" ? "inspect-blocked" : "open-job"}" data-job-id="${job.id}">
              <div class="client-name">${esc(job.clientName)}</div>
              <div class="client-sub">${esc(ENTITY_LABEL[job.entityType] || job.entityType)}</div>
            </button>
          </td>
          <td class="mono-num" style="font-size:11.5px;">${esc(job.fileName)}</td>
          <td>${job.hasPY ? "BS, P&amp;L, Cash Flow" : "BS, P&amp;L"}</td>
          <td>${statusHtml}</td>
          <td class="text-right">${tbCell}</td>
          <td class="text-right">${actionBtn}</td>
        </tr>
      `;
    }).join("");

    return `
      <div class="page1-wrap">
        <h1 class="page-title">Start</h1>
        <div class="start-modes">
          <div class="seg-switch">
            <button id="trialDoor" type="button" class="${state.booksMode ? "" : "active"}" aria-pressed="${!state.booksMode}">Upload Trial Balance</button>
            <button id="booksDoor" type="button" class="${state.booksMode ? "active" : ""}" aria-pressed="${state.booksMode}">Close Raw Books</button>
          </div>
          <button class="btn btn-ghost" id="booksSample">Try Sample Client</button>
        </div>
        <section ${state.booksMode ? "hidden" : ""}>
          <div class="boxes-stack">${boxesHtml}</div>
          <button id="addUploadBoxBtn" type="button" class="btn btn-ghost">+ Add company</button>
        </section>
        <section class="card books-door" ${state.booksMode ? "" : "hidden"}>
          <p>Choose the entity type and upload your completed books template.</p>
          <div class="books-controls">
            <select id="booksEntity" class="input" aria-label="Books entity type">
              ${ENTITIES.map(e => `<option value="${e.id}">${esc(e.label)}</option>`).join("")}
            </select>
            <button class="btn btn-primary" id="browseBooks">Upload books</button>
            <button class="btn btn-subtle" id="booksTemplate">Download template</button>
          </div>
        </section>

        <div class="page-header" ${total ? "" : "hidden"}>
          <h2>Clients</h2>
          <button id="exportReadyBtn" type="button" class="btn btn-outline" ${readyCount === 0 ? "disabled" : ""}>Export ready (${readyCount})</button>
        </div>
        <div class="card" ${total ? "" : "hidden"}>
          <div class="table-toolbar">
            <div class="tab-strip">
              ${[
                { id: "all", label: "All", count: total },
                { id: "ready", label: "Ready", count: readyCount },
                { id: "needs_review", label: "Review", count: reviewCount },
                { id: "processing", label: "Running", count: runningCount },
                { id: "blocked", label: "Blocked", count: blockedCount },
              ].map(f => `
                <button type="button" class="tab-link ${state.filterStatus === f.id ? "active" : ""}" data-filter-status="${f.id}">
                  ${f.label}<span class="tab-count mono-num">${f.count}</span>
                </button>
              `).join("")}
            </div>
            <div class="search-wrap">
              <svg class="search-icon" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-4.35-4.35m0 0A7.5 7.5 0 104.5 4.5a7.5 7.5 0 0012.15 12.15z"/></svg>
              <input id="dashboardSearch" class="input search-input" type="text" value="${esc(state.searchQuery)}" placeholder="Search clients..." />
            </div>
          </div>
          <div class="table-scroll">
            <table class="client-table">
              <thead>
                <tr>
                  <th>Client</th>
                  <th>Input</th>
                  <th>Statements</th>
                  <th>Status</th>
                  <th class="text-right">Trial Balance</th>
                  <th class="text-right"></th>
                </tr>
              </thead>
              <tbody>
                ${rowsHtml || `<tr><td colspan="6" class="empty-state">${"No clients match this filter."}</td></tr>`}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    `;
  }

  // Helper: collect all leaf ledger names under a StatementNode (for Right-drives-Left click)
  function collectLeafNames(node, set = new Set()) {
    if (!node) return set;
    if (!node.children || !node.children.length) {
      if (node.name) set.add(node.name);
      return set;
    }
    node.children.forEach(c => collectLeafNames(c, set));
    return set;
  }

  function findNodeByName(roots, targetName) {
    for (const root of roots) {
      if (!root) continue;
      if (root.name === targetName) return root;
      if (root.children?.length) {
        const hit = findNodeByName(root.children, targetName);
        if (hit) return hit;
      }
    }
    return null;
  }

  function parseExactScaled(str, scale) {
    const s = String(str ?? "").trim().replaceAll(",", "");
    if (!s) return 0n;
    if (!/^\d+(?:\.\d+)?$/.test(s)) return null;
    const [w, f = ""] = s.split(".");
    return BigInt((w || "0") + f.padEnd(scale, "0"));
  }
  function formatExactScaled(val, scale) {
    const neg = val < 0n;
    const abs = neg ? -val : val;
    const digits = abs.toString().padStart(scale + 1, "0");
    return (neg ? "-" : "") + (scale ? digits.slice(0, -scale) + "." + digits.slice(-scale) : digits + ".00");
  }
  function computeCaReviewTotals(rows) {
    const vals = [];
    let valid = true;
    for (const r of rows) {
      const dr = String(r.debit ?? "").trim().replaceAll(",", "");
      const cr = String(r.credit ?? "").trim().replaceAll(",", "");
      if ((dr && !/^\d+(?:\.\d+)?$/.test(dr)) || (cr && !/^\d+(?:\.\d+)?$/.test(cr))) valid = false;
      vals.push(dr || "0", cr || "0");
    }
    const scale = Math.max(2, ...vals.map(v => (v.split(".")[1] || "").length));
    let drSum = 0n, crSum = 0n;
    if (valid) {
      for (const r of rows) {
        const dr = parseExactScaled(r.debit, scale);
        const cr = parseExactScaled(r.credit, scale);
        if (dr === null || cr === null || (dr > 0n && cr > 0n)) { valid = false; break; }
        drSum += dr; crSum += cr;
      }
    }
    const diff = drSum - crSum;
    return {
      valid,
      balanced: valid && diff === 0n && drSum > 0n,
      drStr: formatExactScaled(drSum, scale),
      crStr: formatExactScaled(crSum, scale),
      diffStr: formatExactScaled(diff, scale),
    };
  }
  function updateCaReviewTotalsBar(job) {
    const t = computeCaReviewTotals(job.reviewRows || []);
    const summary = document.getElementById("pdfReviewSummary");
    if (summary) {
      const flagged = job.reviewRows.filter(row => row.flagged);
      const rows = flagged.length ? flagged : job.reviewRows;
      summary.textContent = t.valid ? reviewSummary(rows.length,
        exactSumDecimals(rows.flatMap(row => [row.debit, row.credit]).map(v => String(v).replaceAll(",", "")))) : "Check the highlighted amounts";
    }
    const bar = document.getElementById("caReviewTotalsBar");
    const btn = document.getElementById("confirmCaReviewBtn");
    if (bar) {
      if (!t.valid) {
        bar.innerHTML = `<span style="color:#be123c;font-weight:600;">Invalid amount — enter non-negative decimals on only one side per row.</span>`;
      } else {
        bar.innerHTML = `
          <span class="mono-num">Dr <strong>₹${formatIndianNumber(t.drStr, 2)}</strong></span>
          <span class="mono-num">Cr <strong>₹${formatIndianNumber(t.crStr, 2)}</strong></span>
          <span class="mono-num ${t.balanced ? "ca-balanced-pill" : "ca-diff-pill"}">${t.balanced ? "Diff ₹0.00 · Balanced ✓" : `Diff ₹${formatIndianNumber(t.diffStr, 2)}`}</span>
        `;
      }
    }
    if (btn) btn.disabled = !t.balanced;
  }
  async function compileFromCaReview(job) {
    const t = computeCaReviewTotals(job.reviewRows || []);
    if (!t.balanced) { showToast("Trial Balance must balance exactly (Diff ₹0.00) before compiling.", "amber"); return; }
    const nowIso = new Date().toISOString();
    const lines = [];
    for (const r of job.reviewRows) {
      const name = String(r.account_name || "").trim();
      const dr = String(r.debit || "0").trim().replaceAll(",", "") || "0";
      const cr = String(r.credit || "0").trim().replaceAll(",", "") || "0";
      if (!name || (Number(dr) === 0 && Number(cr) === 0)) continue;
      lines.push({ account_name: name, current_year_debit: dr, current_year_credit: cr, source_doc_id: job.fileName, timestamp: nowIso });
    }
    if (!lines.length) { showToast("At least one non-zero ledger row is required.", "amber"); return; }
    const today = new Date();
    const fyYear = today.getMonth() < 3 ? today.getFullYear() - 1 : today.getFullYear();
    const fyStart = job.reviewDraft?.fy_start || `${fyYear}-04-01`;
    const fyEnd = job.reviewDraft?.fy_end || `${fyYear + 1}-03-31`;
    const tb = {
      header: { entity_name: job.clientName || job.fileName.replace(/\.pdf$/i, ""), financial_year_start: fyStart, financial_year_end: fyEnd },
      lines,
    };
    job.tb = tb;
    job.sumDr = exactSumDecimals(lines.map(l => l.current_year_debit));
    job.hasPY = false;
    job.status = "processing";
    job.pdfUrl = null;
    job.pdfStale = true;
    job.revision = (job.revision || 0) + 1;
    render();
    try {
      const detResp = await fetch("/detect-entity", postJson({ trial_balance: tb }));
      const det = await apiJson(detResp);
      job.schemas = det.schemas;
      job.entityType = det.ambiguous ? "proprietorship" : det.entity_type;
      if (det.ambiguous || Number(det.confidence) < 0.90) {
        job.assumptions.push("Entity type is provisional — confirm in Settings.");
      }
      if (["company_schedule_iii", "llp"].includes(job.entityType)) job.layout = "vertical";
      await suggestJobMappings(job, { silent: true });
      showToast(`${job.clientName} balanced and compiled from CA review.`, "emerald");
    } catch (err) {
      job.status = "ca_review";
      job.tb = null;
      render();
      showToast(err.message, "amber");
    }
  }
  function renderCaReviewWorkspace(job) {
    const draft = job.reviewDraft;
    const t = computeCaReviewTotals(job.reviewRows || []);
    const flagged = Array.isArray(draft?.flagged_rows) ? draft.flagged_rows : [];
    const flagPills = flagged.map(f => `
      <button type="button" class="ca-flag-pill" data-ca-jump-page="${f.page_number || 1}" data-ca-jump-row="${f.row_index}">
        p.${f.page_number || 1} · ${esc(f.account_name)}${f.delta ? ` (${esc(f.delta)})` : ""}
      </button>
    `).join("");
    const rowsHtml = (job.reviewRows || []).map((r, idx) => `
      <tr id="ca-rev-row-${r.row_index}" class="${r.flagged ? "ca-rev-flagged" : ""}">
        <td><button type="button" class="ca-pg-chip" data-ca-jump-page="${r.page_number || 1}">p.${r.page_number || 1}</button></td>
        <td>
          <input type="text" class="ca-rev-input ca-rev-name" data-ca-idx="${idx}" data-ca-field="account_name" value="${esc(r.account_name)}" />
          ${r.flag_reason ? `<div class="ca-rev-note">${esc(caWording(r.flag_reason))}</div>` : ""}
        </td>
        <td class="text-right"><input type="text" class="ca-rev-input ca-rev-num mono-num" data-ca-idx="${idx}" data-ca-field="debit" value="${esc(r.debit)}" /></td>
        <td class="text-right"><input type="text" class="ca-rev-input ca-rev-num mono-num" data-ca-idx="${idx}" data-ca-field="credit" value="${esc(r.credit)}" /></td>
        <td>${r.needs_side_choice ? `<button type="button" class="ca-swap-btn" data-ca-swap="${idx}">Swap Dr/Cr</button>` : ""}</td>
      </tr>
    `).join("");

    const pdfSrc = job.sourcePdfUrl ? `${job.sourcePdfUrl}#page=${job.reviewPage || 1}&navpanes=0&view=FitH` : "";
    return `
      <div class="workspace-shell ws-wrap">
        <div class="ws-header ws-topbar">
          <div class="ws-header-left">
            <button id="backToDashboardBtn" type="button" class="btn btn-subtle btn-xs">← Clients</button>
            <div>
              <div class="ws-title">Needs Your Review</div>
              <div id="pdfReviewSummary"></div>
              <div class="ws-sub">CA PDF Review · ${esc(job.clientName)}</div>
              <div class="ws-sub">${esc(job.fileName)} · ${esc(caWording(draft?.plain_english_summary || "Check the highlighted rows so debits equal credits."))}</div>
            </div>
          </div>
          <div class="ws-header-right">
            <button id="confirmCaReviewBtn" type="button" class="btn btn-primary" ${t.balanced ? "" : "disabled"}>Confirm &amp; Compile</button>
          </div>
        </div>
        <div id="workspaceSplit" class="workspace-split ws-split" style="--left-pct:${state.splitPct || 48}%;">
          <section class="ws-left ca-rev-left">
            <div id="caReviewTotalsBar" class="ca-rev-totals"></div>
            ${flagPills ? `<div class="ca-rev-flags">${flagPills}</div>` : ""}
            <div class="ca-rev-table-wrap">
              <table class="ca-rev-table">
                <thead><tr><th>Pg</th><th>Account Name</th><th class="text-right">Debit (₹)</th><th class="text-right">Credit (₹)</th><th>Side</th></tr></thead>
                <tbody>${rowsHtml}</tbody>
              </table>
            </div>
          </section>
          <div id="splitResizer" class="split-resizer" title="Drag to resize · Double-click to reset"></div>
          <section class="ws-right ca-rev-right">
            <div class="ca-pdf-bar">
              <span id="caPdfPageLabel" class="mono-num">Source PDF · Page ${job.reviewPage || 1}</span>
              <div style="display:flex;gap:6px;">
                <button type="button" class="btn btn-outline btn-xs" id="caPdfPrevBtn">← Prev</button>
                <button type="button" class="btn btn-outline btn-xs" id="caPdfNextBtn">Next →</button>
              </div>
            </div>
            ${pdfSrc
              ? `<iframe id="caReviewPdfFrame" class="ca-pdf-iframe" src="${pdfSrc}" title="Source Trial Balance PDF"></iframe>`
              : `<div class="empty-state">Source PDF preview unavailable — edit rows on the left to balance.</div>`}
          </section>
        </div>
      </div>
    `;
  }


  const CF_INVESTING = new Set([
    "Property, plant and equipment", "Capital work-in-progress", "Intangible assets",
    "Intangible assets under development", "Investments", "Non-current investments",
    "Current investments", "Long-term loans and advances", "Other non-current assets",
  ]);
  const CF_BORROWINGS = new Set([
    "Long-term borrowings", "Short-term borrowings", "Loans from partners", "Other long-term liabilities",
  ]);
  const CF_DEFERRED = new Set([
    "Deferred tax assets (net)", "Deferred tax liabilities (net)",
  ]);

  function cashFlowLedgersForKey(stmt, names, key) {
    if (!stmt) return [];
    const nameSet = new Set(names);
    const [assets, equity, liabilities] = stmt.sections || [];
    const pl = stmt.profit_and_loss;
    const leavesOf = node => [...collectLeafNames(node)].filter(n => nameSet.has(n));
    const headsMatching = (section, pred) => {
      if (!section?.children) return [];
      const out = new Set();
      section.children.filter(pred).forEach(h => leavesOf(h).forEach(n => out.add(n)));
      return [...out];
    };
    const isTax = n => /current tax|income[ -]?tax|taxation|tax expense|provision for tax|advance tax|\bTDS\b/i.test(n);
    const isDep = n => /depreciation|amorti[sz]ation/i.test(n);
    const isInterest = n => /\binterest\b|finance (?:costs?|charges?)/i.test(n);
    const isInvInc = n => /profit.*(?:sale|disposal)|investment income|\binterest\b|\bdividends?\b|loss.*(?:sale|disposal)/i.test(n);
    const allPl = leavesOf(pl);
    const cashLedgers = headsMatching(assets, h => h.name === "Cash and cash equivalents");

    if (key === "opening_cash" || key === "closing_cash") return cashLedgers;
    if (key === "profit_before_tax") return allPl;
    if (key === "tax_paid") return names.filter(isTax);
    if (key === "non_cash_adjustments") {
      const defLedgers = [
        ...headsMatching(assets, h => CF_DEFERRED.has(h.name)),
        ...headsMatching(liabilities, h => CF_DEFERRED.has(h.name)),
      ];
      return [...new Set([...allPl.filter(n => isDep(n) || isInterest(n) || isInvInc(n)), ...defLedgers])];
    }
    if (key === "working_capital_changes") {
      const wcAssets = headsMatching(assets, h => !CF_INVESTING.has(h.name) && !CF_DEFERRED.has(h.name) && h.name !== "Cash and cash equivalents");
      const wcLiabs = headsMatching(liabilities, h => !CF_BORROWINGS.has(h.name) && !CF_DEFERRED.has(h.name));
      return [...new Set([...wcAssets, ...wcLiabs])].filter(n => !isTax(n));
    }
    if (key === "operating") {
      const wc = cashFlowLedgersForKey(stmt, names, "working_capital_changes");
      const tx = cashFlowLedgersForKey(stmt, names, "tax_paid");
      return [...new Set([...allPl, ...wc, ...tx])];
    }
    if (key === "investing") {
      const invAssets = headsMatching(assets, h => CF_INVESTING.has(h.name));
      const invPl = allPl.filter(n => isInvInc(n) || isDep(n));
      return [...new Set([...invAssets, ...invPl])];
    }
    if (key === "financing") {
      const eq = leavesOf(equity);
      const bor = headsMatching(liabilities, h => CF_BORROWINGS.has(h.name));
      const finPl = allPl.filter(isInterest);
      return [...new Set([...eq, ...bor, ...finPl])];
    }
    if (key === "net_change") return cashLedgers.length ? cashLedgers : names;
    return [];
  }

  // PAGE 2: CA Finalization Cockpit
  function renderWorkspace() {
    const job = getJob();
    if (job && job.status === "ca_review" && job.reviewDraft) {
      return renderCaReviewWorkspace(job);
    }
    if (!job || !job.tb) {
      return `
        <div class="page1-wrap">
          <div class="card empty-state">
            Choose a client to begin.
            <div style="margin-top:12px;"><button id="backToDashboardBtn" type="button" class="btn btn-primary">← Go to Clients</button></div>
          </div>
        </div>
      `;
    }

    const stmt = job.statement;
    const names = jobLedgerNames(job);
    const pendingReasons = collectPendingReasons(stmt?.pending_ca_review);
    const warningsByLedger = new Map();
    (stmt?.warnings || []).forEach(w => {
      warningsByLedger.set(w.ledger_name, [warningsByLedger.get(w.ledger_name), caWording(w.code, names)].filter(Boolean).join("; "));
    });

    const needsReviewLedgers = [];
    const autoMatchedLedgers = [];
    for (const n of names) {
      const m = job.mappings[n];
      if (m?.head && m.ca_approved && !pendingReasons.has(n) && !warningsByLedger.has(n)) continue;
      const s = (job.suggestions || []).find(item => item.ledger_name === n);
      const conf = s ? Number(s.confidence) : 0;
      const isHighConf = Boolean(m?.head) && conf >= 0.85 && !pendingReasons.has(n) && !warningsByLedger.has(n);
      if (isHighConf) autoMatchedLedgers.push(n);
      else needsReviewLedgers.push(n);
    }
    const attnCount = jobAttentionCount(job);
    const jvCount = (job.adjustments || []).length;
    const heads = job.schemas?.[job.entityType]?.heads || [];

    function renderLedgerCard(name) {
      const m = job.mappings[name] || { head: "", sub_head: "General", ca_approved: false, is_contra: false };
      const line = job.tb.lines.find(l => l.account_name === name);
      const isDr = line ? Number(line.current_year_debit) > 0 : false;
      const amt = line ? (isDr ? line.current_year_debit : line.current_year_credit) : null;
      const pyAmt = line && line.previous_year_debit != null
        ? (Number(line.previous_year_debit) > 0 ? line.previous_year_debit : line.previous_year_credit)
        : null;
      const s = (job.suggestions || []).find(item => item.ledger_name === name);
      const reason = [pendingReasons.get(name), warningsByLedger.get(name), s?.rationale ? caWording(s.rationale, names) : ""].filter(Boolean).join(" · ");
      const flagged = !m.head || !m.ca_approved || pendingReasons.has(name) || warningsByLedger.has(name);
      const subs = jobSubHeads(job, m.head);

      return `
        <div class="ledger-row ${flagged ? "flagged" : ""}">
          <div class="ledger-top">
            <div style="min-width:0;">
              <div class="ledger-name-wrap">
                <span class="dot ${flagged ? "dot-amber" : "dot-emerald"}"></span>
                <span class="ledger-name">${esc(name)}</span>
              </div>
              <div class="ledger-sub">${line ? esc(line.source_doc_id) : "Year-end adjustment"}</div>
            </div>
            <div class="ledger-amt">
              <div class="mono-num" style="font-size:13.5px;font-weight:500;">${amt != null ? `₹${formatIndianNumber(amt, 2)}` : "JV"} ${line ? `<span style="font-size:11.5px;color:#a8a29e;">${isDr ? "Dr" : "Cr"}</span>` : ""}</div>
              ${pyAmt != null ? `<div class="mono-num" style="font-size:11.5px;color:#a8a29e;">PY ₹${formatIndianNumber(pyAmt, 2)}</div>` : ""}
            </div>
          </div>
          <div class="ledger-controls">
            <select class="select" data-ledger-head="${esc(name)}">
              <option value="">Select statement head...</option>
              ${heads.map(h => `<option value="${esc(h)}" ${h === m.head ? "selected" : ""}>${esc(h)}</option>`).join("")}
            </select>
            ${!m.ca_approved
              ? `<button type="button" class="btn btn-primary btn-xs" data-ledger-approve="${esc(name)}" ${!m.head ? "disabled" : ""}>Confirm</button>`
              : `<button type="button" class="btn btn-ghost btn-xs" data-ledger-unapprove="${esc(name)}">Verified</button>`}
          </div>
          <div class="ledger-sub-controls">
            <select class="select" style="width:auto;max-width:100%;padding:4px 8px;font-size:12.5px;" data-ledger-subhead="${esc(name)}">
              ${subs.map(sh => `<option value="${esc(sh)}" ${sh === m.sub_head ? "selected" : ""}>${esc(sh)}</option>`).join("")}
            </select>
            <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;">
              <input type="checkbox" data-ledger-contra="${esc(name)}" ${m.is_contra ? "checked" : ""} /> Contra
            </label>
          </div>
          ${reason ? `<div class="ledger-reason">${esc(reason)}</div>` : ""}
        </div>
      `;
    }

    // LEFT PANE CONTENT
    const leftBodyHtml = (() => {
      if (state.leftTab === "inspect") {
        const allRoots = stmt ? [...(stmt.sections || []), stmt.profit_and_loss, stmt.appropriation, stmt.pending_ca_review].filter(Boolean) : [];
        const selectedNode = state.selectedHead ? findNodeByName(allRoots, state.selectedHead) : null;
        const cfSelected = !selectedNode && state.selectedCfRow ? state.selectedCfRow : null;
        const drilledTitle = selectedNode ? selectedNode.name : cfSelected ? cfSelected.label : null;
        const drilledLabel = cfSelected ? "Cash Flow line" : "Selected line";
        const drilledNames = selectedNode
          ? [...collectLeafNames(selectedNode)].filter(n => names.includes(n))
          : cfSelected
            ? cashFlowLedgersForKey(stmt, names, cfSelected.key)
            : [];
        const q = state.quickLedgerSearch.trim().toLowerCase();
        const searchMatches = q ? names.filter(n => n.toLowerCase().includes(q) || (job.mappings[n]?.head || "").toLowerCase().includes(q)) : [];

        return `
          <div class="left-body">
            ${drilledTitle ? `
              <div class="inspector-box">
                <div class="inspector-head">
                  <div>
                    <div class="field-label" style="margin-bottom:2px;">${drilledLabel}</div>
                    <div style="font-size:15px;font-weight:600;color:#1c1917;">${esc(drilledTitle)}</div>
                  </div>
                  <div style="display:flex;align-items:center;gap:4px;">
                    ${cfSelected ? `<button id="cfGotoJvBtn" type="button" class="btn btn-subtle btn-xs">+ Post JV</button>` : ""}
                    <button id="clearInspectBtn" type="button" class="icon-btn" aria-label="Close inspector">✕</button>
                  </div>
                </div>
                ${drilledNames.length
                  ? drilledNames.map(renderLedgerCard).join("")
                  : `<div style="padding:10px 0;font-size:13px;color:#78716c;">No individual Trial Balance ledgers mapped under this line yet.</div>`}
              </div>
            ` : `
              <div class="hint-strip">
                <span>Click any line on the statement to inspect its ledgers.</span>
                <span style="color:#a8a29e;">→</span>
              </div>
            `}

            <div>
              <div class="section-head">
                <h3 class="section-title">Needs Review (${needsReviewLedgers.length + (job.assumptions || []).length})</h3>
                <button id="aiSuggestBtn" type="button" class="btn btn-subtle btn-xs" ${job.suggesting ? "disabled" : ""}>${job.suggesting ? "Suggesting..." : "Re-run AI Suggest"}</button>
              </div>
              ${(job.assumptions || []).map(a => `
                <div style="padding:9px 0;border-bottom:1px solid #e7e5e4;font-size:13px;color:#92400e;display:flex;justify-content:space-between;align-items:center;gap:8px;">
                  <span>${esc(a)}</span>
                  <button type="button" class="btn btn-outline btn-xs" data-goto-settings="1">Review</button>
                </div>
              `).join("")}
              ${needsReviewLedgers.length
                ? needsReviewLedgers.map(renderLedgerCard).join("")
                : `<div style="padding:12px 0;font-size:13px;color:#57534e;display:flex;align-items:center;gap:8px;"><span class="dot dot-emerald"></span>Zero exceptions needing manual review.</div>`}
            </div>

            ${autoMatchedLedgers.length ? `
              <div class="auto-group">
                <div class="auto-group-head">
                  <div style="display:flex;align-items:center;gap:8px;">
                    <span class="dot dot-emerald"></span>
                    <span style="font-size:13px;font-weight:500;color:#1c1917;">${autoMatchedLedgers.length} high-confidence auto-matched</span>
                  </div>
                  <div style="display:flex;align-items:center;gap:6px;">
                    <button id="toggleAutoMatchedBtn" type="button" class="btn btn-ghost btn-xs">${state.showAutoMatched ? "Hide" : "Inspect"}</button>
                    <button id="approveAutoMatchedBtn" type="button" class="btn btn-primary btn-xs">Approve all (${autoMatchedLedgers.length})</button>
                  </div>
                </div>
                ${state.showAutoMatched ? `<div class="auto-group-body">${autoMatchedLedgers.map(renderLedgerCard).join("")}</div>` : ""}
              </div>
            ` : ""}

            <div style="padding-top:10px;border-top:1px solid #e7e5e4;">
              <div class="search-wrap" style="width:100%;">
                <svg class="search-icon" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-4.35-4.35m0 0A7.5 7.5 0 104.5 4.5a7.5 7.5 0 0012.15 12.15z"/></svg>
                <input id="quickLedgerSearchInput" class="input search-input" type="text" value="${esc(state.quickLedgerSearch)}" placeholder="Search ${names.length} ledgers..." />
              </div>
              ${q ? `<div style="margin-top:6px;">${searchMatches.map(renderLedgerCard).join("") || `<div style="padding:10px 0;font-size:12px;color:#78716c;">No ledger matching "${esc(state.quickLedgerSearch)}".</div>`}</div>` : ""}
            </div>
          </div>
        `;
      }

      if (state.leftTab === "adjustments") {
        return `
          <div class="left-body">
            <div class="preset-row">
              <button type="button" class="btn btn-subtle btn-xs" data-jv-preset="tax">+ Tax provision</button>
              <button type="button" class="btn btn-subtle btn-xs" data-jv-preset="audit">+ Audit fees</button>
              <button type="button" class="btn btn-subtle btn-xs" data-jv-preset="dep">+ Depreciation</button>
            </div>

            <form id="jvForm" class="form-box">
              <div>
                <label class="field-label" for="jvType">Adjustment type</label>
                <select id="jvType" class="select">
                  <option value="accrual_provision" ${state.jvForm.type === "accrual_provision" ? "selected" : ""}>Accrual or provision</option>
                  <option value="depreciation" ${state.jvForm.type === "depreciation" ? "selected" : ""}>Depreciation</option>
                  <option value="deferred_tax" ${state.jvForm.type === "deferred_tax" ? "selected" : ""}>Deferred tax</option>
                </select>
              </div>
              <div class="form-grid-2">
                <div>
                  <label class="field-label" for="jvDrAccount">Debit ledger (Dr)</label>
                  <input id="jvDrAccount" class="input" type="text" value="${esc(state.jvForm.drAccount)}" placeholder="e.g. Income Tax Expense" required />
                </div>
                <div>
                  <label class="field-label" for="jvCrAccount">Credit ledger (Cr)</label>
                  <input id="jvCrAccount" class="input" type="text" value="${esc(state.jvForm.crAccount)}" placeholder="e.g. Provision for Tax" required />
                </div>
              </div>
              <div class="form-grid-2">
                <div>
                  <label class="field-label" for="jvAmount">Exact amount (₹)</label>
                  <input id="jvAmount" class="input mono-num" type="text" value="${esc(state.jvForm.amount)}" placeholder="150000.00" required />
                </div>
                <div>
                  <label class="field-label" for="jvPurpose">Written purpose</label>
                  <input id="jvPurpose" class="input" type="text" value="${esc(state.jvForm.purpose)}" placeholder="Audit fee accrual FY26" required />
                </div>
              </div>
              <button type="submit" class="btn btn-primary" style="width:100%;">Post balanced JV</button>
            </form>

            <div>
              <div class="section-head"><h3 class="section-title">Posted (${jvCount})</h3></div>
              ${(job.adjustments || []).map(jv => `
                <div class="ledger-row" style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">
                  <div>
                    <div style="font-size:12.5px;font-weight:500;color:#1c1917;">${esc(jv.purpose)}</div>
                    <div style="font-size:11px;color:#78716c;margin-top:2px;">
                      ${jv.lines.map(l => `${Number(l.debit) > 0 ? "Dr" : "Cr"} ${esc(l.account_name)}`).join(" / ")}
                    </div>
                  </div>
                  <div style="text-align:right;flex-shrink:0;">
                    <div class="mono-num" style="font-size:12px;font-weight:500;">₹${formatIndianNumber(jv.lines[0]?.debit || jv.lines[0]?.credit || "0", 2)}</div>
                    <button type="button" class="btn btn-ghost btn-xs" style="color:#be123c;" data-remove-jv="${esc(jv.adjustment_id)}">Remove</button>
                  </div>
                </div>
              `).join("") || `<div style="padding:12px 0;font-size:12px;color:#78716c;">No closing adjustments posted.</div>`}
            </div>
          </div>
        `;
      }

      if (state.leftTab === "settings") {
        const showPartners = ["partnership", "llp"].includes(job.entityType);
        return `
          <div class="left-body">
            <div class="form-box">
              <div>
                <label class="field-label" for="setEntityName">Entity name</label>
                <input id="setEntityName" class="input" type="text" value="${esc(job.tb.header.entity_name)}" />
              </div>
              <div class="form-grid-2">
                <div>
                  <label class="field-label" for="setEntityType">Entity type</label>
                  <select id="setEntityType" class="select">
                    ${ENTITIES.map(e => `<option value="${e.id}" ${e.id === job.entityType ? "selected" : ""}>${esc(e.label)}</option>`).join("")}
                  </select>
                </div>
                <div>
                  <label class="field-label" for="setLayout">Statement layout</label>
                  <select id="setLayout" class="select">
                    <option value="" ${job.layout === "" ? "selected" : ""}>Entity default</option>
                    <option value="vertical" ${job.layout === "vertical" ? "selected" : ""}>Vertical</option>
                    <option value="horizontal" ${job.layout === "horizontal" ? "selected" : ""}>Horizontal (T-format)</option>
                  </select>
                </div>
              </div>
              <div class="form-grid-2">
                <div>
                  <label class="field-label" for="setFyStart">FY Start</label>
                  <input id="setFyStart" class="input mono-num" type="date" value="${esc(job.tb.header.financial_year_start)}" />
                </div>
                <div>
                  <label class="field-label" for="setFyEnd">FY End</label>
                  <input id="setFyEnd" class="input mono-num" type="date" value="${esc(job.tb.header.financial_year_end)}" />
                </div>
              </div>
              ${showPartners ? `
                <div>
                  <label class="field-label" for="setPartners">Partner terms</label>
                  <textarea id="setPartners" class="textarea mono-num" rows="4">${esc(JSON.stringify(job.partners, null, 2))}</textarea>
                </div>
              ` : ""}
              <button id="confirmSettingsBtn" type="button" class="btn btn-primary" style="width:100%;">Confirm FY, entity &amp; layout</button>
            </div>
          </div>
        `;
      }

      // Sign-Off tab
      const bsDiff = stmt?.balance_difference?.cy || "0";
      const tallied = Number(bsDiff) === 0;
      return `
        <div class="left-body">
          <div>
            <div class="field-label">Rounding Off</div>
            <div class="preset-row" style="margin-top:6px;">
              ${[
                { id: "rupees", label: "₹ Exact" },
                { id: "lakhs", label: "₹ Lakhs" },
                { id: "crores", label: "₹ Crores" },
              ].map(u => `
                <button type="button" class="btn ${state.unitMode === u.id ? "btn-primary" : "btn-outline"}" style="flex:1;" data-unit-mode="${u.id}">${u.label}</button>
              `).join("")}
            </div>
          </div>

          <div>
            <div class="field-label">Export Mode</div>
            <div class="preset-row" style="margin-top:6px;">
              <button type="button" class="btn ${job.mode === "draft" ? "btn-primary" : "btn-outline"}" style="flex:1;" data-job-mode="draft">Draft</button>
              <button type="button" class="btn ${job.mode === "final" ? "btn-primary" : "btn-outline"}" style="flex:1;" data-job-mode="final" ${job.canFinal ? "" : "disabled"}>Final ${job.canFinal ? "" : "(locked)"}</button>
            </div>
          </div>

          <div style="border-top:1px solid #e7e5e4;padding-top:12px;">
            <div class="field-label" style="margin-bottom:8px;">Pre-Print Sign-Off Gates</div>
            <div class="gate-row"><span>Trial Balance Dr == Cr</span><span style="color:#047857;font-weight:500;">Exact</span></div>
            <div class="gate-row"><span>Balance Sheet Identity</span><span style="color:${tallied ? "#047857" : "#be123c"};font-weight:500;">${tallied ? "Tallied" : `Diff ₹${bsDiff}`}</span></div>
            <div class="gate-row"><span>CA Approvals &amp; Checks</span><span style="color:${attnCount === 0 ? "#047857" : "#b45309"};font-weight:500;">${attnCount === 0 ? "Clear" : `${attnCount} open`}</span></div>
            <div class="gate-row"><span>AS-3 Cash Flow</span><span style="color:${stmt?.cash_flow ? "#047857" : "#78716c"};font-weight:500;">${stmt?.cash_flow ? "Available" : "CY only"}</span></div>
          </div>

          ${(stmt?.final_ready_reasons || []).length ? `
            <div style="border-top:1px solid #e7e5e4;padding-top:10px;font-size:11.5px;color:#92400e;">
              <div class="field-label" style="color:#92400e;margin-bottom:4px;">Blocking Final Export</div>
              ${stmt.final_ready_reasons.map(r => `<div style="padding:2px 0;">· ${esc(caWording(r, names))}</div>`).join("")}
            </div>
          ` : ""}
        </div>
      `;
    })();

    // RIGHT PANE: Live Statutory Paper Sheet (or Real PDF Tab)
    const unitLabel = state.unitMode === "crores" ? "(₹ in Crores)" : state.unitMode === "lakhs" ? "(₹ in Lakhs)" : "(Amount in ₹)";
    const fyEnd = job.tb.header.financial_year_end || "";
    const hasPY = job.hasPY;

    function renderNodeRows(node, depth = 0) {
      if (!node) return "";
      const isSelected = state.selectedHead === node.name;
      const isSection = depth === 0;
      const isLeaf = !node.children || !node.children.length;
      const cls = isSection
        ? "sec-row"
        : `clickable-row ${isSelected ? "clickable-row-active" : ""}`;
      const pad = depth === 0 ? 4 : 12 + (depth - 1) * 14;
      const attr = isSection ? "" : `data-inspect-node="${esc(node.name)}"`;
      const rowHtml = `
        <tr class="${cls}" ${attr}>
          <td style="padding-left:${pad}px;">${esc(node.name)}</td>
          <td class="num-col mono-num">${isSection ? "" : formatMoney(node.amounts?.cy)}</td>
          ${hasPY ? `<td class="num-col mono-num py-muted">${isSection ? "" : formatMoney(node.amounts?.py)}</td>` : ""}
        </tr>
      `;
      if (isLeaf) return rowHtml;
      const childrenHtml = node.children.map(c => renderNodeRows(c, depth + 1)).join("");
      const subtotalHtml = depth === 0 ? `
        <tr class="total-row">
          <td style="padding-left:4px;">TOTAL ${esc(node.name.toUpperCase())}</td>
          <td class="num-col mono-num">${formatMoney(node.amounts?.cy)}</td>
          ${hasPY ? `<td class="num-col mono-num py-muted">${formatMoney(node.amounts?.py)}</td>` : ""}
        </tr>
      ` : "";
      return rowHtml + childrenHtml + subtotalHtml;
    }

    const rightPaperHtml = (() => {
      if (job.books && ["schedules", "cma"].includes(state.rightTab)) return renderBooksTab(job);
      if (state.rightTab === "pdf") {
        return `
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;gap:8px;flex-wrap:wrap;">
            <span style="font-size:12px;color:#57534e;">${job.pdfUrl ? (job.pdfStale ? "PDF is stale — click Refresh PDF." : "PDF is up to date.") : "Click Refresh PDF to render the statutory PDF from /export/pdf."}</span>
            <button id="refreshPdfBtn" type="button" class="btn btn-outline btn-xs">Refresh PDF</button>
          </div>
          ${job.pdfUrl
            ? `<iframe class="pdf-iframe" src="${job.pdfUrl}#navpanes=0&view=FitH" title="Statutory PDF Preview"></iframe>`
            : `<div class="paper-sheet empty-state">No PDF rendered yet. Click <strong>Refresh PDF</strong> above.</div>`}
        `;
      }

      if (!stmt) {
        return `<div class="paper-sheet empty-state">Compiling financial statements...</div>`;
      }

      if (state.rightTab === "pl") {
        const pl = stmt.profit_and_loss;
        return `
          <div class="paper-sheet">
            <div class="doc-header">
              <div class="doc-heading doc-entity">${esc(stmt.entity_name)}</div>
              <div class="doc-heading doc-title">Statement of Profit and Loss for the period ended ${esc(fyEnd)}</div>
              <div class="doc-sub">${esc(ENTITY_LABEL[stmt.entity_type] || stmt.entity_type)} · ${unitLabel}</div>
            </div>
            <div class="stmt-table-wrap"><table class="stmt-table">
              <thead>
                <tr>
                  <th>Particulars</th>
                  <th class="num-col">Current Year</th>
                  ${hasPY ? `<th class="num-col py-muted">Previous Year</th>` : ""}
                </tr>
              </thead>
              <tbody>
                ${pl ? renderNodeRows(pl, 0) : `<tr><td colspan="${hasPY ? 3 : 2}" class="empty-state">No Profit &amp; Loss data compiled yet.</td></tr>`}
                <tr class="total-row">
                  <td style="padding-left:4px;">Net Profit / (Loss)</td>
                  <td class="num-col mono-num">${formatMoney(stmt.net_profit?.cy)}</td>
                  ${hasPY ? `<td class="num-col mono-num py-muted">${formatMoney(stmt.net_profit?.py)}</td>` : ""}
                </tr>
              </tbody>
            </table></div>
          </div>
        `;
      }

      if (state.rightTab === "appropriation") {
        const app = stmt.appropriation;
        return `
          <div class="paper-sheet">
            <div class="doc-header">
              <div class="doc-heading doc-entity">${esc(stmt.entity_name)}</div>
              <div class="doc-heading doc-title">Profit &amp; Loss Appropriation Account</div>
              <div class="doc-sub">${unitLabel}</div>
            </div>
            ${app ? `
              <div class="stmt-table-wrap"><table class="stmt-table">
                <thead>
                  <tr>
                    <th>Particulars</th>
                    <th class="num-col">Current Year</th>
                    ${hasPY ? `<th class="num-col py-muted">Previous Year</th>` : ""}
                  </tr>
                </thead>
                <tbody>${renderNodeRows(app, 0)}</tbody>
              </table></div>
            ` : `<div class="empty-state">Not applicable for this entity type.</div>`}
          </div>
        `;
      }

      if (state.rightTab === "cf") {
        const cf = stmt.cash_flow;
        const rows = [
          ["profit_before_tax", "Profit before tax"],
          ["non_cash_adjustments", "Non-cash and non-operating adjustments"],
          ["working_capital_changes", "Working capital changes and tax refunds"],
          ["tax_paid", "Income tax paid"],
          ["operating", "Net Cash from Operating Activities (A)"],
          ["investing", "Net Cash from Investing Activities (B)"],
          ["financing", "Net Cash from Financing Activities (C)"],
          ["net_change", "Net Change in Cash (A + B + C)"],
          ["opening_cash", "Opening Cash & Cash Equivalents"],
          ["closing_cash", "Closing Cash & Cash Equivalents"],
        ];
        return `
          <div class="paper-sheet">
            <div class="doc-header">
              <div class="doc-heading doc-entity">${esc(stmt.entity_name)}</div>
              <div class="doc-heading doc-title">Cash Flow Statement (AS-3 Indirect Method)</div>
              <div class="doc-sub">${unitLabel}</div>
            </div>
            ${cf ? `
              <div class="stmt-table-wrap"><table class="stmt-table">
                <thead><tr><th>Cash Flow Particulars</th><th class="num-col">Current Year</th></tr></thead>
                <tbody>
                  ${rows.map(([k, label]) => {
                    const bold = ["operating", "investing", "financing", "net_change", "closing_cash"].includes(k);
                    const active = state.selectedCfRow?.key === k;
                    const rowCls = [
                      k === "closing_cash" ? "total-row" : bold ? "subtotal-row" : "",
                      "clickable-row",
                      active ? "clickable-row-active" : "",
                    ].filter(Boolean).join(" ");
                    return `<tr class="${rowCls}" data-inspect-cf="${k}" data-inspect-cf-label="${esc(label)}">
                      <td style="padding-left:${bold ? 4 : 14}px;">${label}</td>
                      <td class="num-col mono-num">${formatMoney(cf[k])}</td>
                    </tr>`;
                  }).join("")}
                </tbody>
              </table></div>
              <div class="tally-bar">
                <span style="display:inline-flex;align-items:center;gap:6px;">
                  <span class="dot ${cf.is_reconciled ? "dot-emerald" : "dot-amber"}"></span>
                  ${cf.is_reconciled ? "Cash Flow Reconciled · Opening + Net Change == Closing Cash" : "Cash Flow Pending Reconciliation"}
                </span>
                <span class="mono-num" style="color:#78716c;">Click any line to inspect ledgers</span>
              </div>
              ${cf.review_reason ? `<div style="margin-top:10px;font-size:13px;color:#92400e;">${esc(cf.review_reason)}</div>` : ""}
              ${cf.note ? `<div style="margin-top:10px;font-size:13px;color:#57534e;">${esc(cf.note)}</div>` : ""}
            ` : `<div class="empty-state">AS-3 Indirect Cash Flow requires comparative Previous Year balances.</div>`}
          </div>
        `;
      }

      if (state.rightTab === "notes") {
        const scheduleNodes = [];
        function gatherSchedules(node) {
          if (!node) return;
          if (node.children?.length) {
            const hasLeaves = node.children.some(c => !c.children || !c.children.length);
            if (hasLeaves) scheduleNodes.push(node);
            else node.children.forEach(gatherSchedules);
          }
        }
        (stmt.sections || []).forEach(gatherSchedules);
        if (stmt.profit_and_loss) gatherSchedules(stmt.profit_and_loss);

        return `
          <div class="paper-sheet">
            <div class="doc-header">
              <div class="doc-heading doc-entity">${esc(stmt.entity_name)}</div>
              <div class="doc-heading doc-title">Notes to Accounts &amp; Schedules</div>
              <div class="doc-sub">${esc(ENTITY_LABEL[stmt.entity_type] || stmt.entity_type)} · ${unitLabel}</div>
            </div>
            ${scheduleNodes.length ? scheduleNodes.map((node, i) => `
              <div class="note-block">
                <h4 class="doc-heading note-heading">Note ${i + 1}: ${esc(node.name)}</h4>
                <div class="stmt-table-wrap"><table class="stmt-table">
                  <thead>
                    <tr>
                      <th>Particulars</th>
                      <th class="num-col">${esc(fyEnd || "Current Year")}</th>
                      ${hasPY ? `<th class="num-col py-muted">Previous Year</th>` : ""}
                    </tr>
                  </thead>
                  <tbody>
                    ${node.children.map(child => `
                      <tr class="clickable-row ${state.selectedHead === child.name ? "clickable-row-active" : ""}" data-inspect-node="${esc(child.name)}">
                        <td style="padding-left:10px;">${esc(child.name)}</td>
                        <td class="num-col mono-num">${formatMoney(child.amounts?.cy)}</td>
                        ${hasPY ? `<td class="num-col mono-num py-muted">${formatMoney(child.amounts?.py)}</td>` : ""}
                      </tr>
                    `).join("")}
                    <tr class="total-row">
                      <td style="padding-left:4px;">Total ${esc(node.name)}</td>
                      <td class="num-col mono-num">${formatMoney(node.amounts?.cy)}</td>
                      ${hasPY ? `<td class="num-col mono-num py-muted">${formatMoney(node.amounts?.py)}</td>` : ""}
                    </tr>
                  </tbody>
                </table></div>
              </div>
            `).join("") : `<div class="empty-state">Notes to Accounts populate automatically once ledgers are mapped to heads.</div>`}
            ${(job.adjustments || []).length ? `
              <div class="note-block">
                <h4 class="doc-heading note-heading">Posted Year-End Adjustments (${job.adjustments.length})</h4>
                ${job.adjustments.map(j => `
                  <div style="display:flex;justify-content:space-between;padding:5px 0;font-size:13.5px;border-bottom:1px solid #f5f5f4;">
                    <span>${esc(j.purpose)}</span>
                    <span class="mono-num">${formatMoney(j.lines[0]?.debit || j.lines[0]?.credit || "0")}</span>
                  </div>
                `).join("")}
              </div>
            ` : ""}
          </div>
        `;
      }

      // Default: Balance Sheet
      const diffCy = stmt.balance_difference?.cy || "0";
      const tallied = Number(diffCy) === 0;
      return `
        <div class="paper-sheet">
          <div class="doc-header">
            <div class="doc-heading doc-entity">${esc(stmt.entity_name)}</div>
            <div class="doc-heading doc-title">Balance Sheet as at ${esc(fyEnd)}</div>
            <div class="doc-sub">${esc(ENTITY_LABEL[stmt.entity_type] || stmt.entity_type)} · ${unitLabel}</div>
          </div>
          <div class="stmt-table-wrap"><table class="stmt-table">
            <thead>
              <tr>
                <th>Particulars</th>
                <th class="num-col">${esc(fyEnd || "Current Year")}</th>
                ${hasPY ? `<th class="num-col py-muted">Previous Year</th>` : ""}
              </tr>
            </thead>
            <tbody>
              ${(stmt.sections || []).map(sec => renderNodeRows(sec, 0)).join("")}
            </tbody>
          </table></div>
          <div class="tally-bar">
            <span style="display:inline-flex;align-items:center;gap:6px;">
              <span class="dot ${tallied ? "dot-emerald" : "dot-rose"}"></span>
              ${tallied ? "Balance Sheet Tallied · Equity &amp; Liabilities == Assets" : `Difference: ₹${formatIndianNumber(diffCy, 2)}`}
            </span>
            <span class="mono-num" style="color:#78716c;">${job.books ? "Diff ₹" + formatIndianNumber(diffCy, 2) : "Exact Decimal"}</span>
          </div>
          ${stmt.pending_ca_review?.children?.length ? `
            <div style="margin-top:10px;font-size:11px;color:#92400e;">
              Pending CA classification: ${stmt.pending_ca_review.children.length} group(s) — review in the left Inspect tab.
            </div>
          ` : ""}
        </div>
      `;
    })();

    return `
      <div class="ws-wrap">
        <div class="ws-topbar">
          <div class="ws-breadcrumb">
            <button id="backToDashboardBtn" type="button" class="btn btn-ghost btn-xs">← Clients</button>
            <span class="sep">/</span>
            <select id="clientSwitcher" class="client-select">
              ${state.jobs.filter(j => j.tb).map(j => `<option value="${j.id}" ${j.id === job.id ? "selected" : ""}>${esc(j.clientName)}</option>`).join("")}
            </select>
            <span class="ws-meta">${esc(ENTITY_LABEL[job.entityType] || job.entityType)}</span>
          </div>
          <div class="ws-actions">
            <span class="status-inline mono-num"><span class="dot dot-emerald"></span>Dr = Cr ${formatCompactINR(job.sumDr)}</span>
            <button id="exportXlsxBtn" type="button" class="btn btn-outline">Excel</button>
            <button id="exportPdfBtn" type="button" class="btn btn-primary">Export PDF</button>
          </div>
        </div>

        <div id="workspaceSplit" class="ws-split" style="--left-pct:${state.splitPct}%">
          <section id="leftPane" class="left-pane">
            <div class="left-tabs">
              ${[
                { id: "inspect", label: `Inspect${attnCount ? ` (${attnCount})` : ""}` },
                { id: "adjustments", label: `Adjustments${jvCount ? ` (${jvCount})` : ""}` },
                { id: "settings", label: "Settings" },
                { id: "signoff", label: "Sign-Off" },
              ].map(t => `
                <button type="button" class="tab-link ${state.leftTab === t.id ? "active" : ""}" data-left-tab="${t.id}">${t.label}</button>
              `).join("")}
            </div>
            ${leftBodyHtml}
          </section>

          <div id="splitResizer" class="split-resizer" role="separator" aria-orientation="vertical" aria-label="Resize left and right panes" title="Drag to resize · Double-click to reset">
            <div class="split-rail"></div>
            <div class="split-knob"><span></span><span></span><span></span></div>
          </div>

          <section id="rightPane" class="right-pane">
            <div class="right-toolbar">
              <div class="seg-switch">
                <button type="button" class="${state.rightTab === "bs" ? "active" : ""}" data-right-tab="bs">Balance Sheet</button>
                <button type="button" class="${state.rightTab === "pl" ? "active" : ""}" data-right-tab="pl">Profit &amp; Loss</button>
                <button type="button" class="${state.rightTab === "cf" ? "active" : ""}" data-right-tab="cf">Cash Flow</button>
                ${job.books ? `
                  <button type="button" class="${state.rightTab === "schedules" ? "active" : ""}" data-right-tab="schedules">AS Schedules</button>
                  <button type="button" class="${state.rightTab === "cma" ? "active" : ""}" data-right-tab="cma">Bank Loan (CMA)</button>` : ""}
                ${job.books ? '</div><div class="seg-switch">' : ""}
                ${stmt?.appropriation ? `<button type="button" class="${state.rightTab === "appropriation" ? "active" : ""}" data-right-tab="appropriation">Appropriation</button>` : ""}
                <button type="button" class="${state.rightTab === "notes" ? "active" : ""}" data-right-tab="notes">Notes</button>
                <button type="button" class="${state.rightTab === "pdf" ? "active" : ""}" data-right-tab="pdf">PDF</button>
              </div>
              <div class="seg-switch">
                <button type="button" class="${state.unitMode === "rupees" ? "active" : ""}" data-unit-mode="rupees">₹ Exact</button>
                <button type="button" class="${state.unitMode === "lakhs" ? "active" : ""}" data-unit-mode="lakhs">₹ Lakhs</button>
                <button type="button" class="${state.unitMode === "crores" ? "active" : ""}" data-unit-mode="crores">₹ Cr</button>
              </div>
            </div>
            <div class="right-scroll ${state.rightTab === "pdf" ? "is-pdf" : ""}">${rightPaperHtml}</div>
          </section>
        </div>
      </div>
    `;
  }

  function triageCounterAccount(source) {
    if (source === "bank" || source === "books" || source === "loan") return "Bank Account";
    if (source === "GSTR-1" || source === "GSTR-2B" || source === "GSTR-3B") return "GST Payable";
    if (source === "26AS" || source === "AIS") return "TDS Payable";
    return "Sundry Creditors";
  }

  function triageHeadSide(amountDiff) {
    return String(amountDiff ?? "").trim().startsWith("-") ? "dr" : "cr";
  }

  function absDecimalStr(value) {
    const s = String(value ?? "0").trim();
    return s.startsWith("-") ? s.slice(1) : s;
  }

  function allTriageItems() {
    const tabs = state.triage.draft?.tabs || {};
    return TRIAGE_TABS.flatMap(t => tabs[t.id]?.items || []);
  }

  function findTriageItem(rowId) {
    return allTriageItems().find(item => item.id === rowId) || null;
  }

  function effectiveTriageDecision(item) {
    const rowEdit = state.triage.rowEdits[item.id];
    const batchEdit = state.triage.batchEdits[item.pattern_group_key];
    if (rowEdit?.action === "ask_client") {
      return {
        status: "parked",
        action: "ask_client",
        head: "",
        clientQueryText: rowEdit.client_query_text || item.client_query_text || "Please clarify this entry and share supporting documents.",
      };
    }
    if (rowEdit?.action === "approve" && rowEdit.head) {
      return {
        status: "staged",
        action: "approve",
        head: rowEdit.head,
        counterAccount: rowEdit.counter_account || triageCounterAccount(item.source),
        headSide: rowEdit.head_side || triageHeadSide(item.amount_diff),
        purpose: rowEdit.purpose || `CA approval · ${item.narration}`,
      };
    }
    if (!rowEdit && batchEdit?.head) {
      return {
        status: "staged",
        action: "approve_batch",
        head: batchEdit.head,
        counterAccount: batchEdit.counter_account || triageCounterAccount(item.source),
        headSide: batchEdit.head_side || triageHeadSide(item.amount_diff),
        purpose: batchEdit.purpose || `Batch approval · ${item.narration}`,
      };
    }
    return {
      status: "pending",
      action: null,
      head: rowEdit?.draftHead || "",
      clientQueryText: item.client_query_text || "",
    };
  }

  function computeTriageMetrics() {
    const tabs = state.triage.draft?.tabs || {};
    const tabStats = {};
    const unresolvedValues = [];
    const queryLines = [];
    const parkedItems = [];
    let stagedCount = 0;
    let approvedCount = 0;

    for (const tab of TRIAGE_TABS) {
      const items = tabs[tab.id]?.items || [];
      const tabUnresolved = [];
      let tabPending = 0;
      for (const item of items) {
        const eff = effectiveTriageDecision(item);
        const absAmt = absDecimalStr(item.amount_diff);
        if (eff.status === "staged") {
          stagedCount += 1;
          approvedCount += 1;
        } else {
          tabUnresolved.push(absAmt);
          unresolvedValues.push(absAmt);
          if (eff.status === "parked") {
            stagedCount += 1;
            parkedItems.push({ item, question: eff.clientQueryText });
            const label = String(item.narration || "").replace(/\s+/g, " ").trim();
            queryLines.push(`${queryLines.length + 1}. ${item.source} · ${label} · ₹${item.amount_diff} — ${eff.clientQueryText}`);
          } else {
            tabPending += 1;
          }
        }
      }
      tabStats[tab.id] = {
        total: items.length,
        pending: tabPending,
        unresolvedInr: exactSumDecimals(tabUnresolved),
      };
    }

    return {
      unresolvedCount: unresolvedValues.length,
      totalUnresolvedInr: exactSumDecimals(unresolvedValues),
      stagedCount,
      approvedCount,
      parkedItems,
      whatsappText: queryLines.join("\n"),
      tabStats,
    };
  }

  function buildTriageDecisions() {
    const decisions = {};
    for (const [pattern, batch] of Object.entries(state.triage.batchEdits)) {
      if (batch?.head) {
        decisions[pattern] = {
          action: "approve_batch",
          head: batch.head,
          counter_account: batch.counter_account,
          head_side: batch.head_side,
          purpose: batch.purpose,
        };
      }
    }
    for (const [rowId, edit] of Object.entries(state.triage.rowEdits)) {
      if (edit?.action === "approve" && edit.head) {
        decisions[rowId] = {
          action: "approve",
          head: edit.head,
          counter_account: edit.counter_account,
          head_side: edit.head_side,
          purpose: edit.purpose,
        };
      } else if (edit?.action === "ask_client") {
        decisions[rowId] = {
          action: "ask_client",
          client_query_text: edit.client_query_text,
        };
      }
    }
    return decisions;
  }

  function triagePostDisabled(metrics) {
    return !metrics.stagedCount || state.triage.loading || state.triage.closed ||
      Boolean(state.triage.books && metrics.stagedCount < state.triage.exceptions.length);
  }

  function reviewStatus(status) {
    return status === "staged" ? "Approved" : status === "parked" ? "Question parked" : "Pending";
  }

  function reviewSummary(count, amount) {
    return `${count} ${count === 1 ? "item" : "items"} · ₹${formatIndianNumber(amount, 2)} waiting for your sign-off`;
  }

  function refreshTriageLiveChrome() {
    const m = computeTriageMetrics();
    const counterEl = document.getElementById("triageUnresolvedInr");
    if (counterEl) counterEl.textContent = reviewSummary(m.unresolvedCount, m.totalUnresolvedInr);
    const stagedEl = document.getElementById("triageStagedCount");
    if (stagedEl) stagedEl.textContent = `${m.approvedCount} approved`;
    document.getElementById("triageQueryDrawer").hidden = !m.parkedItems.length;
    const parkedEl = document.getElementById("triageParkedCount");
    if (parkedEl) parkedEl.textContent = `${m.parkedItems.length} parked`;
    const postBtn = document.getElementById("triageConfirmPostBtn");
    if (postBtn) postBtn.disabled = triagePostDisabled(m);

    for (const tab of TRIAGE_TABS) {
      const meta = document.getElementById(`triageTabMeta-${tab.id}`);
      const st = m.tabStats[tab.id];
      if (meta && st) meta.textContent = `${st.total} · ₹${formatIndianNumber(st.unresolvedInr, 2)}`;
    }

    document.querySelectorAll("tr.triage-row").forEach(tr => {
      const rowId = tr.getAttribute("data-triage-row-id");
      const item = findTriageItem(rowId);
      if (!item) return;
      const eff = effectiveTriageDecision(item);
      tr.classList.toggle("is-staged", eff.status === "staged");
      tr.classList.toggle("is-parked", eff.status === "parked");
      const badge = tr.querySelector(".triage-status-badge");
      if (badge) {
        badge.classList.toggle("is-staged", eff.status === "staged");
        badge.classList.toggle("is-parked", eff.status === "parked");
        badge.textContent = reviewStatus(eff.status);
      }
    });

    const drawerBody = document.getElementById("triageQueryDrawerBody");
    if (drawerBody) {
      drawerBody.innerHTML = renderTriageDrawerBody(m);
      const copyBtn = document.getElementById("triageCopyWhatsappBtn");
      if (copyBtn) copyBtn.onclick = () => copyTriageWhatsapp(m.whatsappText);
    }
  }

  async function copyTriageWhatsapp(text) {
    if (!text) {
      showToast("No parked client queries to copy yet.", "amber");
      return;
    }
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      }
      state.triage.lastCopiedWhatsapp = text;
      showToast("WhatsApp client query copied.", "emerald");
    } catch {
      state.triage.lastCopiedWhatsapp = text;
      showToast("WhatsApp query ready to copy.", "emerald");
    }
  }

  async function loadBooksTriage(exceptions, opts = {}) {
    state.triage.loading = true;
    state.triage.error = "";
    try {
      const resp = await fetch("/api/books/triage", postJson({
        exceptions,
        user_id: opts.userId || state.userId,
      }));
      updateCost(resp);
      const data = await resp.json().catch(() => ({}));
      if (resp.status !== 422 && !resp.ok) {
        throw new Error(typeof data.detail === "string" ? data.detail : "Could not load entries for review.");
      }
      if (!data.review_draft) {
        throw new Error(typeof data.detail === "string" ? data.detail : "No entries available for review.");
      }
      state.triage = {
        exceptions: [...exceptions],
        draft: data.review_draft,
        activeTab: opts.activeTab || "bank_cash",
        postingDate: opts.postingDate || state.triage.postingDate || "2026-03-31",
        rowEdits: {},
        batchEdits: {},
        postedResult: null,
        loading: false,
        error: "",
      };
      state.view = "triage";
      render();
      return data;
    } catch (err) {
      state.triage.loading = false;
      state.triage.error = err.message;
      showToast(err.message, "amber");
      throw err;
    }
  }

  async function applyBooksTriage() {
    const metrics = computeTriageMetrics();
    if (metrics.stagedCount === 0) {
      showToast("Add at least one approval or client query first.", "amber");
      return null;
    }
    state.triage.loading = true;
    render();
    try {
      if (state.triage.books) {
        return await closeBooks(state.triage.books, buildTriageDecisions(), state.triage.postingDate);
      }
      const data = await apiJson(await fetch("/api/books/triage/apply", postJson({
        exceptions: state.triage.exceptions,
        decisions: buildTriageDecisions(),
        posting_date: state.triage.postingDate,
      })));
      state.triage.postedResult = data;
      state.triage.loading = false;
      render();
      showToast(`Posted ${data.vouchers.length} balanced voucher(s) (drift ₹${data.drift}).`, "emerald");
      return data;
    } catch (err) {
      state.triage.loading = false;
      state.triage.error = err.message;
      render();
      showToast(err.message, "amber");
      throw err;
    }
  }

  function renderTriageDrawerBody(m) {
    if (!m.parkedItems.length) {
      return "";
    }
    const listHtml = m.parkedItems.map(({ item, question }) => `
      <div class="triage-voucher-item">
        <div><strong>${esc(item.narration)}</strong> · <span class="mono-num">₹${formatIndianNumber(String(item.amount_diff), 2)}</span></div>
        <div style="color:var(--ink-secondary);margin-top:3px;">${esc(question)}</div>
      </div>
    `).join("");
    return `
      <div class="triage-voucher-list">${listHtml}</div>
      <textarea id="triageWhatsappPreview" class="triage-whatsapp-box" readonly>${esc(m.whatsappText)}</textarea>
      <button id="triageCopyWhatsappBtn" type="button" class="btn btn-outline btn-xs">Copy WhatsApp Query</button>
    `;
  }

  function renderBooksTriage() {
    if (!state.triage.draft) return renderDashboard();

    const m = computeTriageMetrics();
    const activeItems = state.triage.draft.tabs?.[state.triage.activeTab]?.items || [];
    const tabsHtml = TRIAGE_TABS.map(tab => {
      const st = m.tabStats[tab.id] || { total: 0, unresolvedInr: "0.00" };
      return `
        <button type="button" class="triage-tab-btn ${state.triage.activeTab === tab.id ? "active" : ""}" data-triage-tab="${tab.id}">
          <span>${esc(tab.label)}</span>
          <span id="triageTabMeta-${tab.id}" class="triage-tab-meta mono-num">${st.total} · ₹${formatIndianNumber(st.unresolvedInr, 2)}</span>
        </button>
      `;
    }).join("");

    const rowsHtml = activeItems.length ? activeItems.map((item, idx) => {
      const eff = effectiveTriageDecision(item);
      const isDr = String(item.amount_diff).startsWith("-");
      const dateLabel = item.metadata?.date || state.triage.postingDate;
      const statusText = reviewStatus(eff.status);
      const aiHead = item.suggested_head === "MANUAL_CA_REVIEW" ? "" : item.suggested_head;
      const hint = aiHead ? `${state.triage.books ? "Suggested" : "AI suggestion"} · ${aiHead}` : "Choose a ledger or ask the client";
      return `
        <tr class="triage-row ${eff.status === "staged" ? "is-staged" : eff.status === "parked" ? "is-parked" : ""}"
            data-triage-row-id="${esc(item.id)}"
            data-pattern-key="${esc(item.pattern_group_key)}">
          <td>
            <div class="triage-evidence-top">
              <span class="triage-narration">${esc(item.narration)}</span>
              <span class="triage-amount mono-num ${isDr ? "is-dr" : "is-cr"}">₹${formatIndianNumber(String(item.amount_diff), 2)}</span>
            </div>
            <div class="triage-evidence-meta">
              <span class="mono-num">${esc(dateLabel)}</span>
              <span>${esc(item.source)} · ${esc(item.code.replaceAll("_", " "))}</span>
              <span class="triage-status-badge ${eff.status === "staged" ? "is-staged" : eff.status === "parked" ? "is-parked" : ""}">${statusText}</span>
            </div>
          </td>
          <td>
            <input type="text"
                   class="triage-ledger-input"
                   list="triageLedgerHeadsList"
                   data-triage-input-id="${esc(item.id)}"
                   data-triage-row-idx="${idx}"
                   data-pattern-key="${esc(item.pattern_group_key)}"
                   placeholder="Enter ledger head" aria-label="Ledger for ${esc(item.narration)}"
                   value="${esc(eff.head)}" />
            <div class="triage-ai-hint" title="${esc(caWording(item.rationale || hint))}">${esc(hint)}</div>
          </td>
        </tr>
      `;
    }).join("") : `<tr><td colspan="2"><div class="empty-note">No exceptions in this tab.</div></td></tr>`;

    const posted = state.triage.postedResult;
    const postedHtml = posted ? `
      <section id="triagePostedResult" class="triage-posted-card">
        <div class="triage-drawer-head">
          <h3 class="triage-drawer-title">Posted Vouchers (${posted.vouchers.length}) · Drift ₹${esc(posted.drift)}</h3>
          <span class="ca-balanced-pill mono-num">Dr ₹${formatIndianNumber(posted.total_dr, 2)} = Cr ₹${formatIndianNumber(posted.total_cr, 2)}</span>
        </div>
        <div class="triage-voucher-list">
          ${posted.vouchers.map(v => `
            <div class="triage-voucher-item">
              <div><strong>${esc(v.purpose)}</strong> · <span class="mono-num">${esc(v.date)}</span> · Drift ₹${esc(v.drift)}</div>
              <div class="mono-num" style="color:var(--ink-secondary);margin-top:3px;">
                ${v.lines.map(l => `${esc(l.account)}: Dr ₹${esc(l.dr)} / Cr ₹${esc(l.cr)}`).join(" | ")}
              </div>
            </div>
          `).join("")}
        </div>
        ${posted.client_queries ? `<div style="font-size:12.5px;"><strong>Consolidated Client Queries:</strong><pre class="triage-whatsapp-box" style="min-height:80px;margin:6px 0 0;">${esc(posted.client_queries)}</pre></div>` : ""}
      </section>
    ` : "";

    if (state.triage.closed) return `<div class="triage-cockpit">${postedHtml}</div>`;

    const headsList = TRIAGE_LEDGER_HEADS.map(h => `<option value="${esc(h)}"></option>`).join("");

    return `
      <div class="triage-cockpit">
        <datalist id="triageLedgerHeadsList">${headsList}</datalist>
        <div class="triage-header">
          <div class="triage-header-left">
            <div>
              <h1 class="page-title">Needs Your Review</h1>
              <div id="triageUnresolvedInr" aria-live="polite">${reviewSummary(m.unresolvedCount, m.totalUnresolvedInr)}</div>
            </div>
          </div>
          <div class="triage-header-right">
            <span id="triageStagedCount">${m.approvedCount} approved</span>
            <label>Posting date
              <input id="triagePostingDate" type="date" class="input triage-date-input mono-num" value="${esc(state.triage.postingDate)}" />
            </label>
            <button id="triageConfirmPostBtn" type="button" class="btn btn-primary" ${triagePostDisabled(m) ? "disabled" : ""}>
              Confirm &amp; Post
            </button>
          </div>
        </div>

        <div class="triage-tabs" role="tablist" aria-label="Accounts for review">${tabsHtml}</div>

        <div class="triage-grid">
          <div class="triage-table-wrap">
            <table class="triage-table">
              <thead>
                <tr>
                  <th style="width:52%;">Entry and difference</th>
                  <th style="width:48%;">Ledger head</th>
                </tr>
              </thead>
              <tbody>${rowsHtml}</tbody>
            </table>
          </div>

          <aside id="triageQueryDrawer" class="triage-drawer" ${m.parkedItems.length ? "" : "hidden"}>
            <div class="triage-drawer-head">
              <h3 class="triage-drawer-title">WhatsApp Client Questions</h3>
              <span id="triageParkedCount">${m.parkedItems.length} parked</span>
            </div>
            <div id="triageQueryDrawerBody">${renderTriageDrawerBody(m)}</div>
          </aside>
        </div>

        <footer class="triage-kbd-bar">
          <span><kbd>Enter</kbd> accept</span> · <span>Type to edit</span> ·
          <span><kbd>Ctrl+Shift+A</kbd> apply to similar</span> · <span><kbd>Alt+Q</kbd> ask client</span>
        </footer>
        <button id="triageBackBtn" type="button" class="btn btn-ghost">← Clients</button>
        ${postedHtml}
      </div>
    `;
  }

  let lastRenderKey = "";

  function render() {
    document.body.classList.toggle("view-workspace", state.view === "workspace");
    document.getElementById("navDashboardBtn").classList.toggle("active", state.view === "dashboard");
    const job = getJob();
    const pdfReview = job?.status === "ca_review" && job.reviewDraft;
    const workspace = document.getElementById("navWorkspaceBtn");
    workspace.disabled = !job?.tb || Boolean(pdfReview);
    workspace.classList.toggle("active", state.view === "workspace" && !pdfReview);
    const review = document.getElementById("navTriageBtn");
    if (review) {
      const showPosted = state.triage.closed && state.triage.jobId === job?.id;
      review.disabled = !pdfReview && (!state.triage.draft || (state.triage.closed && !showPosted));
      review.classList.toggle("active", state.view === "triage" || Boolean(pdfReview && state.view === "workspace"));
      review.textContent = showPosted && !pdfReview ? "2 · Posted vouchers" : "2 · Needs Your Review";
    }

    const renderKey = `${state.view}:${state.activeJobId || ""}:${state.leftTab}:${state.rightTab}:${state.triage.activeTab}`;
    const prevLeft = document.querySelector(".left-body")?.scrollTop ?? 0;
    const prevRight = document.querySelector(".right-scroll")?.scrollTop ?? 0;
    const preserveScroll = renderKey === lastRenderKey && state.view === "workspace";
    lastRenderKey = renderKey;

    const root = document.getElementById("appRoot");
    root.innerHTML = state.view === "dashboard"
      ? renderDashboard()
      : state.view === "triage"
        ? renderBooksTriage()
        : renderWorkspace();
    bindViewEvents();

    if (preserveScroll) {
      const leftEl = document.querySelector(".left-body");
      const rightEl = document.querySelector(".right-scroll");
      if (leftEl) leftEl.scrollTop = prevLeft;
      if (rightEl) rightEl.scrollTop = prevRight;
    }
  }

  function bindViewEvents() {
    bindBooks();
    const fileInput = document.getElementById("fileUploadInput");

    // Page 1 events
    const addBoxBtn = document.getElementById("addUploadBoxBtn");
    if (addBoxBtn) {
      addBoxBtn.onclick = () => {
        const n = state.uploadBoxes.length + 1;
        state.uploadBoxes.push({ id: `box-${Date.now()}-${n}`, label: `Company ${n}`, files: [], conflict: null });
        render();
      };
    }

    document.querySelectorAll("[data-browse-box]").forEach(btn => {
      btn.onclick = e => {
        e.stopPropagation();
        state.activeUploadBoxId = btn.getAttribute("data-browse-box");
        fileInput.click();
      };
    });

    document.querySelectorAll("[data-drop-box]").forEach(box => {
      const boxId = box.getAttribute("data-drop-box");
      box.onclick = () => { state.activeUploadBoxId = boxId; fileInput.click(); };
      box.ondragover = e => { e.preventDefault(); box.classList.add("drag-over"); };
      box.ondragleave = () => box.classList.remove("drag-over");
      box.ondrop = e => {
        e.preventDefault();
        box.classList.remove("drag-over");
        if (e.dataTransfer.files?.length) handleBoxUpload(boxId, e.dataTransfer.files);
      };
    });

    document.querySelectorAll("[data-remove-box]").forEach(btn => {
      btn.onclick = e => {
        e.stopPropagation();
        state.uploadBoxes = state.uploadBoxes.filter(b => b.id !== btn.getAttribute("data-remove-box"));
        render();
      };
    });

    document.querySelectorAll("[data-conflict-split]").forEach(btn => {
      btn.onclick = () => resolveConflictSplit(btn.getAttribute("data-conflict-split"));
    });
    document.querySelectorAll("[data-conflict-keep]").forEach(btn => {
      btn.onclick = () => resolveConflictKeep(btn.getAttribute("data-conflict-keep"), Number(btn.getAttribute("data-keep-idx")));
    });
    document.querySelectorAll("[data-conflict-clear]").forEach(btn => {
      btn.onclick = () => {
        const box = state.uploadBoxes.find(b => b.id === btn.getAttribute("data-conflict-clear"));
        if (box) { box.files = []; box.conflict = null; render(); }
      };
    });

    const dashSearch = document.getElementById("dashboardSearch");
    if (dashSearch) {
      dashSearch.oninput = e => {
        state.searchQuery = e.target.value;
        const pos = e.target.selectionStart;
        render();
        const el = document.getElementById("dashboardSearch");
        if (el) { el.focus(); el.setSelectionRange(pos, pos); }
      };
    }

    document.querySelectorAll("[data-filter-status]").forEach(btn => {
      btn.onclick = () => { state.filterStatus = btn.getAttribute("data-filter-status"); render(); };
    });

    document.querySelectorAll('[data-action="open-job"]').forEach(btn => {
      btn.onclick = () => {
        state.activeJobId = btn.getAttribute("data-job-id");
        state.view = "workspace";
        state.leftTab = "inspect";
        state.rightTab = "bs";
        state.selectedHead = null;
        state.selectedCfRow = null;
        state.quickLedgerSearch = "";
        render();
      };
    });

    document.querySelectorAll('[data-action="inspect-blocked"]').forEach(btn => {
      btn.onclick = () => {
        const job = getJob(btn.getAttribute("data-job-id"));
        if (!job) return;
        openModal(
          "Could not accept this trial balance",
          job.fileName,
          `<div style="padding:10px 12px;border-radius:7px;background:#fff1f2;border:1px solid #fecdd3;color:#9f1239;">${esc(job.blockReason || "The Trial Balance failed exact validation.")}</div>
           ${job.blockDiff ? `<div class="mono-num">Dr − Cr difference ₹${formatIndianNumber(job.blockDiff, 2)}</div>` : ""}
           ${job.uploadError ? `<output id="status" hidden>${esc(job.uploadError)}</output>` : ""}`,
          null,
          null
        );
        // Retain the original rejection for support while showing the CA the recovery advice.
        const status = document.getElementById("status");
        if (status && status.textContent !== job.blockReason && navigator.clipboard) {
          const copy = document.createElement("button");
          copy.className = "btn btn-ghost btn-xs";
          copy.textContent = "Copy error details for support";
          copy.onclick = async () => {
            try {
              await navigator.clipboard.writeText(status.textContent);
              showToast("Error details copied.");
            } catch {
              showToast("Could not copy error details.", "amber");
            }
          };
          status.after(copy);
        }
      };
    });

    const exportReadyBtn = document.getElementById("exportReadyBtn");
    if (exportReadyBtn) {
      exportReadyBtn.onclick = async () => {
        const ready = state.jobs.filter(j => j.status === "ready");
        for (const j of ready) {
          try { await downloadJobExport(j, "pdf"); } catch (e) { showToast(e.message, "amber"); }
        }
      };
    }

    // Page 2 events
    const backBtn = document.getElementById("backToDashboardBtn");
    if (backBtn) backBtn.onclick = () => { state.view = "dashboard"; render(); };

    const switcher = document.getElementById("clientSwitcher");
    if (switcher) {
      switcher.onchange = e => {
        state.activeJobId = e.target.value;
        state.selectedHead = null;
        state.selectedCfRow = null;
        state.quickLedgerSearch = "";
        render();
      };
    }

    document.querySelectorAll("[data-left-tab]").forEach(btn => {
      btn.onclick = () => { state.leftTab = btn.getAttribute("data-left-tab"); render(); };
    });

    document.querySelectorAll("[data-right-tab]").forEach(btn => {
      btn.onclick = () => {
        state.rightTab = btn.getAttribute("data-right-tab");
        render();
        const job = getJob();
        if (state.rightTab === "pdf" && job && !job.pdfUrl) {
          refreshJobPdf(job).catch(err => showToast(err.message, "amber"));
        }
      };
    });

    document.querySelectorAll("[data-unit-mode]").forEach(btn => {
      btn.onclick = () => { state.unitMode = btn.getAttribute("data-unit-mode"); render(); };
    });

    document.querySelectorAll("[data-inspect-node]").forEach(row => {
      row.onclick = () => {
        state.selectedHead = row.getAttribute("data-inspect-node");
        state.selectedCfRow = null;
        state.leftTab = "inspect";
        render();
      };
    });

    document.querySelectorAll("[data-inspect-cf]").forEach(row => {
      row.onclick = () => {
        state.selectedHead = null;
        state.selectedCfRow = {
          key: row.getAttribute("data-inspect-cf"),
          label: row.getAttribute("data-inspect-cf-label") || row.getAttribute("data-inspect-cf"),
        };
        state.leftTab = "inspect";
        render();
      };
    });

    const cfGotoJv = document.getElementById("cfGotoJvBtn");
    if (cfGotoJv) cfGotoJv.onclick = () => { state.leftTab = "adjustments"; render(); };

    const clearInspect = document.getElementById("clearInspectBtn");
    if (clearInspect) clearInspect.onclick = () => { state.selectedHead = null; state.selectedCfRow = null; render(); };

    const quickSearch = document.getElementById("quickLedgerSearchInput");
    if (quickSearch) {
      quickSearch.oninput = e => {
        state.quickLedgerSearch = e.target.value;
        const pos = e.target.selectionStart;
        render();
        const el = document.getElementById("quickLedgerSearchInput");
        if (el) { el.focus(); el.setSelectionRange(pos, pos); }
      };
    }

    const aiBtn = document.getElementById("aiSuggestBtn");
    if (aiBtn) aiBtn.onclick = () => suggestJobMappings(getJob());

    const toggleAutoBtn = document.getElementById("toggleAutoMatchedBtn");
    if (toggleAutoBtn) {
      toggleAutoBtn.onclick = () => { state.showAutoMatched = !state.showAutoMatched; render(); };
    }

    const approveAutoBtn = document.getElementById("approveAutoMatchedBtn");
    if (approveAutoBtn) {
      approveAutoBtn.onclick = async () => {
        const job = getJob();
        if (!job) return;
        const pending = collectPendingReasons(job.statement?.pending_ca_review);
        const warned = new Set((job.statement?.warnings || []).map(w => w.ledger_name));
        let count = 0;
        for (const name of jobLedgerNames(job)) {
          const m = job.mappings[name];
          const s = (job.suggestions || []).find(item => item.ledger_name === name);
          if (m?.head && !m.ca_approved && s && Number(s.confidence) >= 0.85 && !pending.has(name) && !warned.has(name)) {
            m.ca_approved = true;
            count += 1;
          }
        }
        try {
          await compileJob(job);
          showToast(`Approved ${count} high-confidence ledgers.`, "emerald");
        } catch (err) { showToast(err.message, "amber"); }
      };
    }

    document.querySelectorAll("[data-goto-settings]").forEach(btn => {
      btn.onclick = () => { state.leftTab = "settings"; render(); };
    });

    document.querySelectorAll("[data-ledger-head]").forEach(sel => {
      sel.onchange = async e => {
        const job = getJob();
        const name = sel.getAttribute("data-ledger-head");
        if (!job || !job.mappings[name]) return;
        job.mappings[name].head = e.target.value;
        job.mappings[name].ca_approved = false;
        try { await compileJob(job); } catch (err) { showToast(err.message, "amber"); }
      };
    });

    document.querySelectorAll("[data-ledger-subhead]").forEach(sel => {
      sel.onchange = async e => {
        const job = getJob();
        const name = sel.getAttribute("data-ledger-subhead");
        if (!job || !job.mappings[name]) return;
        job.mappings[name].sub_head = e.target.value;
        job.mappings[name].ca_approved = false;
        try { await compileJob(job); } catch (err) { showToast(err.message, "amber"); }
      };
    });

    document.querySelectorAll("[data-ledger-contra]").forEach(chk => {
      chk.onchange = async e => {
        const job = getJob();
        const name = chk.getAttribute("data-ledger-contra");
        if (!job || !job.mappings[name]) return;
        job.mappings[name].is_contra = e.target.checked;
        try { await compileJob(job); } catch (err) { showToast(err.message, "amber"); }
      };
    });

    document.querySelectorAll("[data-ledger-approve]").forEach(btn => {
      btn.onclick = async () => {
        const job = getJob();
        const name = btn.getAttribute("data-ledger-approve");
        if (!job || !job.mappings[name]) return;
        job.mappings[name].ca_approved = true;
        try { await compileJob(job); showToast(`Confirmed "${name}".`, "emerald"); } catch (err) { showToast(err.message, "amber"); }
      };
    });

    document.querySelectorAll("[data-ledger-unapprove]").forEach(btn => {
      btn.onclick = async () => {
        const job = getJob();
        const name = btn.getAttribute("data-ledger-unapprove");
        if (!job || !job.mappings[name]) return;
        job.mappings[name].ca_approved = false;
        try { await compileJob(job); } catch (err) { showToast(err.message, "amber"); }
      };
    });

    // Year-end JVs
    document.querySelectorAll("[data-jv-preset]").forEach(btn => {
      btn.onclick = () => {
        const p = btn.getAttribute("data-jv-preset");
        if (p === "tax") state.jvForm = { type: "accrual_provision", drAccount: "Income Tax Expense", crAccount: "Provision for Income Tax", amount: "420000.00", purpose: "Provision for Income Tax" };
        if (p === "audit") state.jvForm = { type: "accrual_provision", drAccount: "Statutory Audit Fees", crAccount: "Audit Fees Payable", amount: "150000.00", purpose: "Statutory Audit Fees Provision" };
        if (p === "dep") state.jvForm = { type: "depreciation", drAccount: "Depreciation Expense", crAccount: "Accumulated Depreciation", amount: "250000.00", purpose: "Year-end Depreciation True-Up" };
        render();
      };
    });

    const jvForm = document.getElementById("jvForm");
    if (jvForm) {
      jvForm.onsubmit = async e => {
        e.preventDefault();
        const job = getJob();
        if (!job) return;
        const type = document.getElementById("jvType").value;
        const drAcc = document.getElementById("jvDrAccount").value.trim();
        const crAcc = document.getElementById("jvCrAccount").value.trim();
        const amt = document.getElementById("jvAmount").value.trim();
        const purpose = document.getElementById("jvPurpose").value.trim();
        if (!drAcc || !crAcc || drAcc === crAcc) { showToast("Debit and Credit ledgers must be non-empty and different.", "amber"); return; }
        if (!/^\d+(?:\.\d+)?$/.test(amt) || Number(amt) <= 0) { showToast("Enter a positive exact decimal amount.", "amber"); return; }
        if (!purpose) { showToast("Written purpose is required.", "amber"); return; }

        const entry = {
          adjustment_id: `year-end-${Date.now()}-${++state.jvSeq}`,
          adjustment_type: type,
          source: "human",
          purpose,
          lines: [
            { account_name: drAcc, debit: amt, credit: "0" },
            { account_name: crAcc, debit: "0", credit: amt },
          ],
        };
        job.adjustments.push(entry);
        try {
          await compileJob(job);
          showToast("Balanced year-end JV posted.", "emerald");
        } catch (err) {
          job.adjustments.pop();
          showToast(err.message, "amber");
          render();
        }
      };
    }

    document.querySelectorAll("[data-remove-jv]").forEach(btn => {
      btn.onclick = async () => {
        const job = getJob();
        if (!job) return;
        const id = btn.getAttribute("data-remove-jv");
        job.adjustments = job.adjustments.filter(j => j.adjustment_id !== id);
        try { await compileJob(job); showToast("Removed adjustment JV."); } catch (err) { showToast(err.message, "amber"); }
      };
    });

    // Settings
    const confirmSettings = document.getElementById("confirmSettingsBtn");
    if (confirmSettings) {
      confirmSettings.onclick = async () => {
        const job = getJob();
        if (!job) return;
        const prevType = job.entityType;
        job.tb.header.entity_name = document.getElementById("setEntityName").value.trim() || job.tb.header.entity_name;
        job.clientName = job.tb.header.entity_name;
        job.entityType = document.getElementById("setEntityType").value;
        job.layout = document.getElementById("setLayout").value;
        job.tb.header.financial_year_start = document.getElementById("setFyStart").value;
        job.tb.header.financial_year_end = document.getElementById("setFyEnd").value;
        const partnersEl = document.getElementById("setPartners");
        if (partnersEl) {
          try { job.partners = JSON.parse(partnersEl.value); }
          catch { showToast("Check the partner terms and try again.", "amber"); return; }
        }
        if (prevType !== job.entityType) {
          job.mappings = {};
          job.suggestions = [];
        }
        job.assumptions = [];
        try {
          await compileJob(job);
          showToast("FY, entity, and layout confirmed.", "emerald");
        } catch (err) { showToast(err.message, "amber"); }
      };
    }

    document.querySelectorAll("[data-job-mode]").forEach(btn => {
      btn.onclick = () => {
        const job = getJob();
        if (!job) return;
        job.mode = btn.getAttribute("data-job-mode");
        render();
      };
    });

    const refreshBtn = document.getElementById("refreshPdfBtn");
    if (refreshBtn) {
      refreshBtn.onclick = () => refreshJobPdf(getJob()).catch(err => showToast(err.message, "amber"));
    }

    const pdfBtn = document.getElementById("exportPdfBtn");
    if (pdfBtn) pdfBtn.onclick = () => downloadJobExport(getJob(), "pdf").catch(err => showToast(err.message, "amber"));

    const xlsxBtn = document.getElementById("exportXlsxBtn");
    if (xlsxBtn) xlsxBtn.onclick = () => downloadJobExport(getJob(), "xlsx").catch(err => showToast(err.message, "amber"));

    // CA PDF Review Cockpit bindings
    const caJob = getJob();
    if (caJob && caJob.status === "ca_review") {
      updateCaReviewTotalsBar(caJob);
      const jumpPdf = (pg) => {
        const p = Math.max(1, Number(pg) || 1);
        caJob.reviewPage = p;
        const frame = document.getElementById("caReviewPdfFrame");
        const label = document.getElementById("caPdfPageLabel");
        if (frame && caJob.sourcePdfUrl) frame.src = `${caJob.sourcePdfUrl}#page=${p}&navpanes=0&view=FitH`;
        if (label) label.textContent = `Source PDF · Page ${p}`;
      };
      document.querySelectorAll("[data-ca-jump-page]").forEach(btn => {
        btn.onclick = () => {
          jumpPdf(btn.getAttribute("data-ca-jump-page"));
          const rowIdx = btn.getAttribute("data-ca-jump-row");
          if (rowIdx != null) {
            const el = document.getElementById(`ca-rev-row-${rowIdx}`);
            if (el) el.scrollIntoView({ block: "center", behavior: "smooth" });
          }
        };
      });
      const prevBtn = document.getElementById("caPdfPrevBtn");
      const nextBtn = document.getElementById("caPdfNextBtn");
      if (prevBtn) prevBtn.onclick = () => jumpPdf((caJob.reviewPage || 1) - 1);
      if (nextBtn) nextBtn.onclick = () => jumpPdf((caJob.reviewPage || 1) + 1);
      document.querySelectorAll("[data-ca-idx]").forEach(inp => {
        inp.oninput = e => {
          const idx = Number(inp.getAttribute("data-ca-idx"));
          const field = inp.getAttribute("data-ca-field");
          if (caJob.reviewRows[idx]) {
            caJob.reviewRows[idx][field] = e.target.value;
            updateCaReviewTotalsBar(caJob);
          }
        };
      });
      document.querySelectorAll("[data-ca-swap]").forEach(btn => {
        btn.onclick = () => {
          const idx = Number(btn.getAttribute("data-ca-swap"));
          const row = caJob.reviewRows[idx];
          if (!row) return;
          const tmp = row.debit; row.debit = row.credit; row.credit = tmp;
          render();
        };
      });
      const confirmBtn = document.getElementById("confirmCaReviewBtn");
      if (confirmBtn) confirmBtn.onclick = () => compileFromCaReview(caJob);
    }

    // Thin draggable sliding knob between Left and Right pane
    const resizer = document.getElementById("splitResizer");
    const splitEl = document.getElementById("workspaceSplit");
    if (resizer && splitEl) {
      resizer.onpointerdown = e => {
        e.preventDefault();
        resizer.setPointerCapture(e.pointerId);
        document.body.classList.add("split-resizing");
        const rect = splitEl.getBoundingClientRect();
        const onMove = ev => {
          const pct = Math.max(28, Math.min(62, Math.round((((ev.clientX - rect.left) / rect.width) * 100) * 10) / 10));
          state.splitPct = pct;
          splitEl.style.setProperty("--left-pct", `${pct}%`);
        };
        const onUp = () => {
          document.body.classList.remove("split-resizing");
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
        };
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
      };
      resizer.ondblclick = () => {
        state.splitPct = 41;
        splitEl.style.setProperty("--left-pct", "41%");
        showToast("Reset pane split to default.");
      };
    }
    // Books 422 Triage Cockpit bindings
    const triageBack = document.getElementById("triageBackBtn");
    if (triageBack) triageBack.onclick = () => { state.view = "dashboard"; render(); };

    const triageDate = document.getElementById("triagePostingDate");
    if (triageDate) triageDate.onchange = e => { state.triage.postingDate = e.target.value || "2026-03-31"; };

    document.querySelectorAll("[data-triage-tab]").forEach(btn => {
      btn.onclick = () => {
        state.triage.activeTab = btn.getAttribute("data-triage-tab");
        render();
      };
    });

    const copyWhatsappBtn = document.getElementById("triageCopyWhatsappBtn");
    if (copyWhatsappBtn) {
      copyWhatsappBtn.onclick = () => copyTriageWhatsapp(computeTriageMetrics().whatsappText);
    }

    const confirmTriagePostBtn = document.getElementById("triageConfirmPostBtn");
    if (confirmTriagePostBtn) {
      confirmTriagePostBtn.onclick = () => applyBooksTriage().catch(() => {});
    }

    const triageInputs = [...document.querySelectorAll(".triage-ledger-input")];
    triageInputs.forEach((inp, idx) => {
      const rowId = inp.getAttribute("data-triage-input-id");
      const pattern = inp.getAttribute("data-pattern-key");
      const item = findTriageItem(rowId);
      if (!item) return;

      inp.oninput = e => {
        const raw = e.target.value;
        const trimmed = raw.trim();
        if (trimmed && trimmed !== "MANUAL_CA_REVIEW") {
          state.triage.rowEdits[rowId] = {
            action: "approve",
            head: trimmed,
            draftHead: raw,
            counter_account: triageCounterAccount(item.source),
            head_side: triageHeadSide(item.amount_diff),
            purpose: `CA approval · ${item.narration}`,
          };
        } else if (trimmed) {
          state.triage.rowEdits[rowId] = { action: "draft", draftHead: raw };
        } else {
          delete state.triage.rowEdits[rowId];
        }
        refreshTriageLiveChrome();
      };

      inp.onkeydown = e => {
        if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "a") {
          e.preventDefault();
          const head = inp.value.trim() || (item.suggested_head && item.suggested_head !== "MANUAL_CA_REVIEW" ? item.suggested_head : "");
          if (!head || head === "MANUAL_CA_REVIEW") {
            showToast("Type a ledger head first before batch-applying with Ctrl+Shift+A.", "amber");
            return;
          }
          state.triage.batchEdits[pattern] = {
            action: "approve_batch",
            head,
            counter_account: triageCounterAccount(item.source),
            head_side: triageHeadSide(item.amount_diff),
            purpose: `Batch approval · ${item.narration}`,
          };
          let count = 0;
          for (const candidate of allTriageItems()) {
            if (candidate.pattern_group_key !== pattern) continue;
            if (state.triage.rowEdits[candidate.id]?.action === "ask_client") continue;
            delete state.triage.rowEdits[candidate.id];
            const el = triageInputs.find(node => node.getAttribute("data-triage-input-id") === candidate.id);
            if (el) el.value = head;
            count += 1;
          }
          refreshTriageLiveChrome();
          showToast(`Applied "${head}" across ${count} matching rows.`, "emerald");
          return;
        }

        if (e.altKey && e.key.toLowerCase() === "q") {
          e.preventDefault();
          state.triage.rowEdits[rowId] = {
            action: "ask_client",
            client_query_text: item.client_query_text || "Please clarify this entry and share supporting documents.",
          };
          inp.value = "";
          refreshTriageLiveChrome();
          if (triageInputs[idx + 1]) triageInputs[idx + 1].focus();
          return;
        }

        if (e.key === "ArrowDown") {
          e.preventDefault();
          if (triageInputs[idx + 1]) triageInputs[idx + 1].focus();
          return;
        }

        if (e.key === "ArrowUp") {
          e.preventDefault();
          if (triageInputs[idx - 1]) triageInputs[idx - 1].focus();
          return;
        }

        if (e.key === "Enter") {
          e.preventDefault();
          let trimmed = inp.value.trim();
          if (!trimmed) {
            if (item.suggested_head && item.suggested_head !== "MANUAL_CA_REVIEW") {
              trimmed = item.suggested_head;
              inp.value = trimmed;
            } else {
              showToast("Enter a ledger head or press Alt+Q to park for client query.", "amber");
              return;
            }
          }
          if (trimmed === "MANUAL_CA_REVIEW") {
            showToast("Enter a valid ledger head or press Alt+Q to park.", "amber");
            return;
          }
          state.triage.rowEdits[rowId] = {
            action: "approve",
            head: trimmed,
            draftHead: inp.value,
            counter_account: triageCounterAccount(item.source),
            head_side: triageHeadSide(item.amount_diff),
            purpose: `CA approval · ${item.narration}`,
          };
          refreshTriageLiveChrome();
          if (triageInputs[idx + 1]) triageInputs[idx + 1].focus();
          else if (state.triage.books) {
            const next = allTriageItems().find(row => effectiveTriageDecision(row).status === "pending");
            if (next) {
              state.triage.activeTab = Object.keys(state.triage.draft.tabs).find(key =>
                state.triage.draft.tabs[key].items.includes(next));
              render();
              document.querySelector(`[data-triage-input-id="${next.id}"]`)?.focus();
            }
          }
        }
      };
    });

    // Global navigation & modal listeners
  }

  // Global navigation & modal listeners
  document.getElementById("brandHomeBtn").onclick = () => { state.view = "dashboard"; render(); };
  document.getElementById("navDashboardBtn").onclick = () => { state.view = "dashboard"; render(); };
  document.getElementById("navWorkspaceBtn").onclick = () => { state.view = "workspace"; render(); };
  const navTriageGlobal = document.getElementById("navTriageBtn");
  if (navTriageGlobal) navTriageGlobal.onclick = () => {
    state.view = getJob()?.status === "ca_review" ? "workspace" : "triage";
    render();
  };
  if (typeof window !== "undefined") window.munshiLoadBooksTriage = loadBooksTriage;
  document.getElementById("modalCloseBtn").onclick = closeModal;
  document.getElementById("modalCancelBtn").onclick = closeModal;
  document.getElementById("fileUploadInput").onchange = e => {
    if (e.target.files?.length) {
      handleBoxUpload(state.activeUploadBoxId || state.uploadBoxes[0].id, e.target.files);
      e.target.value = "";
    }
  };
  render();
})();

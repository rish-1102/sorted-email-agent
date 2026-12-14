// Sorted — frontend for the email triage agent. Plain JS, no build step.
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const STAGE_LABELS = {
    fetch: "Fetch email", attachments: "Read attachments", index: "Index for search",
    analyze: "Decide priority", draft: "Draft replies", save: "Save drafts", report: "Write digest",
  };
  const CATEGORIES = [
    { id: "priority", name: "Priority", hint: "Needs you soon" },
    { id: "important", name: "Important", hint: "Worth reading" },
    { id: "fyi", name: "For your information", hint: "Read when free" },
    { id: "discard", name: "Safe to ignore", hint: "Promotions and noise" },
  ];
  const JOB_KEY = "sorted.lastJob";

  const state = { mode: "demo", config: null, jobId: null, result: null, filter: null, pollTimer: null };

  // Browser storage can be unavailable (private mode, sandboxed frames).
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* ignore */ } },
    del(k) { try { localStorage.removeItem(k); } catch { /* ignore */ } },
  };

  const escapeHTML = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  async function api(path, options = {}) {
    const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
    let data = null;
    try { data = await res.json(); } catch { /* non-JSON */ }
    if (!res.ok) throw new Error((data && data.detail) || `The server answered ${res.status}.`);
    return data;
  }

  // ---------------- setup ----------------
  async function loadConfig() {
    try {
      state.config = await api("/api/config");
      $("#model-name").textContent = state.config.model;
      $("#max-emails").textContent = state.config.max_emails;
      if (state.config.github_url) {
        const link = $("#github-link");
        link.href = state.config.github_url;
        link.hidden = false;
      }
    } catch {
      state.config = { server_key_modes: [], max_emails: 50 };
    }
    updateKeyHint();
  }

  function updateKeyHint() {
    const optional = (state.config?.server_key_modes || []).includes(state.mode);
    $("#key-optional").hidden = !optional;
    $("#key-optional").textContent = state.mode === "demo" ? "optional for the sample inbox" : "optional on this server";
  }

  function setMode(mode) {
    state.mode = mode;
    document.querySelectorAll(".tabs button").forEach((b) => {
      const on = b.dataset.mode === mode;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
    });
    $("#panel-demo").hidden = mode !== "demo";
    $("#panel-gmail").hidden = mode !== "gmail";
    $("#run-btn").textContent = mode === "demo" ? "Sort the sample inbox" : "Sort my Gmail";
    hideFormError();
    updateKeyHint();
  }

  function showFormError(msg) { const el = $("#form-error"); el.textContent = msg; el.hidden = false; }
  function hideFormError() { $("#form-error").hidden = true; }

  async function startRun(event) {
    event.preventDefault();
    hideFormError();
    const f = new FormData($("#setup"));
    const body = {
      mode: state.mode,
      llm_api_key: (f.get("llm_api_key") || "").trim(),
      imap_user: (f.get("imap_user") || "").trim(),
      imap_password: (f.get("imap_password") || "").replace(/\s+/g, " ").trim(),
      days: Number(f.get("days") || 7),
      unread_only: f.get("unread_only") === "on",
      save_to_gmail: f.get("save_to_gmail") === "on",
      owner_name: (f.get("owner_name") || "").trim(),
      owner_role: (f.get("owner_role") || "").trim(),
    };
    if (state.mode === "gmail" && (!body.imap_user || !body.imap_password)) {
      showFormError("Enter your Gmail address and an App Password.");
      return;
    }
    const btn = $("#run-btn");
    btn.disabled = true;
    btn.textContent = "Starting…";
    try {
      const { job_id } = await api("/api/jobs", { method: "POST", body: JSON.stringify(body) });
      $("#setup").querySelector('[name="imap_password"]').value = "";
      store.set(JOB_KEY, job_id);
      watchJob(job_id);
    } catch (err) {
      showFormError(err.message);
    } finally {
      btn.disabled = false;
      setMode(state.mode);
    }
  }

  // ---------------- progress ----------------
  function renderPipeline(job) {
    const ol = $("#pipeline");
    if (!ol.children.length) {
      job.stages.forEach((s) => { const li = document.createElement("li"); li.dataset.stage = s; li.textContent = STAGE_LABELS[s] || s; ol.appendChild(li); });
    }
    const idx = job.stages.indexOf(job.stage);
    [...ol.children].forEach((li, i) => {
      li.classList.toggle("done", job.status === "done" || i < idx);
      li.classList.toggle("active", job.status === "running" && i === idx);
      li.removeAttribute("aria-current");
      if (job.status === "running" && i === idx) li.setAttribute("aria-current", "step");
    });
    const inner = job.total ? (job.done || 0) / job.total : 0;
    const pct = job.status === "done" ? 100 : Math.max(2, ((Math.max(idx, 0) + inner) / job.stages.length) * 100);
    $("#meter-fill").style.width = `${pct}%`;

    let note;
    if (job.status === "queued") note = job.queue_position > 1 ? `Waiting for ${job.queue_position - 1} other run to finish.` : "Starting in a moment.";
    else if (job.note) note = job.note + ".";
    else if (job.total) note = `${STAGE_LABELS[job.stage]}: ${job.done || 0} of ${job.total}.`;
    else note = `${STAGE_LABELS[job.stage] || "Working"}.`;
    $("#progress-note").textContent = note;
  }

  function show(section) {
    $("#start").hidden = section !== "start";
    $("#progress").hidden = section !== "progress";
    $("#results").hidden = section !== "results";
  }

  function watchJob(jobId, { silent = false } = {}) {
    state.jobId = jobId;
    $("#pipeline").innerHTML = "";
    show("progress");
    $("#progress").scrollIntoView({ behavior: "smooth", block: "start" });
    clearTimeout(state.pollTimer);
    const poll = async () => {
      let job;
      try { job = await api(`/api/jobs/${jobId}`); }
      catch (err) {
        store.del(JOB_KEY);
        show("start");
        if (!silent) showFormError(err.message);
        return;
      }
      renderPipeline(job);
      if (job.status === "done") { renderResults(job.result); return; }
      if (job.status === "error") {
        store.del(JOB_KEY);
        show("start");
        showFormError(job.error);
        return;
      }
      state.pollTimer = setTimeout(poll, 1500);
    };
    poll();
  }

  // ---------------- results ----------------
  function inlineMarkdown(text) {
    // escape first, then allow **bold** and [#n] links to letters
    return escapeHTML(text)
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/\[#(\d+)\]/g, '<a href="#letter-$1" data-rank="$1">#$1</a>');
  }

  function renderOverview(text) {
    const box = $("#overview-box");
    if (!text) { box.hidden = true; return; }
    const lines = text.split("\n").map((l) => l.trim()).filter(Boolean);
    const items = lines.map((l) => l.replace(/^[-*•]\s*/, ""));
    $("#overview").innerHTML = `<ul>${items.map((i) => `<li>${inlineMarkdown(i)}</li>`).join("")}</ul>`;
    box.hidden = false;
  }

  function renderTrays(result) {
    const wrap = $("#trays");
    wrap.innerHTML = "";
    CATEGORIES.forEach((c) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "tray";
      b.dataset.cat = c.id;
      b.setAttribute("aria-pressed", String(state.filter === c.id));
      b.innerHTML = `<span class="tray-count">${result.counts[c.id] || 0}</span><span class="tray-name">${c.name}</span><span class="tray-hint">${c.hint}</span>`;
      b.addEventListener("click", () => { state.filter = state.filter === c.id ? null : c.id; renderTrays(result); renderLetters(result); });
      wrap.appendChild(b);
    });
  }

  function tag(text, cls = "") { const s = document.createElement("span"); s.className = `tag ${cls}`; s.textContent = text; return s; }

  function renderLetters(result) {
    const ol = $("#letters");
    ol.innerHTML = "";
    const emails = result.emails.filter((e) => !state.filter || e.category === state.filter);
    if (!emails.length) {
      const li = document.createElement("li");
      li.className = "empty-tray";
      li.textContent = "Nothing in this tray.";
      ol.appendChild(li);
      return;
    }
    const tpl = $("#letter-template");
    emails.forEach((e) => {
      const li = tpl.content.firstElementChild.cloneNode(true);
      li.dataset.cat = e.category;
      li.id = `letter-${e.rank}`;
      $(".score", li).textContent = e.priority_score;
      $(".score", li).title = `Priority ${e.priority_score} of 5`;
      $(".letter-subject", li).textContent = e.subject || "(no subject)";
      $(".letter-from", li).textContent = `${e.from_name ? e.from_name + ", " : ""}${e.from}`;
      $(".letter-summary", li).textContent = e.summary;
      const tags = $(".letter-tags", li);
      if (e.deadline) tags.appendChild(tag(`Due: ${e.deadline}`, "deadline"));
      if (e.draft) tags.appendChild(tag("Reply drafted", "reply"));
      if (!e.grounded) tags.appendChild(tag("Check yourself", "check"));
      if (e.attachments.length) tags.appendChild(tag(`${e.attachments.length} attachment${e.attachments.length > 1 ? "s" : ""}`));
      const head = $(".letter-head", li);
      const body = $(".letter-body", li);
      body.id = `letter-body-${e.rank}`;
      head.setAttribute("aria-controls", body.id);
      head.addEventListener("click", () => {
        const open = head.getAttribute("aria-expanded") === "true";
        if (!open && !body.dataset.built) { buildDetails(body, e); body.dataset.built = "1"; }
        head.setAttribute("aria-expanded", String(!open));
        body.hidden = open;
      });
      ol.appendChild(li);
    });
  }

  function section(title, html) { return `<div class="detail"><h4>${title}</h4>${html}</div>`; }

  function buildDetails(body, e) {
    const parts = [];
    parts.push(section("Why it is here", `<p>${escapeHTML(e.reason)}</p>`));
    if (e.evidence.length) {
      parts.push(section("Quoted from the email", `<p class="evidence">${e.evidence.map((q) => `<q>${escapeHTML(q)}</q>`).join(" ")}</p>`));
    }
    if (!e.grounded) {
      parts.push(`<p class="warning">The agent could not match all of its reasoning to the email's text, so read this one yourself.${e.unverified_evidence.length ? " Not found in the email: " + escapeHTML(e.unverified_evidence.join("; ")) : ""}</p>`);
    }
    if (e.action_items.length) {
      parts.push(section("What you need to do", `<ul>${e.action_items.map((a) => `<li>${escapeHTML(a)}</li>`).join("")}</ul>`));
    }
    if (e.attachments.length) {
      parts.push(section("Attachments", e.attachments.map((a) =>
        `<div class="attachment"><strong>${escapeHTML(a.filename)}</strong><span>${escapeHTML(a.summary || a.error || "No readable text.")}</span></div>`).join("")));
    }
    if (e.draft) parts.push(section("Reply draft", envelope(e)));
    body.innerHTML = parts.join("");

    const copy = body.querySelector("[data-copy]");
    if (copy) {
      copy.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(`Subject: ${e.draft.subject}\n\n${e.draft.body}`);
          copy.textContent = "Copied";
        } catch { copy.textContent = "Copy failed. Select the text instead."; }
        setTimeout(() => { copy.textContent = "Copy reply"; }, 2000);
      });
    }
  }

  function envelope(e) {
    const d = e.draft;
    const to = d.to.length ? escapeHTML(d.to.join(", ")) : "Empty. You choose who gets this.";
    const bodyHTML = escapeHTML(d.body).replace(/\[(CONFIRM[^\]]*|Your name)\]/g, "<mark>[$1]</mark>");
    const mailto = `mailto:${encodeURIComponent(d.to.join(","))}?subject=${encodeURIComponent(d.subject)}&body=${encodeURIComponent(d.body)}`;
    const savedNote = state.result?.saved_to_gmail ? "Saved in Gmail Drafts" : "Not sent";
    return `
      <div class="envelope">
        <div class="envelope-inner">
          <span class="stamp">${savedNote}</span>
          <dl class="envelope-meta">
            <dt>To</dt><dd class="${d.to.length ? "" : "empty"}">${to}</dd>
            <dt>Subject</dt><dd>${escapeHTML(d.subject)}</dd>
            ${d.recipient_note ? `<dt>Note</dt><dd style="font-weight:400">${escapeHTML(d.recipient_note)}</dd>` : ""}
          </dl>
          <pre>${bodyHTML}</pre>
          ${d.missing_info.length ? `<p class="warning" style="margin-top:12px">Fill in before sending: ${escapeHTML(d.missing_info.join("; "))}</p>` : ""}
          <div class="envelope-actions">
            <button class="ghost" type="button" data-copy>Copy reply</button>
            <a class="ghost" href="/api/jobs/${state.jobId}/drafts/${e.rank}.eml" download>Download .eml</a>
            <a class="ghost" href="${mailto}">Open in mail app</a>
          </div>
        </div>
      </div>`;
  }

  function renderResults(result) {
    state.result = result;
    state.filter = null;
    const drafts = result.emails.filter((e) => e.draft).length;
    $("#results-title").textContent = `${result.emails.length} emails, sorted`;
    $("#results-sub").textContent =
      `${result.counts.priority} need you soon. ${drafts} reply draft${drafts === 1 ? "" : "s"} written` +
      (result.saved_to_gmail ? " and saved to your Gmail Drafts folder." : ", ready to copy or download.");
    $("#download-md").href = `/api/jobs/${state.jobId}/digest.md`;
    renderOverview(result.overview);
    const problems = $("#problems");
    problems.hidden = !result.errors?.length;
    problems.textContent = result.errors?.length ? `Some steps had problems: ${result.errors.join(" ")}` : "";
    renderTrays(result);
    renderLetters(result);
    $("#ask-answer").hidden = true;
    show("results");
    $("#results").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // ---------------- ask ----------------
  async function ask(event) {
    event.preventDefault();
    const input = event.target.question;
    const q = input.value.trim();
    if (!q) return;
    const out = $("#ask-answer");
    const btn = event.target.querySelector("button");
    btn.disabled = true;
    out.hidden = false;
    out.innerHTML = "<p>Searching your emails…</p>";
    try {
      const res = await api(`/api/jobs/${state.jobId}/ask`, { method: "POST", body: JSON.stringify({ question: q }) });
      const sources = res.sources.length
        ? `<ul class="ask-sources">${res.sources.map((s) => `<li>[${s.ref}] ${escapeHTML(s.subject)} (${escapeHTML(s.source)}, from ${escapeHTML(s.from)})</li>`).join("")}</ul>`
        : "";
      out.innerHTML = `<p>${escapeHTML(res.answer)}</p>${sources}`;
    } catch (err) {
      out.innerHTML = `<p class="form-error">${escapeHTML(err.message)}</p>`;
    } finally {
      btn.disabled = false;
    }
  }

  // ---------------- wiring ----------------
  document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
  $(".tabs").addEventListener("keydown", (ev) => {
    if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
    const next = state.mode === "demo" ? "gmail" : "demo";
    setMode(next);
    $(`.tabs [data-mode="${next}"]`).focus();
  });
  $("#setup").addEventListener("submit", startRun);
  $("#ask-form").addEventListener("submit", ask);
  $("#new-run").addEventListener("click", () => {
    store.del(JOB_KEY);
    show("start");
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  $("#overview").addEventListener("click", (ev) => {
    const a = ev.target.closest("a[data-rank]");
    if (!a) return;
    ev.preventDefault();
    state.filter = null;
    renderTrays(state.result);
    renderLetters(state.result);
    const li = document.getElementById(`letter-${a.dataset.rank}`);
    if (li) {
      li.scrollIntoView({ behavior: "smooth", block: "center" });
      const head = $(".letter-head", li);
      if (head.getAttribute("aria-expanded") !== "true") head.click();
    }
  });

  setMode("demo");
  loadConfig();
  const last = store.get(JOB_KEY);
  if (last) watchJob(last, { silent: true });   // resume after a page reload
})();

"use strict";
const $ = (id) => document.getElementById(id);
let token = "",
  docs = [],
  citations = [],
  latestTrace = null,
  currentCorpus = "sample",
  adminRequired = false,
  queryBusy = false;
const el = (tag, text, cls) => {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
};
async function api(path, options = {}) {
  if (window.folioSample) return window.folioSample(path, options.body);
  const headers = { ...options.headers };
  if (token) headers.Authorization = `Bearer ${token}`;
  if (options.body && !(options.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.body);
  }
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 120000);
  try {
    const response = await fetch(`/api/v1${path}`, {
      ...options,
      headers,
      signal: controller.signal,
    });
    if (response.status === 204) return null;
    if (response.status === 429 && path === "/answers") {
      // An upstream proxy can throttle the URL before the app sees a request.
      const search = await api("/search", {
        method: "POST",
        body: JSON.parse(options.body),
      });
      return {
        ...search,
        status: "sources_only",
        answer: "AI is busy. Here are the closest passages.",
        citations: [],
        passages: search.results.map((hit) => hit.evidence),
      };
    }
    const result = await response.json();
    if (!response.ok) {
      const error = new Error(
        result.error?.message ||
          (Array.isArray(result.detail)
            ? result.detail.map((d) => d.msg).join("; ")
            : `Request failed (${response.status})`),
      );
      error.retryAfter = Number(response.headers.get("Retry-After") || 0);
      throw error;
    }
    return result;
  } catch (error) {
    if (error.name === "AbortError")
      throw new Error(
        "The request took too long. The server may be waking up. Please try again.",
      );
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}
function toast(message) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  setTimeout(() => ($("toast").hidden = true), 5000);
}
function showView(view) {
  document
    .querySelectorAll(".view")
    .forEach((e) => (e.hidden = e.id !== `view-${view}`));

  document.querySelectorAll(".nav").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
    if (b.dataset.view === view) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  if (view === "benchmarks") showStudy("sample");
  window.scrollTo(0, 0);
  if (view === "documents") loadDocuments();
  if (view === "sources") renderSources();
  if (view === "developer" && token) loadDeveloper();
}
document
  .querySelectorAll("[data-view]")
  .forEach((b) => b.addEventListener("click", () => showView(b.dataset.view)));
document
  .querySelectorAll("[data-close]")
  .forEach((b) =>
    b.addEventListener("click", () => $(b.dataset.close).close()),
  );
$("admin-open").onclick = () => $("admin-dialog").showModal();
$("admin-form").onsubmit = async (event) => {
  event.preventDefault();
  const candidate = $("admin-token").value;
  const previous = token;
  token = candidate;
  try {
    await api("/developer/metrics");
    $("admin-dialog").close();
    $("admin-token").value = "";
    $("admin-open").classList.add("connected");
    if (adminRequired) $("mode-pill").textContent = "Live AI configured";
    $("admin-open").title = "Administrator connected";
    $("admin-open").setAttribute("aria-label", "Administrator connected");
    if (adminRequired) $("ask-button").hidden = false;
    $("access-label").textContent = "Administrator access";
    $("upload-open").hidden = false;
    $("developer-lock").hidden = true;
    $("developer-content").hidden = false;
    if (!$("corpus").querySelector('[value="private"]')) {
      const o = el("option", "Private library");
      o.value = "private";
      $("corpus").append(o);
    }
    await loadDocuments();
    toast("Administrator access connected.");
  } catch (error) {
    token = previous;
    $("admin-error").textContent = error.message;
  }
};
$("corpus").onchange = async () => {
  stopReading();
  currentCorpus = $("corpus").value;
  $("filter").value = "";
  $("question").value = "";
  $("fixture-notice").hidden =
    $("mode-pill").textContent !== "Fixture demonstration" ||
    currentCorpus !== "sample";
  $("compare-question").value = "";
  $("compare-results").replaceChildren();
  $("trace-content").textContent = "Run a query to inspect its trace.";
  $("examples").hidden = currentCorpus !== "sample";
  $("documents-list").replaceChildren();
  $("library-list").replaceChildren();
  $("scope-list").replaceChildren();
  $("doc-count").textContent = "";
  updateScope();
  citations = [];
  latestTrace = null;
  $("answer-region").replaceChildren();
  renderSources();
  await loadDocuments();
};
function body(question) {
  return {
    question,
    corpus: currentCorpus,
    document_ids: Array.from(
      $("scope-list").querySelectorAll("input:checked"),
    ).map((e) => e.value),
    method: $("method").value,
    top_k: 5,
  };
}
function updateScope() {
  const count = $("scope-list").querySelectorAll("input:checked").length;
  $("scope-caption").textContent = count
    ? count + " selected"
    : "All documents";
}
$("scope-list").onchange = (event) => {
  if ($("scope-list").querySelectorAll("input:checked").length > 50) {
    event.target.checked = false;
    toast("Select up to 50 documents, or clear the selection to search all.");
  }
  updateScope();
};
$("scope-open").onclick = () => {
  $("scope-list").hidden = !$("scope-list").hidden;
  $("scope-open").setAttribute(
    "aria-expanded",
    String(!$("scope-list").hidden),
  );
};
function filterDocs() {
  const term = $("filter").value.trim().toLowerCase();
  const cards = [...document.querySelectorAll(".document-card")];
  cards.forEach(
    (card) =>
      (card.hidden = !card
        .querySelector("h3")
        .textContent.toLowerCase()
        .includes(term)),
  );
  $("documents-status").textContent =
    cards.length && cards.every((c) => c.hidden) ? "No matching titles." : "";
}
$("filter").oninput = filterDocs;
let loadVersion = 0;
async function loadDocuments() {
  const version = ++loadVersion;
  try {
    const loaded = [];
    while (true) {
      const data = await api(
        `/documents?corpus=${currentCorpus}&limit=100&offset=${loaded.length}`,
      );
      if (version !== loadVersion) return;
      loaded.push(...data.documents);
      if (data.documents.length < 100) break;
    }
    docs = loaded;
    const active = docs.filter((d) => d.active);
    $("doc-count").textContent =
      active.length + (active.length === 1 ? " document" : " documents");
    $("library-list").replaceChildren();
    $("scope-open").disabled = !active.length;
    if (!active.length)
      $("library-list").append(
        el("p", "No searchable documents yet.", "subtle"),
      );
    active.slice(0, 3).forEach((doc) => {
      const item = el("button", doc.title);
      item.title = "Search only this document";
      item.append(el("small", doc.active.label));
      item.onclick = () => {
        $("scope-list")
          .querySelectorAll("input")
          .forEach((input) => (input.checked = input.value === doc.id));
        updateScope();
        if ($("scope-list").hidden) $("scope-open").click();
        $("question").focus();
      };
      $("library-list").append(item);
    });
    $("documents-status").textContent = "";
    const oldSelection = new Set(
      Array.from($("scope-list").querySelectorAll("input:checked")).map(
        (e) => e.value,
      ),
    );
    $("scope-list").replaceChildren();
    docs
      .filter((d) => d.active)
      .forEach((d) => {
        const label = el("label");
        const input = el("input");
        input.type = "checkbox";
        input.value = d.id;
        input.checked = oldSelection.has(d.id);
        label.append(input, document.createTextNode(d.title));
        $("scope-list").append(label);
      });
    updateScope();
    const list = $("documents-list");
    list.replaceChildren();
    if (!docs.length)
      list.append(
        el(
          "div",
          "No documents yet. Connect as an administrator to upload a source.",
          "empty",
        ),
      );
    docs.forEach((doc) => {
      const card = el("article", undefined, "document-card");
      card.append(el("h3", doc.title));
      const v = doc.active,
        latest = doc.latest;
      card.append(
        el(
          "span",
          v
            ? `Active · ${v.label}`
            : `Ingestion · ${latest?.state || "pending"}`,
          "pill",
        ),
      );
      card.append(
        el(
          "div",
          v
            ? `${v.source_kind} · ${v.chunk_count} chunks · ${v.effective_date ? `Effective ${v.effective_date}` : "No effective date supplied"}`
            : "This document is not searchable yet.",
          "document-meta",
        ),
      );
      card.append(
        el(
          "div",
          window.folioSample
            ? "Public sample snapshot"
            : `Uploaded ${new Date((latest?.uploaded_at || doc.created_at) * 1000).toLocaleString()}`,
          "document-meta",
        ),
      );
      if (latest && latest.id !== v?.id)
        card.append(
          el(
            "p",
            `Latest replacement: ${latest.label} · ${latest.state}${latest.error_code ? ` · ${latest.error_code}` : ""}`,
            "subtle",
          ),
        );
      for (const warning of v?.warnings || latest?.warnings || [])
        card.append(el("p", warning, "error"));
      const actions = el("div", undefined, "document-actions");
      const history = el("button", "Version history");
      history.onclick = () => versionHistory(doc, card);
      actions.append(history);
      if (token) {
        const replace = el("button", "Replace version");
        replace.onclick = () => uploadDialog(doc);
        const remove = el("button", "Remove", "danger");
        remove.onclick = async () => {
          if (!confirm(`Remove ${doc.title} and all its source content?`))
            return;
          try {
            await api(`/documents/${doc.id}?corpus=${currentCorpus}`, {
              method: "DELETE",
            });
            citations = [];
            latestTrace = null;
            $("answer-region").replaceChildren();
            renderSources();
            await loadDocuments();
            toast("Document removed from search and evidence access.");
          } catch (e) {
            toast(e.message);
          }
        };
        actions.append(replace, remove);
      }
      card.append(actions);
      list.append(card);
    });
    filterDocs();
  } catch (e) {
    if (version !== loadVersion) return;
    $("documents-status").textContent = e.message;
    toast(e.message);
  }
}
async function versionHistory(doc, card) {
  try {
    const data = await api(
      `/documents/${doc.id}/versions?corpus=${currentCorpus}`,
    );
    card.querySelector(".version-history")?.remove();
    const history = el(
      "pre",
      data.versions
        .map(
          (v) =>
            `${v.label} · ${v.state} · ${v.chunk_count} chunks\nRaw SHA-256: ${v.raw_sha256}\nPipeline: ${v.pipeline_fingerprint}\n${v.error_code || ""}`,
        )
        .join("\n\n"),
      "version-history",
    );
    card.append(history);
  } catch (e) {
    toast(e.message);
  }
}
function uploadDialog(doc) {
  $("upload-form").reset();
  $("replace-id").value = doc?.id || "";
  $("upload-title").value = doc?.title || "";
  $("upload-title").readOnly = Boolean(doc);
  $("upload-date").value = doc?.active?.effective_date || "";
  $("upload-label").value = doc ? `v${(doc.latest?.sequence || 1) + 1}` : "v1";
  $("upload-heading").textContent = doc
    ? "Upload a replacement"
    : "Upload document";
  $("upload-error").textContent = "";
  $("upload-dialog").showModal();
}
$("upload-open").onclick = () => uploadDialog(null);
$("upload-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = new FormData();
  form.append("file", $("upload-file").files[0]);
  form.append("title", $("upload-title").value);
  form.append("label", $("upload-label").value);
  form.append("corpus", currentCorpus);
  if ($("replace-id").value) form.append("document_id", $("replace-id").value);
  if ($("upload-date").value)
    form.append("effective_date", $("upload-date").value);
  const submit =
    event.target.querySelector('[type="submit"]') ||
    event.target.querySelector(".primary");
  submit.disabled = true;
  try {
    const data = await api("/documents", { method: "POST", body: form });
    $("upload-dialog").close();
    toast(
      data.duplicate
        ? "Identical content is already indexed or queued."
        : "Ingestion queued.",
    );
    await loadDocuments();
    pollJob(data.job_id, currentCorpus);
  } catch (e) {
    $("upload-error").textContent = e.message;
  } finally {
    submit.disabled = false;
  }
};
async function pollJob(id, scope) {
  for (let i = 0; i < 150; i++) {
    await new Promise((r) => setTimeout(r, 2000));
    try {
      const job = await api(`/jobs/${id}?corpus=${scope}`);
      if (currentCorpus === scope)
        $("documents-status").textContent =
          `Ingestion: ${job.stage}${job.total ? ` · ${job.done}/${job.total} chunks` : ""}`;
      if (job.state === "completed" || job.state === "failed") {
        if (currentCorpus === scope) await loadDocuments();
        toast(
          job.state === "completed"
            ? "Document is ready to search."
            : `${job.error_code}: ${job.error_message}`,
        );
        if (job.state === "failed") {
          const retry = el("button", "Retry failed ingestion", "primary");
          retry.onclick = async () => {
            try {
              await api(`/jobs/${id}/retry?corpus=${scope}`, {
                method: "POST",
              });
              retry.remove();
              pollJob(id, scope);
            } catch (e) {
              toast(e.message);
            }
          };
          $("documents-status").append(retry);
        }
        return;
      }
    } catch (e) {
      toast(e.message);
      return;
    }
  }
  toast(
    "Ingestion is still running. Check the job endpoint for its current status.",
  );
}
// In source previews, show substantive text before standalone Markdown
// headings. Preserve retrieval ranks in the API and benchmark data.
function previewPassages(passages) {
  const heading = (p) => /^#{1,6} [^\n]+$/.test(p.text.trim());
  return [...passages].sort((a, b) => Number(heading(a)) - Number(heading(b)));
}
function setBusy(busy) {
  queryBusy = busy;
  for (const id of ["search-button", "ask-button", "corpus", "method"])
    $(id).disabled = busy;
  $("question").readOnly = busy;
  $("answer-region").setAttribute("aria-busy", String(busy));
  if (busy) {
    citations = [];
    latestTrace = null;
    renderSources();
    stopReading();
  }
}
$("ask-form").onsubmit = async (event) => {
  event.preventDefault();
  if ($("ask-button").hidden) return $("search-button").click();
  if (queryBusy) return;
  setBusy(true);
  const scope = currentCorpus;

  const region = $("answer-region");
  const loading = el("div", undefined, "loading");
  loading.append(
    el("span", undefined, "spinner"),
    document.createTextNode("Retrieving evidence and validating the answer…"),
  );
  region.replaceChildren(loading);
  try {
    const result = await api("/answers", {
      method: "POST",
      body: body($("question").value),
    });
    if (scope !== currentCorpus) return;
    latestTrace = result.request_id;
    citations =
      result.status === "sources_only"
        ? previewPassages(result.passages)
        : result.citations;
    renderAnswer(result);
    renderSources();
    $("compare-question").value = $("question").value;
  } catch (e) {
    if (scope !== currentCorpus) return;
    const msg = el("div", e.message, "answer-card error");
    const retry = el("button", "Search passages instead", "citation-button");
    retry.onclick = () => $("search-button").click();
    msg.append(el("br"), retry);
    region.replaceChildren(msg);
  } finally {
    setBusy(false);
  }
};
$("search-button").onclick = async () => {
  if (queryBusy) return;
  const scope = currentCorpus;
  const question = $("question").value;
  if (question.trim().length < 3) {
    toast("Enter at least three characters to search the sources.");
    return;
  }
  setBusy(true);
  $("answer-region").replaceChildren(
    el("div", "Searching the source passages…", "loading"),
  );
  try {
    const result = await api("/search", {
      method: "POST",
      body: body(question),
    });
    if (scope !== currentCorpus) return;
    latestTrace = result.request_id;
    citations = previewPassages(result.results.map((hit) => hit.evidence));
    const card = el("article", undefined, "answer-card");
    card.append(el("h3", "Source search"));
    if (!result.results.length)
      card.append(el("p", "No eligible source passages were found."));
    citations.forEach((source) => {
      const passage = el("section", undefined, "passage");
      passage.append(citationButton(source), el("p", source.text));
      card.append(passage);
    });
    card.append(
      el(
        "div",
        `${result.results.length} passages · ${routeLabel(result)} · ${result.timings.retrieval_total_ms.toFixed(1)} ms`,
        "answer-details",
      ),
    );
    $("answer-region").replaceChildren(card);
    renderSources();
  } catch (error) {
    if (scope !== currentCorpus) return;
    $("answer-region").replaceChildren(
      el("div", error.message, "answer-card error"),
    );
  } finally {
    setBusy(false);
  }
};
document.querySelectorAll("[data-question]").forEach(
  (b) =>
    (b.onclick = () => {
      if (queryBusy) return;
      $("question").value = b.dataset.question;
      $("answer-region").replaceChildren();
      $("question").focus();
    }),
);
function routeLabel(result) {
  const d = result.decision;
  if (!d) return result.method;
  const reason = {
    top_match_agreement: "keyword and semantic results agree",
    clear_lead: "clear lead",
    no_competition: "single candidate or empty library",
    uncertain: "uncertain match",
    similar_question: "cached ranking",
  }[d.reason];
  return `Adaptive · ${d.route} (${reason})`;
}
function renderAnswer(result) {
  if (result.status === "sources_only") {
    const card = el("article", undefined, "answer-card");
    card.append(el("h3", "Source passages"), el("p", result.answer, "subtle"));
    if (!result.passages.length)
      card.append(el("p", "No eligible source passages were found."));
    citations.forEach((source) => {
      const passage = el("section", undefined, "passage");
      passage.append(citationButton(source), el("p", source.text));
      card.append(passage);
    });
    card.append(el("div", routeLabel(result), "answer-details"));
    $("answer-region").replaceChildren(card);
    return;
  }
  const card = el("article", undefined, "answer-card");
  const label = el("div", undefined, "answer-label");
  label.append(
    el("span", result.status.replaceAll("_", " ").toUpperCase()),
    el(
      "span",
      result.generation_mode === "fixture"
        ? "SCRIPTED FIXTURE"
        : result.saved_example
          ? "SAVED GEMINI ANSWER"
          : result.answer_cached
            ? "CACHED ANSWER"
            : "FOLIOLENS",
    ),
  );
  card.append(label);
  const answerText = result.claims.length
    ? result.claims.map((c) => c.text).join(" ")
    : result.answer;
  const controls = el("div", undefined, "answer-controls");
  if (
    answerText &&
    !["provider_unavailable", "invalid_generated_output"].includes(
      result.status,
    )
  ) {
    const copy = el("button", "Copy with sources");
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(
          [
            answerText,
            ...result.citations.map(
              (c) =>
                c.title +
                " · " +
                c.version +
                (c.page_start ? " · p. " + c.page_start : ""),
            ),
          ].join("\n"),
        );
        toast("Answer and references copied.");
      } catch {
        toast("Select the answer to copy it manually.");
      }
    };
    controls.append(copy);
    if ("speechSynthesis" in window && currentCorpus === "sample") {
      const listen = el("button", "Read aloud");
      listen.onclick = () => {
        if (speechSynthesis.speaking) {
          speechSynthesis.cancel();
          listen.textContent = "Read aloud";
          return;
        }
        const u = new SpeechSynthesisUtterance(answerText);
        u.lang = "en-IN";
        u.onend = () => (listen.textContent = "Read aloud");
        u.onerror = () => {
          listen.textContent = "Read aloud";
          toast("Speech playback stopped or unavailable.");
        };
        listen.textContent = "Stop reading";
        speechSynthesis.speak(u);
      };
      controls.append(listen);
    }
  }
  if (result.claims.length)
    result.claims.forEach((claim, i) => {
      const p = el("p", claim.text);
      card.append(p);
      result.citations
        .filter((c) => c.claim_indices.includes(i))
        .forEach((c) => card.append(citationButton(c)));
    });
  else card.append(el("p", result.answer));
  if (controls.childElementCount) card.append(controls);
  if (
    ["provider_unavailable", "invalid_generated_output"].includes(result.status)
  ) {
    const retry = el("button", "Search sources instead", "citation-button");
    retry.onclick = () => $("search-button").click();
    card.append(retry);
  }
  result.missing_information.forEach((m) => card.append(el("p", m, "subtle")));
  card.append(
    el(
      "div",
      `${routeLabel(result)} · ${result.model || "Generation unavailable"} · Corpus revision ${result.corpus_revision} · ${result.citations.length} source passage${result.citations.length === 1 ? "" : "s"} · ${Math.round(result.timings.total_ms)} ms`,
      "answer-details",
    ),
  );
  $("answer-region").replaceChildren(card);
}
function citationButton(c) {
  const b = el(
    "button",
    `${c.title} · ${c.version}${c.page_start ? ` · p. ${c.page_start}` : ""}`,
    "citation-button",
  );
  b.onclick = () => openSource(c.id);
  return b;
}
async function openSource(id) {
  try {
    const scope = currentCorpus;
    const s = await api(`/evidence/${id}?corpus=${scope}`);
    if (scope !== currentCorpus) return;
    $("source-title").textContent = s.title;
    $("source-meta").textContent =
      `${s.version} · ${s.section || s.source_kind}${s.page_start ? ` · pages ${s.page_start}–${s.page_end}` : ""} · ${s.effective_date ? `Effective ${s.effective_date}` : "No effective date"} · extracted offsets ${s.start}–${s.end}`;
    const passage = $("source-passage");
    passage.replaceChildren();
    const citation = citations.find((c) => c.id === s.id);
    const quotes = [...new Set(citation?.quotes || [])].filter(
      (q) => q.trim() && s.text.includes(q),
    );
    let cursor = 0;
    quotes
      .sort((a, b) => s.text.indexOf(a) - s.text.indexOf(b))
      .forEach((quote) => {
        const index = s.text.indexOf(quote, cursor);
        if (index < 0) return;
        passage.append(
          document.createTextNode(s.text.slice(cursor, index)),
          el("mark", quote),
        );
        cursor = index + quote.length;
      });
    passage.append(document.createTextNode(s.text.slice(cursor)));
    $("source-dialog").querySelector("details").open = false;
    $("source-surrounding").textContent = s.surrounding_context;
    $("source-original").replaceChildren();
    if (s.source_locator) {
      let url;
      try {
        url = new URL(s.source_locator);
      } catch {}
      if (url && ["https:", "http:"].includes(url.protocol)) {
        const a = el("a", "Original source ↗");
        a.href = url.href;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        $("source-original").append(a);
      } else $("source-original").textContent = s.source_locator;
    }
    $("source-dialog").showModal();
  } catch (e) {
    toast(e.message);
  }
}
function renderSources() {
  $("source-count").hidden = !citations.length;
  $("source-count").textContent = citations.length;
  const list = $("sources-list");
  list.replaceChildren();
  if (!citations.length)
    list.append(
      el("div", "No cited sources in the most recent answer.", "empty"),
    );
  citations.forEach((c) => {
    const card = el("article", undefined, "source-card");
    card.append(
      el("h3", c.title),
      el("span", `${c.version} · ${c.section || c.source_kind}`, "subtle"),
      el("p", c.text),
      citationButton(c),
    );
    list.append(card);
  });
}
$("compare-form").onsubmit = async (event) => {
  event.preventDefault();
  const root = $("compare-results");
  root.replaceChildren(
    el(
      "div",
      "Running five retrieval methods on the selected corpus…",
      "loading",
    ),
  );
  const submit = event.target.querySelector("button");
  submit.disabled = true;
  try {
    const scope = currentCorpus;
    const comparison = await api("/developer/compare", {
      method: "POST",
      body: body($("compare-question").value),
    });
    if (scope !== currentCorpus) return;
    const results = comparison.comparisons;
    latestTrace = comparison.request_id;
    const grid = el("div", undefined, "comparison-grid");
    results.forEach((r) => {
      const card = el("article", undefined, "comparison-card");
      card.append(
        el("h3", r.method),
        el(
          "p",
          `Revision ${r.corpus_revision} · ${r.timings.retrieval_total_ms.toFixed(1)} ms`,
          "subtle",
        ),
      );
      r.results.forEach((h) => {
        const row = el(
          "button",
          `${h.rank}. ${h.evidence.title} · ${h.evidence.section || ""}`,
          "rank-row",
        );
        row.append(el("small", `${h.score_type}: ${h.score.toFixed(4)}`));
        row.onclick = () => openSource(h.evidence.id);
        card.append(row);
      });
      grid.append(card);
    });
    root.replaceChildren(grid);
  } catch (e) {
    root.replaceChildren(el("div", e.message, "error"));
  } finally {
    submit.disabled = false;
  }
};
async function loadDeveloper() {
  try {
    const [runs, metrics] = await Promise.all([
      api("/developer/experiments"),
      api("/developer/metrics"),
    ]);
    $("metrics-content").textContent = JSON.stringify(metrics, null, 2);
    $("experiments-list").replaceChildren();
    if (!runs.experiments.length)
      $("experiments-list").append(
        el("div", "No persisted benchmark runs yet.", "empty"),
      );
    runs.experiments.forEach((r) => {
      const card = el("details");
      card.append(
        el(
          "summary",
          `${r.manifest.split} · ${r.manifest.model_backend} · ${new Date(r.created_at * 1000).toLocaleString()}`,
        ),
        el(
          "pre",
          JSON.stringify({ manifest: r.manifest, summary: r.summary }, null, 2),
        ),
      );
      $("experiments-list").append(card);
    });
    if (latestTrace)
      $("trace-content").textContent = JSON.stringify(
        await api(`/developer/traces/${latestTrace}`),
        null,
        2,
      );
  } catch (e) {
    toast(e.message);
  }
}
(async () => {
  try {
    const config = await api("/config");
    $("mode-pill").textContent =
      config.generation_mode === "fixture"
        ? "Fixture demonstration"
        : config.generation_mode === "provider"
          ? "Live AI configured"
          : "Retrieval available";
    $("fixture-notice").hidden = config.generation_mode !== "fixture";
    if (config.public_provider_enabled) {
      $("hosted-notice").hidden = false;
      $("hosted-limit").textContent =
        `Use fictional details. Questions go to an external model. After ${config.public_answers_per_day} shared AI requests per day, you can still read the matching passages.`;
    }
    if (window.folioSample) {
      $("mode-pill").textContent = "Sample library";
      $("hosted-limit").textContent =
        "Use fictional details. Questions may go to an external model. If live AI is unavailable, you’ll see saved examples or matching passages from this library.";
    }
    if (!config.admin_enabled) {
      $("admin-open").hidden = true;
      document.querySelector('[data-view="developer"]').hidden = true;
    }
    adminRequired =
      config.generation_mode === "provider" && !config.public_provider_enabled;
    $("ask-button").hidden =
      config.generation_mode === "disabled" || (adminRequired && !token);
    if (adminRequired && config.admin_enabled)
      $("mode-pill").textContent = "Sign in for answers";
    $("upload-limit").textContent =
      `Maximum upload: ${(config.upload_limit_bytes / 1024 / 1024).toFixed(0)} MB. A separate worker processes ingestion.`;
    await loadDocuments();
  } catch (e) {
    $("mode-pill").classList.add("offline");
    $("mode-pill").textContent = "Connection unavailable";
    toast(e.message);
  }
})();

function explainMethod() {
  const key = $("method").value;
  $("method-info").textContent = {
    adaptive: "Adaptive search reranks uncertain matches.",
    hybrid: "Combines keyword and semantic rankings.",
    bm25: "Best for exact terms",
    dense: "Finds similar meanings",
    reranked: "Rescores the best matches",
  }[key];
  document
    .querySelectorAll("[data-method]")
    .forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.method === key)),
    );
}
$("method").onchange = explainMethod;
let studyRequest = 0;
async function showStudy(name) {
  const version = ++studyRequest;
  document
    .querySelectorAll("[data-study]")
    .forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.study === name)),
    );
  $("methods").replaceChildren();
  $("answer-study").hidden = true;
  $("study-info").textContent = "Loading measurements…";
  $("study-note").textContent = "";
  try {
    const response = await fetch(`./static/${name}.json`);
    if (!response.ok) throw new Error();
    const study = await response.json();
    if (version !== studyRequest) return;
    if (study.answers) {
      const a = study.answers,
        counts = a.citation_counts;
      const multi = a.by_type.multi_document;
      $("answer-results").textContent =
        `${a.correct_with_expected_status} of ${a.questions} answers earned full credit with the expected status. ${a.fully_supported} also passed all citation, condition and abstention checks. ${a.technical_failures} generations failed and ${a.judge_repairs} reviews needed a retry.`;
      $("citation-results").textContent =
        `${counts.matching} of ${counts.cited} citations matched a reference passage. Citations covered ${counts.covered_groups} of ${counts.required_groups} required evidence groups.`;
      $("multi-results").textContent =
        `On questions combining two documents, ${multi.correct_with_expected_status} of ${multi.questions} answers received full credit with the expected status.`;
      const names = {
        multi_document: "Two documents",
        multi_passage: "Multiple passages",
        conditional: "Conditions",
        missing_information: "Missing information",
        public_docs: "Public documentation",
        exact_term: "Exact terms",
        version_sensitive: "Version changes",
        pdf: "PDF",
      };
      const percent = (n) => (n == null ? "—" : (n * 100).toFixed(1) + "%");
      const rows = Object.entries(a.by_type).sort(
        ([, a], [, b]) => b.questions - a.questions,
      );
      $("answer-types").replaceChildren(
        ...rows.map(([key, group]) => {
          const row = el("tr");
          row.append(
            el("td", names[key] || key),
            el(
              "td",
              `${group.correct_with_expected_status}/${group.questions}`,
            ),
            el("td", percent(group.reference_citation_precision)),
            el("td", percent(group.reference_group_recall)),
          );
          return row;
        }),
      );
      $("answer-study").hidden = false;
    }
    const adaptive = study.methods.adaptive;
    $("study-info").textContent =
      name === "sample"
        ? `20 documents · AI-generated labels · ${adaptive.answerable} answerable questions, ${adaptive.questions} timed`
        : `${study.documents.toLocaleString("en-US")} abstracts · Human-annotated evidence · ${study.queries} claims · First ${study.passage_lead_tokens} tokens per document`;
    for (const [key, m] of Object.entries(study.methods)) {
      const tr = el("tr");
      const button = el(
        "button",
        {
          bm25: "BM25",
          dense: "MiniLM",
          hybrid: "Hybrid",
          adaptive: "Adaptive",
          reranked: "Reranked",
        }[key],
      );
      button.dataset.method = key;
      button.onclick = () => {
        $("method").value = key;
        explainMethod();
        showView("ask");
        $("question").focus();
      };
      const td = el("td");
      td.append(button);
      tr.append(
        td,
        el("td", (m.hit * 100).toFixed(1) + "%"),
        el("td", m.mrr.toFixed(3)),
        el("td", m.latency_ms_p50.toFixed(1) + " ms"),
        el("td", m.latency_ms_p95.toFixed(1) + " ms"),
      );
      $("methods").append(tr);
    }
    explainMethod();
    $("study-note").textContent =
      `Adaptive search reranked ${study.adaptive_reranks} of ${study.methods.adaptive.questions} queries. ` +
      (name === "sample"
        ? `It retrieved all required evidence for ${(100 * study.methods.adaptive.full_evidence).toFixed(1)}% of answerable questions, compared with ${(100 * study.methods.reranked.full_evidence).toFixed(1)}% for full reranking.`
        : "The labels cover whole abstracts. Evidence may fall outside the indexed passage. Local generation ran concurrently, so timings reflect a busy machine.");
  } catch {
    if (version === studyRequest)
      $("study-info").textContent = "Measurements unavailable. Try again.";
  }
}
document
  .querySelectorAll("[data-study]")
  .forEach((b) => (b.onclick = () => showStudy(b.dataset.study)));
explainMethod();
$("question").onkeydown = (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    if ($("ask-button").hidden) $("search-button").click();
    else $("ask-form").requestSubmit();
  }
};
function stopReading() {
  if ("speechSynthesis" in window && speechSynthesis.speaking)
    speechSynthesis.cancel();
}
window.addEventListener("pagehide", stopReading);
document.addEventListener("click", (e) => {
  if (e.target.closest("[data-view],#search-button,#ask-button")) stopReading();
});
new MutationObserver(() => {
  const region = $("answer-region");
  if (
    region.firstChild &&
    !$("view-ask").hidden &&
    region.getBoundingClientRect().bottom > window.innerHeight
  )
    region.scrollIntoView({ block: "start" });
}).observe($("answer-region"), { childList: true });

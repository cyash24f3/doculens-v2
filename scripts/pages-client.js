"use strict";
// The Pages site is always anonymous. No provider keys, auth headers or uploads.
(() => {
  const origin = "https://yash-doculens-v2.onrender.com/api/v1";
  const library = fetch("./static/library.json").then((r) => r.json());
  let remoteDocs,
    retryAt = 0;
  const recent = new Map();
  const mode = (text) =>
    (document.getElementById("mode-pill").textContent = text);

  async function live(path, body) {
    const response = await fetch(origin + path, {
      method: body ? "POST" : "GET",
      credentials: "omit",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(body ? 35000 : 5000),
    });
    if (!response.ok) throw new Error("Live service unavailable");
    return response.json();
  }

  // Score only the selected public documents with BM25. No embedding claims.
  function rank(passages, question) {
    const words = (text) => text.toLowerCase().match(/[\p{L}\p{N}_]+/gu) || [];
    const stop = new Set(
      "a an the in to my this is it when where how why what which i for and do does of are can on".split(
        " ",
      ),
    );
    const terms = [...new Set(words(question).filter((t) => !stop.has(t)))];
    const rows = passages.map((p) => ({ p, tokens: words(p.text) }));
    const avg = rows.reduce((n, r) => n + r.tokens.length, 0) / rows.length;
    const weight = terms.map((t) => {
      const df = rows.filter((r) => r.tokens.includes(t)).length;
      return Math.log(1 + (rows.length - df + 0.5) / (df + 0.5));
    });
    return rows
      .map(({ p, tokens }) => {
        const score = terms.reduce((total, t, i) => {
          const tf = tokens.filter((w) => w === t).length;
          return (
            total +
            (weight[i] * tf * 2.2) /
              (tf + 1.2 * (0.25 + (0.75 * tokens.length) / avg))
          );
        }, 0);
        return { evidence: p, score };
      })
      .filter((r) => r.score > 0)
      .sort((a, b) => b.score - a.score);
  }

  function local(data, path, body) {
    const started = performance.now();
    const question = body.question.trim();
    const example = !body.document_ids.length && data.examples[question];
    if (
      path === "/answers" &&
      example &&
      Object.hasOwn(data.examples, question)
    ) {
      mode("Saved example");
      return {
        ...example,
        method: "Recorded example",
        saved_example: true,
        timings: { total_ms: 0 },
      };
    }
    mode("Browser search");
    const pool = data.passages.filter(
      (p) =>
        !body.document_ids.length || body.document_ids.includes(p.document_id),
    );
    const results = rank(pool, question).slice(0, body.top_k);
    const method = "Browser keyword search";
    if (path === "/search")
      return {
        method,
        results,
        timings: { retrieval_total_ms: performance.now() - started },
      };
    return {
      method,
      status: "sources_only",
      answer:
        "Live AI is unavailable. These keyword matches come from the public sample library.",
      passages: results.map((r) => r.evidence),
    };
  }

  window.folioSample = async (path, body) => {
    if (path === "/config")
      return {
        generation_mode: "provider",
        public_provider_enabled: true,
        admin_enabled: false,
        upload_limit_bytes: 0,
      };
    const data = await library;
    if (path.startsWith("/documents?")) return { documents: data.documents };
    if (path.startsWith("/documents/")) {
      const doc = data.documents.find((d) => d.id === path.split("/")[2]);
      return { versions: [doc.active] };
    }
    if (path.startsWith("/evidence/")) {
      const id = path.split("/")[2].split("?")[0];
      return recent.get(id) || data.passages.find((p) => p.id === id);
    }
    if (!["/answers", "/search"].includes(path) || body?.corpus !== "sample")
      throw new Error("Only the sample library is available.");
    let result;
    if (Date.now() >= retryAt) {
      try {
        remoteDocs ??= (await live("/documents?corpus=sample&limit=100"))
          .documents;
        const ids = body.document_ids.map((id) => {
          const hash = data.documents.find((d) => d.id === id).active
            .raw_sha256;
          return remoteDocs.find((d) => d.active?.raw_sha256 === hash).id;
        });
        result = await live(path, { ...body, document_ids: ids });
        mode(
          result.status === "sources_only" ? "Source passages" : "Live service",
        );
      } catch {
        remoteDocs = undefined;
        retryAt = Date.now() + 60000;
      }
    }
    if (!result) result = local(data, path, body);
    recent.clear();
    for (const p of result.passages ||
      result.citations ||
      result.results.map((r) => r.evidence)) {
      const match = data.passages.find(
        (e) =>
          e.title === p.title && e.version === p.version && e.text === p.text,
      );
      const neighbors = data.passages.filter(
        (e) =>
          e.title === p.title &&
          e.version === p.version &&
          e.end >= p.start - 320 &&
          e.start <= p.end + 320,
      );
      recent.set(p.id, {
        ...p,
        surrounding_context:
          neighbors.map((e) => e.text).join("\n\n") || match?.text || p.text,
      });
    }
    return result;
  };
})();

(() => {
  const $ = (id) => document.getElementById(id);
  let pollTimer = null;
  let state = null;

  function banner(kind, text) {
    const el = $("banner");
    el.className = `banner ${kind}`;
    el.textContent = text;
  }

  function clearBanner() { $("banner").classList.add("hidden"); }

  async function api(method, path, body) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    let data = null;
    try { data = await res.json(); } catch (_) { /* non-JSON */ }
    return { ok: res.ok, status: res.status, data };
  }

  const fmtTime = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "—");

  function labelText(labels) {
    const keys = Object.keys(labels || {}).sort();
    if (!keys.length) return "{}";
    return "{" + keys.map((k) => `${k}="${labels[k]}"`).join(", ") + "}";
  }

  // ---- rendering -----------------------------------------------------------

  function renderAdmission(adm) {
    if (!adm) return '<div class="empty">无</div>';
    const verdict = adm.accepted
      ? '<span class="line ok">已准入</span>'
      : `<span class="line bad">已拒绝：${adm.reason === "collision" ? "同轮样本撞成同一时序" : "超出时序上限"}</span>`;
    const metrics = [
      ["本轮不同时序", adm.current_count],
      ["前两轮时序", adm.prior_count],
      ["与前两轮共用", adm.shared_count],
      ["合并去重", adm.distinct_count],
      ["上限", adm.limit],
    ];
    let html = `<div class="metrics">${metrics
      .map(([k, v]) => `<span class="metric">${k}<b>${v}</b></span>`)
      .join("")}</div>${verdict}`;
    if (adm.excess) html += `<div class="line bad">超出 ${adm.excess} 条时序（合并后 ${adm.distinct_count} / 上限 ${adm.limit}）</div>`;
    if (adm.conflicts && adm.conflicts.length) {
      html += `<div class="problems"><div class="warn">冲突时序（剩余标签）：</div>`;
      for (const c of adm.conflicts) {
        html += `<ul><li>${escapeHtml(c.series)}</li>`;
        for (const o of c.originals) html += `<li style="color:var(--muted)">原标签 ${escapeHtml(o)}</li>`;
        html += `</ul>`;
      }
      html += `</div>`;
    }
    if (adm.overflow_series && adm.overflow_series.length) {
      html += `<div class="problems"><div class="warn">超出的时序（前 20 条）：</div><ul>`;
      for (const s of adm.overflow_series.slice(0, 20)) {
        html += `<li>${escapeHtml(s.name + s.label_text)}</li>`;
      }
      html += `</ul></div>`;
    }
    if (adm.prior_round_seqs && adm.prior_round_seqs.length) {
      html += `<div class="kv" style="margin-top:8px">参与核算的历史轮次：${adm.prior_round_seqs.map((n) => "#" + n).join(", ")}</div>`;
    }
    return html;
  }

  const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, (c) => HTML_ESCAPES[c]);
  }

  // ---- source tracing ------------------------------------------------------

  function roundOptions(rounds, placeholder) {
    if (!rounds.length) return `<option value="">${placeholder}</option>`;
    return `<option value="">${placeholder}</option>` + rounds
      .map((r) => `<option value="${r.seq}">#${r.seq} · ${r.mode === "trial" ? "试切" : "常规"} · ${r.sample_count} 条样本</option>`)
      .join("");
  }

  async function fillTraceSeries() {
    const sel = $("trace-series");
    const seq = $("trace-earlier").value;
    if (!seq) {
      sel.innerHTML = '<option value="">请先选择较早轮次</option>';
      return;
    }
    const { ok, data } = await api("GET", `/api/rounds/${seq}`);
    if (!ok || !data || !data.round) {
      sel.innerHTML = '<option value="">轮次不可读</option>';
      return;
    }
    const samples = data.round.samples || [];
    sel.innerHTML = samples.length
      ? samples.map((s) => {
          const text = `${s.name}${s.label_text}`;
          return `<option value='${JSON.stringify({ metric: s.name, labels: s.labels }).replace(/'/g, "&#39;")}'>${escapeHtml(text)}</option>`;
        }).join("")
      : '<option value="">该轮次没有对外样本</option>';
  }

  function sampleLine(s) {
    return s ? `${escapeHtml(s.name)}${escapeHtml(s.label_text)} <b>${s.value}</b>` : '<span class="muted">（无）</span>';
  }

  function sourceList(samples) {
    if (!samples || !samples.length) return '<div class="muted">（无样本）</div>';
    return "<ul>" + samples.map((s) => `<li>${sampleLine(s)}</li>`).join("") + "</ul>";
  }

  const STATUS_TEXT = {
    same: ["来源未换", "ok"],
    relabelled: ["来源仍在，但对外标签已变（换标签）", "warn"],
    missing: ["后一轮缺样：来源已消失", "bad"],
  };

  function renderTrace(data) {
    const t = data.trace;
    const [statusText, statusCls] = STATUS_TEXT[t.later_status] || [t.later_status, "warn"];
    const verdict = t.source_changed
      ? (t.later_missing ? "来源已换（旧来源消失）" : "来源已换")
      : "来源未换";
    let html = `<div class="trace-head">
        <span class="badge ${statusCls}">${statusText}</span>
        <span class="badge ${t.source_changed ? "rejected" : "accepted"}">结论：${verdict}</span>
        <span class="meta">查询时序 <code>${escapeHtml(t.metric)}${escapeHtml(t.external_label_text)}</code> · 轮次 #${t.earlier_seq} → #${t.later_seq}</span>
      </div>
      <div class="grid two trace-grid">
        <div class="panel">
          <h3>较早轮次 #${t.earlier_seq} 的供数</h3>
          <div class="kv">对外时序：</div><div class="mono-cell">${sampleLine(t.earlier.external)}</div>
          <div class="kv">原始来源（删标前完整标签，共 ${t.earlier.sources.length} 条）：</div>${sourceList(t.earlier.sources)}
        </div>
        <div class="panel">
          <h3>较晚轮次 #${t.later_seq} 的供数</h3>
          <div class="kv">同一对外时序：</div><div class="mono-cell">${sampleLine(t.later.external)}</div>`;
    if (t.later_status === "relabelled") {
      html += `<div class="line warn">旧来源仍有样本，但改用别的对外标签：</div>
        <div class="mono-cell">${sampleLine(t.later.new_external)}</div>
        <div class="kv">对应的原始来源（共 ${t.later.sources.length} 条）：</div>${sourceList(t.later.sources)}`;
    } else if (t.later_status === "missing") {
      html += `<div class="line bad">较早轮次的来源在本轮没有任何原始样本（与“换标签”区分）。</div>`;
      if (t.later.external) {
        html += `<div class="kv">该对外时序由其它来源供数：</div>${sourceList(t.later.sources)}`;
      }
    } else {
      html += `<div class="kv">原始来源（共 ${t.later.sources.length} 条）：</div>${sourceList(t.later.sources)}`;
    }
    html += `</div></div>`;
    return html;
  }

  async function runTrace() {
    const out = $("trace-result");
    const earlierSeq = Number($("trace-earlier").value);
    const laterSeq = Number($("trace-later").value);
    const seriesRaw = $("trace-series").value;
    if (!earlierSeq || !laterSeq) {
      out.className = "trace-result";
      out.innerHTML = '<div class="line bad">请先选择两个轮次。</div>';
      return;
    }
    if (earlierSeq >= laterSeq) {
      out.className = "trace-result";
      out.innerHTML = '<div class="line bad">较早轮次必须严格小于较晚轮次。</div>';
      return;
    }
    let target;
    try { target = JSON.parse(seriesRaw); } catch (e) {
      out.className = "trace-result";
      out.innerHTML = '<div class="line bad">请选择一个对外时序。</div>';
      return;
    }
    out.className = "trace-result";
    out.innerHTML = '<div class="line warn">正在追溯两轮的原始样本… 期间发布照常进行。</div>';
    const { ok, status, data } = await api("POST", "/api/source-trace", {
      earlier_seq: earlierSeq,
      later_seq: laterSeq,
      metric: target.metric,
      labels: target.labels,
    });
    if (!ok) {
      const code = data && data.code;
      const msg = code === "round_expired"
        ? `轮次 #${data.seq} 已过期并移出历史，查询不到该轮数据。`
        : (data && data.error) || `HTTP ${status}`;
      out.className = "trace-result";
      out.innerHTML = `<div class="line bad">${escapeHtml(msg)}</div>`;
      return;
    }
    out.className = "trace-result";
    out.innerHTML = renderTrace(data);
  }

  function syncTraceControls() {
    const rounds = (state && state.history) || [];
    const earlierSel = $("trace-earlier");
    const laterSel = $("trace-later");
    const prevEarlier = earlierSel.value;
    const prevLater = laterSel.value;
    earlierSel.innerHTML = roundOptions(rounds, "选择较早轮次");
    laterSel.innerHTML = roundOptions(rounds, "选择较晚轮次");
    if ([...earlierSel.options].some((o) => o.value === prevEarlier)) earlierSel.value = prevEarlier;
    if ([...laterSel.options].some((o) => o.value === prevLater)) laterSel.value = prevLater;
    $("trace-hint").textContent = rounds.length >= 2
      ? "轮次按发布时间倒序展示；较早轮次的序号必须小于较晚轮次。"
      : "先在上方完成至少两轮发布，再选择轮次与时序。";
  }

  $("trace-earlier").addEventListener("change", fillTraceSeries);
  $("btn-trace").addEventListener("click", runTrace);

  function renderState(s) {
    state = s;
    $("chip-limit").textContent = s.limit;
    const last = s.last;
    $("chip-seq").textContent = last ? `#${last.seq}` : "—";
    $("chip-samples").textContent = last ? last.sample_count : "0";

    $("served-meta").textContent = last
      ? `轮次 #${last.seq} · 发布 ${fmtTime(last.published_at)} · ${last.mode === "trial" ? "试切" : "常规"} · 生效删标：${last.rules_text || "（无）"}`
      : "尚未发布";
    const samples = last ? last.samples : [];
    $("served-metrics").textContent = samples.length
      ? samples.map((x) => `${x.name}${labelText(x.labels)} ${x.value}`).join("\n")
      : "（空）";

    const q = s.quota || {};
    $("quota-meta").textContent = `已占 ${q.occupied} / ${q.limit}，剩余 ${q.remaining}；参考轮次 ${(q.round_seqs || []).map((n) => "#" + n).join(", ") || "无"}`;
    const fill = $("quota-fill");
    const pct = q.limit ? Math.min(100, (q.occupied / q.limit) * 100) : 0;
    fill.style.width = pct + "%";
    fill.classList.toggle("over", q.occupied > q.limit);
    $("quota-series").textContent = (q.series || []).length
      ? q.series.map((e) => `${e.name}${e.label_text}  ← ${e.rounds.map((n) => "#" + n).join(",")}`).join("\n")
      : "（空）";

    $("last-admission").className = "admission";
    $("last-admission").innerHTML = last ? renderAdmission(last.admission) : "尚未发布任何轮次";

    const hist = s.history || [];
    const box = $("history");
    if (!hist.length) {
      box.className = "history empty";
      box.textContent = "尚无历史";
    } else {
      box.className = "history";
      box.innerHTML = hist.slice(0, 8).map((r) => {
        const adm = r.admission;
        const cls = adm.accepted ? "accepted" : "rejected";
        const label = adm.accepted ? "已发布" : (adm.reason === "collision" ? "拒绝·冲突" : "拒绝·超额");
        return `<div class="round">
          <div class="top"><b>#${r.seq}</b><span class="badge ${cls}">${label}</span>
          <span class="badge ${r.mode}">${r.mode === "trial" ? "试切" : "常规"}</span>
          <span class="meta">${fmtTime(r.published_at)} · ${r.sample_count} 条样本 · ${r.distinct_count} 个时序</span></div>
          <div class="meta">删标：${escapeHtml(r.rules_text || "（无）")}${adm.excess ? ` · 超额 ${adm.excess}` : ""}${adm.conflicts.length ? ` · 冲突 ${adm.conflicts.length}` : ""}</div>
        </div>`;
      }).join("");
    }

    renderJobs(s.jobs || []);
    syncRulesFromState();
    syncTraceControls();
  }

  function renderJobs(jobs) {
    $("job-count").textContent = jobs.length;
    const body = $("jobs-body");
    if (!jobs.length) {
      body.innerHTML = '<tr><td colspan="6" class="empty">暂无任务</td></tr>';
      return;
    }
    body.innerHTML = jobs.slice(0, 12).map((j) => {
      const running = !["accepted", "rejected", "failed"].includes(j.status);
      const statusCls = running ? "running" : j.status;
      const statusText = { queued: "排队", capturing: "抓取中", publishing: "提交中", accepted: "已发布", rejected: "已拒绝", failed: "失败" }[j.status] || j.status;
      const r = j.result;
      let outcome = "—";
      if (j.error) outcome = escapeHtml(j.error);
      else if (r && r.accepted) outcome = `发布 #${r.seq}`;
      else if (r && !r.accepted) outcome = r.admission.reason === "collision" ? `冲突 ${r.admission.conflicts.length} 组` : `超额 ${r.admission.excess}`;
      const took = j.finished_at && j.started_at ? `${((j.finished_at - j.started_at) * 1000).toFixed(0)} ms` : "—";
      return `<tr><td class="mono">${j.id}</td><td><span class="badge ${j.mode}">${j.mode === "trial" ? "试切" : "常规"}</span></td>
        <td><span class="badge ${statusCls}">${statusText}</span></td><td>${j.scraped_count}</td>
        <td>${outcome}</td><td>${took}</td></tr>`;
    }).join("");
  }

  let rulesDirty = false;
  $("drop-rules").addEventListener("input", () => { rulesDirty = true; });

  function syncRulesFromState() {
    if (!state || rulesDirty) return;
    if (document.activeElement === $("drop-rules")) return;
    $("drop-rules").value = state.rules_text || "";
  }

  async function watchJob(jobId, targetEl) {
    const started = performance.now();
    const tick = async () => {
      const { ok, data } = await api("GET", `/api/scrapes/${jobId}`);
      if (!ok || !data) {
        targetEl.innerHTML = '<div class="line bad">任务查询失败</div>';
        return;
      }
      const job = data.job;
      if (["accepted", "rejected", "failed"].includes(job.status)) {
        clearBanner();
        targetEl.innerHTML = renderJobResult(job);
        await refresh();
        return;
      }
      targetEl.innerHTML = `<div class="line warn">抓取进行中（${job.status}，已等待 ${((performance.now() - started) / 1000).toFixed(1)}s）… 对外 /metrics 仍供出最近发布样本</div>`;
      setTimeout(tick, 500);
    };
    tick();
  }

  function renderJobResult(job) {
    if (job.status === "failed") {
      return `<div class="line bad">抓取失败：${escapeHtml(job.error)}</div>
        <div class="line kv">对外 /metrics 继续供出最近一次已发布样本。</div>`;
    }
    const r = job.result;
    if (!r) return '<div class="line bad">无结果</div>';
    if (r.accepted) {
      const rules = r.mode === "trial" ? r.applied_rules_text || "（清空删标）" : "（沿用现有）";
      return `<div class="line ok">已发布轮次 #${r.seq}</div>
        <div class="line kv">生效删标：${escapeHtml(rules)}</div>
        ${renderAdmission(r.admission)}`;
    }
    return `<div class="line bad">拒绝发布（${job.mode === "trial" ? "试切未生效，规则与对外样本保持原状" : "本轮未发布"}）</div>
      ${renderAdmission(r.admission)}`;
  }

  async function startScrape(mode, targetEl) {
    const btnN = $("btn-normal");
    const btnT = $("btn-trial");
    btnN.disabled = true;
    btnT.disabled = true;
    targetEl.innerHTML = '<div class="line warn">正在提交抓取…</div>';
    let body = { mode };
    if (mode === "trial") body.drop_rules = $("drop-rules").value;
    const { ok, status, data } = await api("POST", "/api/scrapes", body);
    btnN.disabled = false;
    btnT.disabled = false;
    if (!ok) {
      targetEl.innerHTML = `<div class="line bad">提交失败（HTTP ${status}）：${escapeHtml((data && data.error) || "")}</div>`;
      return;
    }
    if (mode === "trial") rulesDirty = false;
    watchJob(data.job.id, targetEl);
  }

  // ---- polling -------------------------------------------------------------

  async function refresh() {
    try {
      const { ok, data } = await api("GET", "/api/state");
      if (ok) renderState(data);
    } catch (e) {
      banner("error", `无法读取控制台状态：${e}`);
    }
  }

  async function checkSource() {
    const chip = $("chip-source");
    try {
      const { ok, data } = await api("GET", "/api/sample/status");
      if (!ok) throw new Error((data && data.error) || "unreachable");
      chip.className = "chip good";
      chip.textContent = `样例源：在线 · ${data.sample_count} 条 · ${data.mode}`;
      if (document.activeElement !== $("dataset")) {
        $("dataset").value = JSON.stringify(data.dataset, null, 2);
        $("delay-ms").value = data.delay_ms;
        $("sample-mode").value = data.mode;
      }
      $("sample-status").textContent = `抓取次数 ${data.scrapes} · 当前配置延迟 ${data.delay_ms}ms · 模式 ${data.mode}`;
    } catch (e) {
      chip.className = "chip bad";
      chip.textContent = "样例源：离线";
    }
  }

  function schedulePoll() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => { refresh(); checkSource(); }, 2000);
  }

  // ---- wiring --------------------------------------------------------------

  $("btn-normal").addEventListener("click", () => startScrape("normal", $("normal-result")));
  $("btn-trial").addEventListener("click", () => startScrape("trial", $("trial-result")));
  $("btn-validate").addEventListener("click", async () => {
    const out = $("rule-check");
    const { ok, data } = await api("POST", "/api/drop-rules/validate", { drop_rules: $("drop-rules").value });
    if (!ok) {
      out.className = "hint bad";
      out.textContent = "清单无效：" + ((data && data.error) || "");
      return;
    }
    out.className = "hint ok";
    out.textContent = data.rules_text ? "有效：" + data.rules_text.replace(/\n/g, "；") : "有效：空清单（不删标）";
  });

  $("btn-apply-dataset").addEventListener("click", async () => {
    let dataset;
    try { dataset = JSON.parse($("dataset").value); } catch (e) {
      banner("error", "数据集不是合法 JSON：" + e.message);
      return;
    }
    const { ok, data } = await api("POST", "/api/sample", { dataset });
    banner(ok ? "ok" : "error", ok ? "数据集已更新。" : "更新失败：" + ((data && data.error) || ""));
    checkSource();
  });

  $("btn-apply-behavior").addEventListener("click", async () => {
    const payload = { delay_ms: Number($("delay-ms").value || 0), mode: $("sample-mode").value };
    const { ok, data } = await api("POST", "/api/sample", payload);
    banner(ok ? "ok" : "error", ok ? `样例源行为已更新：延迟 ${payload.delay_ms}ms，模式 ${payload.mode}。` : "更新失败：" + ((data && data.error) || ""));
    checkSource();
  });

  $("btn-load-sample").addEventListener("click", checkSource);

  $("btn-reset-sample").addEventListener("click", async () => {
    const { ok, data } = await api("POST", "/api/sample/reset");
    banner(ok ? "ok" : "error", ok ? "已恢复默认样例。" : "恢复失败：" + ((data && data.error) || ""));
    checkSource();
  });

  refresh();
  checkSource();
  schedulePoll();
})();

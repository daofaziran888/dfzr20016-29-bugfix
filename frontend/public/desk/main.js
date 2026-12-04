import { $, api, notify, action } from "./client.js";

/* 客服分拣台：同文分歧证据 -> 主管裁决办理单 -> 样本交接回执 -> 模型依据。
 * 所有编号（反馈 id、修订 id、受理编号）都来自后端，前端不按文本猜编号。 */

const STATE_LABEL = {
  adjudication_effective: ["新裁决已进入模型", "ok"],
  ruling_pending: ["裁决受理中 · 在途判断", "warn"],
  divergence_open: ["同文分歧 · 待主管裁决", "bad"],
  tfidf: ["相似度判断", "muted"],
  low_confidence: ["低置信度 · 待人工复核", "warn"],
};
const RESOLUTION_LABEL = {
  adjudication: "已按当前有效裁决判定",
  divergence_unresolved: "分歧未决：未按编号自动改派",
  tfidf: "TF-IDF 相似度判定",
  low_confidence: "置信度不足，转人工",
};
const STAGE_LABEL = { accepted: "已受理", released: "样本已发布", effective: "裁决已生效", superseded: "已被新裁决替代", invalid: "证据对不上" };

const state = {
  labels: [],
  items: [],
  groups: [],
  tickets: [],
  selectedId: null,
  selectedTrace: null,
};

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}
function fmtTime(value) {
  return value ? String(value).slice(0, 19).replace("T", " ") : "—";
}
function badge(text, tone = "muted") {
  return `<span class="tag tag-${tone}">${esc(text)}</span>`;
}
function labelOptions(selected) {
  const opts = ['<option value="">请选择主题</option>']
    .concat(state.labels.map((t) => `<option value="${esc(t)}"${t === selected ? " selected" : ""}>${esc(t)}</option>`))
    .join("");
  return opts;
}
function ticketNoLink(no) {
  return `<button class="link-btn" type="button" data-restore="${esc(no)}">${esc(no)}</button>`;
}

// ---------- 数据加载与总渲染 ----------

async function loadAll() {
  const data = await api("/api/triage/recent");
  state.labels = data.labels || [];
  state.items = data.items || [];
  state.groups = data.divergences || [];
  state.tickets = data.tickets || [];
  populateSelects();
  renderRecent();
  renderGroups();
  renderTicketList();
}

function populateSelects() {
  const review = $("label");
  const currentReview = review.value;
  review.innerHTML = labelOptions(currentReview || state.selectedDetail?.reviewed || "");
  const corr = $("correction-label");
  const currentCorr = corr.value;
  corr.innerHTML = labelOptions(currentCorr);
  const ruling = $("adj-ruling");
  const currentRuling = ruling.value;
  const extra = new Set();
  for (const g of state.groups) for (const e of g.evidence) if (e.label) extra.add(e.label);
  const all = [...state.labels, ...extra];
  ruling.innerHTML = '<option value="">请选择裁决主题</option>'
    + all.map((t) => `<option value="${esc(t)}"${t === currentRuling ? " selected" : ""}>${esc(t)}</option>`).join("");
}

// ---------- 近期反馈列表（打开 8 / 12，关联确切修订） ----------

function revisionTag(rev) {
  if (!rev) return badge("无修订记录", "muted");
  if (rev.kind === "legacy" || rev.revision_id == null) {
    return badge("旧样本文字 · 来历不可核实", "warn");
  }
  const kind = rev.kind === "correction" ? "更正修订" : "复核修订";
  return badge(`${kind} #${rev.revision_id}（第 ${rev.revision_no} 版）· ${esc(rev.label)} · ${esc(rev.reviewer || "未署名")} · ${fmtTime(rev.created_at)}`, "ok");
}

function renderRecent() {
  const box = $("items");
  if (!state.items.length) {
    box.innerHTML = '<p class="empty-state">尚无反馈，先在上方提交一条用户原文。</p>';
    return;
  }
  box.innerHTML = state.items.map((row) => {
    const statusTag = row.reviewed
      ? badge(`当前结论：${row.reviewed}`, "ok")
      : badge(`未确认预测：${row.suggested || "待判断"}`, row.suggested ? "warn" : "bad");
    const staleTag = row.stale ? badge("裁决生效前的旧预测 · 可重新建议", "warn") : "";
    const ticketTags = (row.related_tickets || []).map((t) =>
      badge(`办理单 ${t.acceptance_no} · ${STAGE_LABEL[t.status] || t.status}`, t.status === "effective" ? "ok" : "warn")
    ).join(" ");
    return `
    <article class="feed-card" data-id="${row.id}">
      <div class="feed-head">
        <span class="feed-id">反馈 #${row.id} <small>预测编号 P${row.id}</small></span>
        <span class="feed-tags">${statusTag}${staleTag}</span>
      </div>
      <p class="feed-text">${esc(row.text)}</p>
      <div class="feed-meta">${revisionTag(row.revision)} ${row.origin === "legacy_text_only" ? badge("旧来历不可核实 · 不推猜反馈编号", "warn") : ""}</div>
      <div class="feed-meta">${ticketTags}</div>
      <div class="feed-actions">
        <button class="secondary" type="button" data-open="${row.id}">打开详情与确切修订</button>
        <button class="ghost" type="button" data-group-for="${esc(row.text_key || row.text)}">查看同文分歧</button>
      </div>
    </article>`;
  }).join("");
}

$("items").addEventListener("click", (event) => {
  const openBtn = event.target.closest("[data-open]");
  if (openBtn) {
    void openFeedback(Number(openBtn.dataset.open));
    return;
  }
  const groupBtn = event.target.closest("[data-group-for]");
  if (groupBtn) {
    const group = state.groups.find((g) => g.group_key === groupBtn.dataset.groupFor);
    if (group) {
      renderGroupCard(group, $("groups"));
      $("groups").scrollIntoView({ behavior: "smooth", block: "start" });
    } else {
      notify("该文本当前没有未决分歧组", false);
    }
  }
});

// ---------- 结果面板：预测 / 详情 / 修订 / 回查 / 重新建议 ----------

function stateBadge(stateKey, extra) {
  const [text, tone] = STATE_LABEL[stateKey] || ["判断", "muted"];
  return `${badge(text, tone)}${extra ? ` <span class="hint">${esc(extra)}</span>` : ""}`;
}

function renderPredictionResult(item) {
  $("result").hidden = false;
  const j = item.judgment || {};
  $("judgment-badge").innerHTML = stateBadge(j.state || item.state || (item.reviewed ? "tfidf" : "low_confidence"),
    j.resolution ? RESOLUTION_LABEL[j.resolution] || "" : "");
  $("prediction").innerHTML = item.suggested
    ? `预测主题：<strong>${esc(item.suggested)}</strong> · 样本相似度 ${Math.round((item.score || 0) * 100)}%`
    : `证据不足 / 需人工复核 · 原始最高相似度 ${Math.round((item.score || 0) * 100)}%`;
  $("example").innerHTML = item.example
    ? `当时相近样本：<span class="sample-text">${esc(item.example)}</span>`
    : "没有相同的文本特征";

  // 模型依据：裁决影响 + 样本身份
  const basis = item.basis || null;
  const eff = j.effective_adjudications || basis?.effective_adjudications || [];
  const pend = j.pending_adjudications || basis?.pending_adjudications || [];
  let basisHtml = "";
  if (eff.length || pend.length || basis?.resolution === "adjudication") {
    basisHtml = `<p class="basis-line">模型依据：`
      + (eff.length ? `已生效裁决 ${eff.map(ticketNoLink).join("、")}` : "暂无已生效裁决")
      + (pend.length ? `；受理中（未进入模型）${pend.map(ticketNoLink).join("、")}` : "")
      + `</p>`;
  }
  const legacySamples = (basis?.samples || []).filter((s) => s.source === "legacy_text_only");
  if (legacySamples.length) {
    basisHtml += `<p class="basis-line warn-text">其中 ${legacySamples.length} 条旧样本文字仅保存文本，旧来历不可核实，未反推反馈编号。</p>`;
  }
  $("basis-box").innerHTML = basisHtml;

  const inflight = item.in_flight || [];
  $("inflight-box").innerHTML = inflight.length
    ? `<div class="inflight"><h4>同文在途判断（${inflight.length}）</h4>`
      + inflight.map((p) => `<div class="inflight-row">${badge(`P${p.id}`, p.unconfirmed ? "warn" : "muted")}
          ${esc(p.suggested || "待判断")} · ${fmtTime(p.created_at)}
          ${p.stale ? badge("已落后于有效裁决", "bad") : ""}
          <button class="link-btn" type="button" data-open="${p.id}">打开</button></div>`).join("")
      + `</div>`
    : "";

  $("recheck-box").innerHTML = "";
  $("trace-box").innerHTML = "";
  state.selectedId = item.id;
  $("label").value = item.reviewed || item.suggested || "";
  $("correction-label").value = item.reviewed || item.suggested || "";
  $("recheck-btn").dataset.pid = item.id;
  $("trace-btn").dataset.pid = item.id;
}

async function openFeedback(id) {
  try {
    const detail = await api(`/api/triage/feedback/${id}`);
    state.selectedId = id;
    $("result").hidden = false;
    const resolution = detail.basis?.resolution;
    const stateKey = detail.reviewed ? "tfidf" : (resolution === "adjudication" ? "adjudication_effective"
      : resolution === "divergence_unresolved" ? "divergence_open"
      : detail.stale ? "ruling_pending" : "low_confidence");
    $("judgment-badge").innerHTML = stateBadge(stateKey, RESOLUTION_LABEL[resolution] || "");
    $("prediction").innerHTML = detail.suggested
      ? `预测主题：<strong>${esc(detail.suggested)}</strong> · 样本相似度 ${Math.round((detail.score || 0) * 100)}%`
      : `该反馈尚未确认主题${detail.stale ? "（保存时裁决未生效）" : ""}`;
    $("example").innerHTML = detail.example
      ? `当时实际样本：<span class="sample-text">${esc(detail.example)}</span>`
      : "未保存样本文字";
    const eff = detail.basis?.effective_adjudications || [];
    const pend = detail.basis?.pending_adjudications || [];
    $("basis-box").innerHTML = (eff.length || pend.length)
      ? `<p class="basis-line">该预测保存时的裁决快照：`
        + (eff.length ? `已生效 ${eff.map(ticketNoLink).join("、")}` : "无已生效裁决")
        + (pend.length ? `；受理中 ${pend.map(ticketNoLink).join("、")}` : "") + `</p>`
      : `<p class="basis-line muted-text">该记录没有完整的模型依据快照（旧版数据）。</p>`;
    $("inflight-box").innerHTML = "";
    $("recheck-box").innerHTML = detail.stale
      ? `<p class="warn-text">${esc(detail.stale_reason || "当前已有有效裁决")}，可继续未决分拣，或点「按当前有效裁决重新建议」。</p>`
      : "";
    renderDetailRevisions(detail);
    $("trace-box").innerHTML = "";
    $("label").value = detail.reviewed || detail.suggested || "";
    $("correction-label").value = detail.reviewed || detail.suggested || "";
    $("recheck-btn").dataset.pid = id;
    $("trace-btn").dataset.pid = id;
    $("result").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    notify(err.message, true);
  }
}

function renderDetailRevisions(detail) {
  const revisions = detail.revisions || [];
  const revHtml = revisions.length
    ? `<h4>确切修订（${revisions.length}）</h4><ul class="rev-list">`
      + revisions.map((r) => `<li class="rev-item ${r.kind === "correction" ? "is-correction" : ""}">
          ${badge(r.kind === "correction" ? "更正" : "复核", r.kind === "correction" ? "warn" : "ok")}
          <strong>修订 #${r.revision_id}</strong>（第 ${r.revision_no} 版）→ ${esc(r.label)}
          <span class="hint">${esc(r.reviewer || "未署名")} · ${fmtTime(r.created_at)}</span>
          ${r.note ? `<span class="hint">${esc(r.note)}</span>` : ""}
        </li>`).join("") + `</ul>`
    : `<p class="hint">没有修订记录${detail.origin === "legacy_text_only" ? "：旧版只保存样本文字，旧来历不可核实，不推猜反馈编号。" : "。"}</p>`;
  const tickets = (detail.related_tickets || []).map((t) =>
    `<button class="link-btn" type="button" data-restore="${esc(t.acceptance_no)}">恢复办理单 ${esc(t.acceptance_no)}（${esc(t.status_label)}）</button>`).join("");
  $("detail-box").innerHTML = `${revHtml}${tickets ? `<div class="related-tickets">${tickets}</div>` : ""}`;
}

// 预测表单
action($("form"), "submit", async () => {
  const text = $("message").value;
  const item = await api("/api/triage/predict", { text });
  await loadAll();
  renderPredictionResult(item);
  notify(item.state === "adjudication_effective"
    ? `预测已保存：新裁决 ${item.judgment.effective_adjudications.join("、")} 已进入模型`
    : item.state === "divergence_open"
      ? "预测已保存：同文分歧未决，已列出双方确切修订，等待主管裁决"
      : "预测已保存");
});

// 复核保存（追加修订）
action($("review"), "submit", async () => {
  if (!state.selectedId) throw new Error("请先从近期列表打开一条反馈");
  const label = $("label").value;
  if (!label) throw new Error("请选择确认的主题");
  const result = await api(`/api/triage/${state.selectedId}/review`, {
    label, reviewer: $("reviewer").value,
  });
  await loadAll();
  await openFeedback(state.selectedId);
  notify(result.message || "复核已保存，后续判断将按该修订身份回流");
});

// 更正
action($("correction"), "submit", async () => {
  if (!state.selectedId) throw new Error("请先打开一条反馈");
  const label = $("correction-label").value;
  if (!label) throw new Error("请选择更正后的主题");
  const result = await api(`/api/triage/${state.selectedId}/correction`, {
    label, note: $("correction-note").value, reviewer: "更正员",
  });
  $("correction-note").value = "";
  await loadAll();
  await openFeedback(state.selectedId);
  notify(result.message || "更正修订已保存");
});

// 重新建议
$("recheck-btn").addEventListener("click", async () => {
  const pid = Number($("recheck-btn").dataset.pid || state.selectedId);
  if (!pid) return notify("请先打开一条预测", true);
  try {
    const data = await api(`/api/triage/predictions/${pid}/recheck`, {});
    const rc = data.recheck;
    $("recheck-box").innerHTML = `<div class="recheck-result">
      <h4>核对实际生效后出新建议（不覆盖 P${pid} 保存的当时样本）</h4>
      <p>${stateBadge(rc.state, RESOLUTION_LABEL[rc.resolution] || "")}</p>
      <p>新建议主题：<strong>${esc(rc.suggested || "仍需人工裁决/复核")}</strong> · 相似度 ${Math.round((rc.score || 0) * 100)}%</p>
      <p class="hint">依据裁决：${(rc.effective_adjudications || []).map(ticketNoLink).join("、") || "无有效裁决，继续未决分拣"}</p>
      <p class="hint">原 P${pid} 当时分数 ${data.original.score ?? "—"}、样本「${esc(data.original.example || "—")}」仍可查。</p>
    </div>`;
    notify(data.message);
    await loadAll();
  } catch (err) { notify(err.message, true); }
});

// 回查影响
$("trace-btn").addEventListener("click", async () => {
  const pid = Number($("trace-btn").dataset.pid || state.selectedId);
  if (!pid) return notify("请先打开一条预测", true);
  try {
    const trace = await api(`/api/triage/predictions/${pid}/trace`);
    $("trace-box").innerHTML = renderTrace(trace);
  } catch (err) { notify(err.message, true); }
});

function renderTrace(trace) {
  const influenced = (trace.influenced_by || []).map((t) =>
    `<li>${ticketNoLink(t.acceptance_no)} → 裁决主题 <strong>${esc(t.ruling_label)}</strong>（生效于 ${fmtTime(t.effective_at)}）</li>`).join("");
  const timeline = (trace.timeline || []).map((e) => `
    <li class="${e.after_prediction ? "after" : ""}">
      ${fmtTime(e.at)} · 反馈 #${e.feedback_id} · 修订 #${e.revision_id}（R${e.revision_no}）· ${esc(e.label)}
      ${badge(e.kind === "correction" ? "更正" : "复核", e.kind === "correction" ? "warn" : "muted")}
      ${e.after_prediction ? badge("发生在本预测之后", "bad") : ""}
    </li>`).join("");
  return `<div class="trace-panel">
    <h4>模型影响回查 · P${trace.prediction_id}</h4>
    <p class="trace-conclusion">${esc(trace.conclusion)}</p>
    <p><strong>实际影响该模型的有效裁决：</strong>${influenced || "无"}</p>
    <h5>同文证据时间线</h5><ul class="timeline">${timeline || "<li>无修订记录</li>"}</ul>
  </div>`;
}

// ---------- 分歧分组与裁决表单 ----------

function renderGroups() {
  const box = $("groups");
  if (!state.groups.length) {
    box.innerHTML = '<p class="empty-state">当前没有同文分歧。两条同文反馈出现不同已确认结论时会出现在这里。</p>';
    return;
  }
  box.innerHTML = state.groups.map((g, idx) => groupCardHtml(g, idx)).join("");
}

function groupCardHtml(g) {
  const evidence = (g.evidence || []).map((e) => `
    <li class="evidence-item">
      <label class="evidence-check">
        <input type="checkbox" class="adj-check" data-feedback="${e.feedback_id}"
          data-revision="${e.revision_id ?? ""}" data-revision-no="${e.revision_no ?? ""}"
          data-label="${esc(e.label || "")}" ${e.revision_id ? "checked" : "disabled"} />
        <span>反馈 <strong>#${e.feedback_id}</strong> · 确切修订
          ${e.revision_id ? `<strong>#${e.revision_id}</strong>（R${e.revision_no}）` : "无修订身份"}
          → <strong>${esc(e.label || "未判定")}</strong>
          <small>${esc(e.reviewer || "未署名")} · ${fmtTime(e.created_at)}${e.legacy ? " · 旧来历不可核实" : ""}</small>
        </span>
      </label>
    </li>`).join("");
  const conflictBanner = g.conflict
    ? `<div class="conflict-banner">${badge("分歧证据对不上", "bad")}
        同文存在不同已确认结论：${g.labels.map((l) => `<strong>${esc(l)}</strong>`).join(" / ")}；
        主管未作有效裁决前，系统不按编号顺序确定可直接改派的主题。</div>`
    : `<div class="conflict-banner">${badge("已有办理单", "warn")}</div>`;
  const tickets = (g.tickets || []).map((t) =>
    `<button class="link-btn" type="button" data-restore="${esc(t.acceptance_no)}">${esc(t.acceptance_no)} · ${esc(t.status_label)}</button>`).join(" ");
  return `<article class="group-card" data-key="${esc(g.group_key)}">
    <h4>同文分歧组</h4>
    <p class="feed-text">${esc(g.text)}</p>
    ${conflictBanner}
    <ul class="evidence-list">${evidence}</ul>
    <div class="feed-actions">
      <button class="primary" type="button" data-adjudicate="${esc(g.group_key)}">按这些确切修订提交裁决</button>
      ${tickets}
    </div>
  </article>`;
}

function renderGroupCard(g, container) {
  container.innerHTML = groupCardHtml(g);
}

$("groups").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-adjudicate]");
  if (!btn) return;
  const key = btn.dataset.adjudicate;
  const group = state.groups.find((g) => g.group_key === key);
  if (!group) return;
  $("adj-text").value = key;
  $("adj-ruling").value = group.labels[0] || "";
  $("adj-note").value = `按反馈 ${group.evidence.map((e) => e.feedback_id).join(" 和 ")} 的特定修订裁决`;
  renderAdjItems(group);
  $("adjud-form").scrollIntoView({ behavior: "smooth", block: "start" });
  notify("已带入该分歧组的确切修订，请核对后提交裁决");
});

function renderAdjItems(group) {
  const box = $("adj-items");
  box.innerHTML = (group.evidence || []).map((e) => `
    <label class="revision-check">
      <input type="checkbox" class="adj-check" data-feedback="${e.feedback_id}"
        data-revision="${e.revision_id ?? ""}" data-revision-no="${e.revision_no ?? ""}"
        data-label="${esc(e.label || "")}" ${e.revision_id ? "checked" : "disabled"} />
      <span>反馈 #${e.feedback_id} · 修订 #${e.revision_id ?? "—"}（R${e.revision_no ?? "—"}）
        → ${esc(e.label || "未判定")} · ${esc(e.reviewer || "未署名")}</span>
    </label>`).join("");
}

$("adj-clear").addEventListener("click", () => {
  $("adj-text").value = "";
  $("adj-items").innerHTML = '<span class="hint">先在上方分歧组点击「按这些确切修订提交裁决」。</span>';
  $("adj-result").innerHTML = "";
});

action($("adjud-form"), "submit", async () => {
  const text = $("adj-text").value;
  const rulingLabel = $("adj-ruling").value;
  const checks = [...$("adj-items").querySelectorAll(".adj-check:checked")];
  const items = checks.map((cb) => ({
    feedback_id: Number(cb.dataset.feedback),
    revision_id: cb.dataset.revision ? Number(cb.dataset.revision) : null,
    revision_no: cb.dataset.revisionNo ? Number(cb.dataset.revisionNo) : null,
  })).filter((i) => i.revision_id != null);
  if (!text) throw new Error("请从分歧组带入同文原文与修订");
  if (!rulingLabel) throw new Error("请选择裁决主题");
  if (items.length < 2) throw new Error("裁决必须至少关联两条反馈各自的确切修订");
  const payload = {
    text, ruling_label: rulingLabel,
    supervisor: $("adj-supervisor").value || "主管",
    note: $("adj-note").value, items,
  };
  const ticket = await api("/api/triage/adjudications", payload);
  $("adj-result").innerHTML = `
    <div class="adj-accepted ${ticket.duplicate ? "is-duplicate" : ""}">
      <h4>${ticket.duplicate ? "同一裁决重复提交 · 只生效一次" : "裁决已受理"}</h4>
      <p>受理编号：<strong class="accept-no">${esc(ticket.acceptance_no)}</strong></p>
      <p class="hint">${esc(ticket.message || "")}</p>
      <p>证据核对：${badge(ticket.verification?.证据核对 || "—", ticket.verification?.aligned ? "ok" : "bad")}</p>
      <div class="row-actions">
        <button class="primary" type="button" data-restore="${esc(ticket.acceptance_no)}">恢复并核对本次受理</button>
        <button class="secondary" type="button" data-trace-ticket="${esc(ticket.acceptance_no)}">回查裁决影响</button>
      </div>
    </div>`;
  $("restore-no").value = ticket.acceptance_no;
  await loadAll();
  restoreTicket(ticket.acceptance_no).catch((e) => notify(e.message, true));
  notify(ticket.duplicate ? `重复提交已忽略，仍为 ${ticket.acceptance_no}` : `裁决受理成功，编号 ${ticket.acceptance_no}`);
});

// ---------- 办理单恢复 / 核对 / 交接 ----------

action($("restore-form"), "submit", async () => {
  const no = $("restore-no").value.trim();
  if (!no) throw new Error("请输入受理编号");
  await restoreTicket(no);
});

async function restoreTicket(no) {
  const ticket = await api(`/api/triage/adjudications/${encodeURIComponent(no)}`);
  state.restoredNo = no;
  renderTicketDetail(ticket);
}

function renderTicketDetail(t) {
  const itemsHtml = (t.items || []).map((i) => `
    <tr class="${i.aligned ? "" : "row-mismatch"}">
      <td>反馈 #${i.feedback_id}</td>
      <td>修订 #${i.revision_id}${i.revision_no ? `（R${i.revision_no}）` : ""}</td>
      <td>${esc(i.label)}</td>
      <td>${i.is_current_revision ? badge("当前修订", "ok")
        : badge(`已被 #${i.superseded_by} 替代（引用修订仍可核对）`, "warn")}</td>
      <td>${badge(i.核对结果, i.aligned ? "ok" : "bad")}
        ${(i.issues || []).length ? `<div class="issue-list">${i.issues.map((x) => `<div>· ${esc(x)}</div>`).join("")}</div>` : ""}</td>
    </tr>`).join("");
  const handoffs = (t.handoffs || []).map((h) =>
    `<li>${fmtTime(h.created_at)} · ${h.stage === "receipt" ? "模型样本接收回执" : "样本发布"} · 回执号 ${esc(h.receipt_no || "—")} · ${esc(h.actor || "")}</li>`).join("");
  $("ticket-detail").innerHTML = `
    <article class="ticket-card" id="ticket-detail-card">
      <div class="ticket-head">
        <h4>人工分歧办理单 <span class="accept-no">${esc(t.acceptance_no)}</span></h4>
        ${badge(t.status_label, t.status === "effective" ? "ok" : t.status === "superseded" ? "muted" : "warn")}
        ${badge(t.verification?.证据核对 || "—", t.verification?.aligned ? "ok" : "bad")}
        ${t.duplicate ? badge("重复提交返回原单", "warn") : ""}
      </div>
      <p>分歧原文：<span class="sample-text">${esc(t.text)}</span></p>
      <p>裁决主题：<strong>${esc(t.ruling_label)}</strong> · 主管：${esc(t.supervisor)} · 提交：${fmtTime(t.created_at)}</p>
      ${t.note ? `<p class="hint">备注：${esc(t.note)}</p>` : ""}
      <table class="ticket-table">
        <thead><tr><th>反馈编号</th><th>参与裁决的修订</th><th>裁决引用主题</th><th>修订状态</th><th>核对</th></tr></thead>
        <tbody>${itemsHtml}</tbody>
      </table>
      <div class="handoff-stages">
        <p><strong>分开办理的阶段：</strong>① 裁决受理（已出编号）→ ② 样本发布 → ③ 模型样本接收回执（生效）</p>
        <ul class="timeline">${handoffs || "<li>尚无样本发布 / 接收回执记录</li>"}</ul>
        <div class="row-actions">
          <button class="secondary" type="button" data-handoff="release" data-no="${esc(t.acceptance_no)}">登记样本发布</button>
          <button class="primary" type="button" data-handoff="receipt" data-no="${esc(t.acceptance_no)}">登记模型样本接收回执（裁决生效）</button>
          <button class="ghost" type="button" data-trace-ticket="${esc(t.acceptance_no)}">回查模型影响</button>
        </div>
      </div>
      <div id="ticket-trace"></div>
    </article>`;
  $("ticket-detail-card").scrollIntoView({ behavior: "smooth", block: "start" });
}

$("ticket-detail").addEventListener("click", async (event) => {
  const handoffBtn = event.target.closest("[data-handoff]");
  if (handoffBtn) {
    const no = handoffBtn.dataset.no;
    const stage = handoffBtn.dataset.handoff;
    try {
      const t = await api(`/api/triage/adjudications/${encodeURIComponent(no)}/${stage}`, {
        stage, actor: stage === "receipt" ? "模型样本接收" : "样本发布岗",
      });
      await loadAll();
      renderTicketDetail(t);
      notify(t.message || "交接已登记");
    } catch (err) { notify(err.message, true); }
    return;
  }
  const traceBtn = event.target.closest("[data-trace-ticket]");
  if (traceBtn) {
    const impact = await api(`/api/triage/adjudications/${encodeURIComponent(traceBtn.dataset.traceTicket)}/trace`);
    $("ticket-trace").innerHTML = renderTicketImpact(impact);
  }
});

function renderTicketImpact(impact) {
  const affected = (impact.affected_predictions || []).map((p) =>
    `<li>P${p.prediction_id}（${fmtTime(p.created_at)}）→ ${esc(p.suggested || "未确认")}：${esc(p.how)}</li>`).join("");
  const window = (impact.window_predictions || []).map((p) =>
    `<li>P${p.prediction_id}（${fmtTime(p.created_at)}）→ ${esc(p.suggested || "未确认")}：${esc(p.how)}</li>`).join("");
  return `<div class="trace-panel"><h4>裁决影响回查 · ${esc(impact.acceptance_no)}</h4>
    <p class="trace-conclusion">${esc(impact.conclusion)}</p>
    <p><strong>实际受该有效裁决影响：</strong></p><ul class="timeline">${affected || "<li>无</li>"}</ul>
    <p><strong>回包到达前的同文在途预测：</strong></p><ul class="timeline">${window || "<li>无</li>"}</ul></div>`;
}

function renderTicketList() {
  const box = $("ticket-list");
  if (!state.tickets.length) {
    box.innerHTML = '<p class="empty-state">还没有人工分歧办理单。</p>';
    return;
  }
  box.innerHTML = state.tickets.map((t) => `
    <article class="ticket-mini">
      <div class="ticket-head">
        <strong>${esc(t.acceptance_no)}</strong>
        ${badge(t.status_label, t.status === "effective" ? "ok" : "warn")}
        ${badge(t.verification?.证据核对 || "—", t.verification?.aligned ? "ok" : "bad")}
      </div>
      <p class="hint">裁决主题 <strong>${esc(t.ruling_label)}</strong> · 主管 ${esc(t.supervisor)} · ${fmtTime(t.created_at)}</p>
      <p class="hint">证据：${(t.items || []).map((i) => `反馈#${i.feedback_id}/修订#${i.revision_id}`).join("、")}</p>
      <div class="feed-actions">
        <button class="secondary" type="button" data-restore="${esc(t.acceptance_no)}">恢复核对</button>
        <button class="ghost" type="button" data-trace-ticket="${esc(t.acceptance_no)}">回查影响</button>
      </div>
    </article>`).join("");
}

// 全局委托：受理编号按钮（结果区/列表/表单结果里都可能出现）
document.addEventListener("click", async (event) => {
  const restoreBtn = event.target.closest("[data-restore]");
  if (restoreBtn && !$("ticket-detail").contains(restoreBtn)) {
    $("restore-no").value = restoreBtn.dataset.restore;
    try { await restoreTicket(restoreBtn.dataset.restore); }
    catch (err) { notify(err.message, true); }
    return;
  }
  const traceTicketBtn = event.target.closest("[data-trace-ticket]");
  if (traceTicketBtn && !$("ticket-detail").contains(traceTicketBtn)) {
    try {
      const impact = await api(`/api/triage/adjudications/${encodeURIComponent(traceTicketBtn.dataset.traceTicket)}/trace`);
      $("ticket-detail").scrollIntoView({ behavior: "smooth", block: "start" });
      restoreTicket(traceTicketBtn.dataset.traceTicket).then((t) => {
        const slot = $("ticket-trace");
        if (slot) slot.innerHTML = renderTicketImpact(impact);
      }).catch((e) => notify(e.message, true));
    } catch (err) { notify(err.message, true); }
  }
});

// ---------- 启动 ----------

$("adj-items").innerHTML = '<span class="hint">先在上方分歧组点击「按这些确切修订提交裁决」。</span>';
loadAll().catch((e) => notify(e.message, true));

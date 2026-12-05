"use strict";

const $ = (s) => document.querySelector(s);
const state = { data: null, chat: [], editing: new Set(), busy: false };

const STATUS = {
  pending: ["Ждет оплаты", "wait"],
  waiting_for_capture: ["Ждет подтверждения", "wait"],
  succeeded: ["Оплачено", "ok"],
  canceled: ["Отменен", "bad"],
};
const DRAFT_STATUS = {
  proposed: ["Ждет решения", "wait"], approved: ["Подтвержден", "neutral"], executing: ["Выполняется", "wait"],
  done: ["Ссылки отправлены", "ok"], failed: ["Ошибка", "bad"], rejected: ["Отклонен", "neutral"],
};
const TOOL_NAMES = {
  list_at_risk: "риски", get_student: "ученик", get_price_list: "прайс", list_groups: "группы",
  list_drafts: "черновики", list_payments: "платежи", check_payment: "проверка оплаты",
  finance_summary: "сводка ЮKassa", propose_renewal: "черновик продления", propose_collection: "черновик сбора",
};

function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function rub(value) {
  const n = Number(value || 0);
  return n.toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + " ₽";
}

function time(iso) {
  if (!iso) return "";
  return new Date(iso).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
}

function dateTime(iso) {
  if (!iso) return "";
  return new Date(iso).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
}

// Простая разметка ответа модели: **жирный**, списки, абзацы. Сначала экранирование.
function markdown(text) {
  const lines = esc(text).split("\n");
  let html = "", list = false;
  for (const raw of lines) {
    const line = raw.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
    const item = line.match(/^\s*(?:[-*•]|\d+\.)\s+(.*)$/);
    if (item) {
      if (!list) { html += "<ul>"; list = true; }
      html += `<li>${item[1]}</li>`;
      continue;
    }
    if (list) { html += "</ul>"; list = false; }
    if (line.trim()) html += `<p>${line}</p>`;
  }
  return html + (list ? "</ul>" : "");
}

function toast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { el.hidden = true; }, 5000);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    method: options.body ? "POST" : options.method || "GET",
    headers: { "Content-Type": "application/json" },
    body: options.body ? JSON.stringify(options.body) : options.method === "POST" ? "{}" : undefined,
  });
  let data = null;
  try { data = await response.json(); } catch { data = null; }
  if (!response.ok) {
    const detail = data && data.detail;
    throw new Error(typeof detail === "string" ? detail : "Ошибка запроса");
  }
  return data;
}

// ---------------------------------------------------------------- отрисовка
function renderMetrics(d) {
  const m = d.metrics;
  const items = [
    [m.at_risk, `в зоне риска из ${m.students}, высокий: ${m.high_risk}`],
    [m.proposed, "ждут вашего решения"],
    [m.links_sent, "ссылок и счетов отправлено"],
    [rub(m.paid_sum), `оплачено (${m.paid})`],
    [m.applied, "учтено в CRM после оплаты"],
  ];
  $("#metrics").innerHTML = items
    .map(([v, l]) => `<div class="metric"><div class="value">${esc(v)}</div><div class="label">${esc(l)}</div></div>`)
    .join("");
}

function draftCard(dr, cap) {
  const discount = dr.discount_percent || 0;
  const was = discount && dr.base_price ? `<span class="was">${rub(dr.base_price)}</span>` : "";
  const who = dr.kind === "renewal" ? esc(dr.student) : `Сбор: ${dr.families} семей`;
  const sub = dr.kind === "renewal" ? `${esc(dr.group || "")} · ${esc(dr.title)}` : `${esc(dr.title)} · до ${esc(dr.due_date || "")}`;
  const per = dr.kind === "collection" ? `<div class="muted">всего</div>` : discount ? `<div class="muted">скидка ${discount}%</div>` : "";
  const editing = state.editing.has(dr.id);
  const options = Array.from({ length: cap + 1 }, (_, i) =>
    `<option value="${i}" ${i === discount ? "selected" : ""}>Скидка ${i}%</option>`).join("");
  const body = editing
    ? `<textarea data-message="${dr.id}">${esc(dr.message)}</textarea>
       <div class="card-actions">
         <select data-discount="${dr.id}">${options}</select>
         <button class="btn primary" data-save="${dr.id}">Сохранить</button>
         <button class="btn ghost" data-cancel-edit="${dr.id}">Отмена</button>
       </div>`
    : `<p class="msg-preview">${esc(dr.message)}</p>
       <div class="card-actions">
         <button class="btn primary" data-approve="${dr.id}">Подтвердить и отправить</button>
         ${dr.kind === "renewal" ? `<button class="btn" data-edit="${dr.id}">Изменить</button>` : ""}
         <button class="btn danger" data-reject="${dr.id}">Отклонить</button>
       </div>`;
  return `<article class="card">
    <div class="card-head">
      <div><div class="who">${who}</div><div class="what">${sub}</div></div>
      <div class="amount">${was}<span class="now">${rub(dr.total)}</span>${per}</div>
    </div>
    <div class="why"><b>Почему агент предлагает:</b> ${esc(dr.reason)}</div>
    ${body}
  </article>`;
}

function renderInbox(d) {
  const proposed = d.drafts.filter((x) => x.status === "proposed");
  const recent = d.drafts.filter((x) => x.status !== "proposed").slice(0, 6);
  let html = proposed.length
    ? proposed.map((x) => draftCard(x, d.limits.discount_cap_percent)).join("")
    : `<div class="empty">Новых предложений нет. Запустите утренний обход или дайте поручение в чате.</div>`;
  if (recent.length) {
    html += `<h3 class="muted" style="margin:16px 0 8px;font-size:13px">Недавние решения</h3>` + recent
      .map((x) => {
        const [label, cls] = DRAFT_STATUS[x.status] || [x.status, "neutral"];
        const who = x.student || `${x.families} семей`;
        return `<div class="card-head" style="padding:6px 0;border-bottom:1px solid var(--line)">
          <div>${esc(who)} <span class="muted">· ${esc(x.title)}</span>${x.error ? `<div class="muted">${esc(x.error)}</div>` : ""}</div>
          <div><span class="status ${cls}">${label}</span> <b>${rub(x.total)}</b></div></div>`;
      }).join("");
  }
  $("#inbox").innerHTML = html;
}

function renderPayments(d) {
  if (!d.operations.length) {
    $("#payments").innerHTML = `<tr><td class="muted">Пока нет. Подтвердите предложение во входящих.</td></tr>`;
    return;
  }
  const rows = d.operations.map((o) => {
    const [label, cls] = STATUS[o.status] || [o.status, "neutral"];
    const receipt = o.receipt === "succeeded" ? "пробит" : o.receipt ? o.receipt : "нет";
    const notes = [o.reminded ? "напоминание отправлено" : "", o.followup_draft_id ? "предложен вариант дешевле" : ""]
      .filter(Boolean).join(", ");
    return `<tr>
      <td>${esc(o.student)}<div class="muted">${o.kind === "invoice" ? "счет" : "платеж"} · ${dateTime(o.created_at)}</div></td>
      <td><b>${rub(o.amount)}</b></td>
      <td><span class="status ${cls}">${label}</span>${notes ? `<div class="muted">${esc(notes)}</div>` : ""}</td>
      <td>${o.status === "succeeded" ? `чек ${esc(receipt)}` : "<span class='muted'>чек после оплаты</span>"}</td>
      <td>${o.crm_applied ? "<span class='status ok'>в CRM</span>" : "<span class='muted'>ждем ЮKassa</span>"}</td>
      <td>${o.url && o.status === "pending" ? `<a href="${esc(o.url)}" target="_blank" rel="noopener noreferrer">Ссылка</a>` : ""}
          <button class="btn ghost" data-check="${esc(o.id)}">Проверить</button></td>
    </tr>`;
  }).join("");
  $("#payments").innerHTML = `<tr><th>Кому</th><th>Сумма</th><th>Статус</th><th>Чек</th><th>CRM</th><th></th></tr>${rows}`;
}

function journalText(e) {
  const d = e.data || {};
  switch (e.event) {
    case "agent_request": return `Запрос к агенту: «${d.request}»`;
    case "agent_answer": return `ответил: инструментов ${d.steps}, обращений к модели ${d.llm_calls}, новых предложений ${d.drafts.length}`;
    case "tool_call": return `вызвал ${TOOL_NAMES[d.tool] || d.tool}${d.ok ? "" : `: ошибка, ${d.error}`}`;
    case "draft_created": return `Предложен черновик ${d.kind === "renewal" ? "продления" : "сбора"} на ${rub(d.total)}`;
    case "draft_approved": return "Подтвердил черновик";
    case "draft_rejected": return "Отклонил черновик";
    case "draft_edited": return `Изменил черновик: скидка ${d.discount_percent}%, сумма ${rub(d.total)}`;
    case "draft_done": return "Ссылки созданы и отправлены родителям";
    case "draft_failed": return `Черновик не выполнен: ${(d.errors || []).join("; ")}`;
    case "operation_created": return `Создан ${d.kind === "invoice" ? "счет" : "платеж"} в ЮKassa, родитель ${d.notified ? "уведомлен в кабинете" : "не уведомлен"}`;
    case "call": return `MCP ЮKassa: ${d.tool}`;
    case "result": return `MCP ЮKassa: ${d.tool} → ${d.result?.status || "ок"}`;
    case "error": return `MCP ЮKassa: ${d.tool}, ошибка ${d.message}`;
    case "crm_applied": return `Оплата подтверждена ЮKassa, учтена в CRM (чек: ${d.receipt_status || "нет данных"})`;
    case "amount_mismatch": return "Сумма в ЮKassa не совпала, в CRM не учтено";
    case "reminder_sent": return "Напоминание родителю о неоплаченной ссылке";
    case "alternative_proposed": return "Платеж отменен: предложен вариант дешевле";
    case "reconcile": return `Сверка: платежей ${d.payments_seen}, исправлено ${d.status_fixed}, учтено позже ${d.applied_late}`;
    case "watch_summary": return `Проверка оплат: учтено ${d.applied}, напоминаний ${d.reminders}, ошибок ${d.errors}`;
    case "agent_stopped": return "Остановил агента";
    case "agent_enabled": return "Включил агента";
    case "llm_error": return `Модель недоступна: ${d.error}`;
    default: return e.event;
  }
}

const ACTOR = { agent: "Агент", owner: "Владелец", system: "Код", mcp: "ЮKassa", scheduler: "Расписание" };

function renderJournal(events) {
  $("#journal").innerHTML = events
    .filter((e) => !(e.actor === "mcp" && e.event === "call"))
    .filter((e) => !(e.event === "tool_call" && e.data?.ok && String(e.data.tool).startsWith("propose_")))
    .slice(0, 60)
    .map((e) => `<li><span class="t">${time(e.ts)}</span><span><span class="who-${esc(e.actor === "scheduler" ? "system" : e.actor)}">${ACTOR[e.actor] || esc(e.actor)}</span> ${esc(journalText(e))}</span></li>`)
    .join("");
}

function renderScan(d) {
  const scan = d.last_scan;
  $("#scan-panel").hidden = !scan;
  if (!scan) return;
  $("#scan-meta").textContent = `${dateTime(scan.at)} · ${scan.by === "scheduler" ? "по расписанию" : "запущен вручную"}`;
  $("#scan-text").innerHTML = markdown(scan.text || scan.error || "");
}

function renderToggle(d) {
  const btn = $("#toggle");
  btn.textContent = d.agent_enabled ? "Агент работает · остановить" : "Агент остановлен · включить";
  btn.className = "pill " + (d.agent_enabled ? "on" : "off");
}

async function refresh() {
  try {
    const [data, journal] = await Promise.all([api("api/state"), api("api/audit?limit=120")]);
    state.data = data;
    $("#school").textContent = `· ${data.school}`;
    renderMetrics(data);
    renderToggle(data);
    if (!state.editing.size) renderInbox(data);
    renderPayments(data);
    renderScan(data);
    renderJournal(journal);
  } catch (err) {
    toast(err.message);
  }
}

// ------------------------------------------------------------------ чат
function addMessage(role, html, extra = "") {
  const el = document.createElement("div");
  el.className = `msg ${role} ${extra}`;
  el.innerHTML = html;
  $("#chat-log").appendChild(el);
  $("#chat-log").scrollTop = $("#chat-log").scrollHeight;
  return el;
}

function stepsLine(steps) {
  if (!steps || !steps.length) return "";
  return `<div class="steps">инструменты: ${steps.map((s) => `${TOOL_NAMES[s.tool] || s.tool}${s.ok ? "" : " (ошибка)"}`).join(" · ")}</div>`;
}

async function sendChat(text) {
  if (state.busy || !text.trim()) return;
  state.busy = true;
  addMessage("user", esc(text));
  const pending = addMessage("agent", "Смотрю CRM и ЮKassa…", "thinking");
  try {
    const result = await api("api/chat", { body: { message: text, history: state.chat.slice(-6) } });
    pending.className = "msg agent";
    pending.innerHTML = markdown(result.answer || result.error || "Нет ответа") + stepsLine(result.steps);
    state.chat.push({ role: "user", content: text }, { role: "assistant", content: result.raw || "" });
    if (result.drafts && result.drafts.length) toast(`Новых предложений во входящих: ${result.drafts.length}`);
  } catch (err) {
    pending.className = "msg agent";
    pending.textContent = err.message;
  } finally {
    state.busy = false;
    refresh();
  }
}

// --------------------------------------------------------------- события
document.addEventListener("click", async (event) => {
  const t = event.target.closest("button, .chip");
  if (!t) return;
  const run = async (fn, okText) => {
    t.disabled = true;
    try { const r = await fn(); if (okText) toast(typeof okText === "function" ? okText(r) : okText); }
    catch (err) { toast(err.message); }
    finally { t.disabled = false; refresh(); }
  };
  if (t.classList.contains("chip")) { sendChat(t.textContent); return; }
  if (t.id === "toggle") {
    run(() => api("api/agent", { body: { enabled: !state.data.agent_enabled } }));
  } else if (t.dataset.approve) {
    run(() => api(`api/drafts/${t.dataset.approve}/approve`, { method: "POST" }),
      (r) => r.status === "done" ? "Ссылка создана в ЮKassa и отправлена родителю" : `Статус: ${r.status}. ${r.error || ""}`);
  } else if (t.dataset.reject) {
    run(() => api(`api/drafts/${t.dataset.reject}/reject`, { method: "POST" }), "Отклонено");
  } else if (t.dataset.edit) {
    state.editing.add(t.dataset.edit); renderInbox(state.data);
  } else if (t.dataset.cancelEdit) {
    state.editing.delete(t.dataset.cancelEdit); renderInbox(state.data);
  } else if (t.dataset.save) {
    const id = t.dataset.save;
    run(async () => {
      const r = await api(`api/drafts/${id}/edit`, { body: {
        discount_percent: Number(document.querySelector(`[data-discount="${id}"]`).value),
        message: document.querySelector(`[data-message="${id}"]`).value,
      } });
      state.editing.delete(id);
      return r;
    }, (r) => `Сохранено, сумма ${rub(r.total)}`);
  } else if (t.dataset.check) {
    run(() => api(`api/operations/${encodeURIComponent(t.dataset.check)}/check`, { method: "POST" }),
      (r) => `ЮKassa: ${(STATUS[r.status] || [r.status])[0]}${r.applied ? ", учтено в CRM" : ""}`);
  } else if (t.dataset.action === "scan") {
    $("#toolbar-status").textContent = "Агент проходит по CRM…";
    run(() => api("api/scan", { method: "POST" }), (r) => `Обход завершен, новых предложений: ${r.drafts.length}`)
      .finally(() => { $("#toolbar-status").textContent = ""; });
  } else if (t.dataset.action === "watch") {
    run(() => api("api/watch", { method: "POST" }), (r) => `Проверено: ${r.checked}, учтено: ${r.applied}`);
  } else if (t.dataset.action === "reconcile") {
    run(() => api("api/reconcile", { method: "POST" }),
      (r) => `Сверка: платежей ${r.payments_seen}, расхождений ${r.status_fixed + r.applied_late}, потерянных ${r.orphans.length}`);
  }
});

$("#chat-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = $("#chat-input");
  const text = input.value;
  input.value = "";
  sendChat(text);
});

refresh();
setInterval(refresh, 10000);

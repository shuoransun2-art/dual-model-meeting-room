(() => {
  "use strict";

  const SESSION_TOKEN = document.body.dataset.roomToken || "";
  const STORAGE_LAST_MEETING = "dual_room_last_meeting_id";

  const state = {
    catalog: { gpt: null, gemini: null },
    meetings: [],
    currentMeeting: null,
    activeBusy: false,
    preview: null,
    quotedIds: [],
    isComposing: false,
    isNearBottom: true,
    expandedDetails: new Set(),
    sseMeeting: null,
    sseGlobal: null,
    lastMeetingSeq: 0,
    lastGlobalSeq: 0,
    seenSeqs: new Set(),
    liveTimers: new Map(), // message_id -> startEpochMs
  };

  // DOM refs
  const $ = (id) => document.getElementById(id);
  const elShell = $("app-shell");
  const elHistoryList = $("history-list");
  const elTitleInput = $("meeting-title-input");
  const elEmptyRoom = $("empty-room");
  const elMessagesList = $("messages-list");
  const elTimeline = $("timeline-scroll");
  const elScrollBottomBtn = $("btn-scroll-bottom");
  const elComposerInput = $("composer-input");
  const elBtnSend = $("btn-send");
  const elBtnStop = $("btn-stop-active");
  const elBtnInterrupt = $("btn-interrupt-reask");
  const elBtnPause = $("btn-pause-discussion");
  const elBtnResume = $("btn-resume-discussion");
  const elBtnResumeBanner = $("btn-resume-banner");
  const elPausedBanner = $("paused-banner");
  const elPausedBannerMsg = $("paused-banner-msg");
  const elComposerError = $("composer-error");
  const elQuoteStrip = $("quote-strip");
  const elAttachmentsStrip = $("attachments-strip");
  const elDispatchSummary = $("dispatch-summary");
  const elSharedNotice = $("shared-notice-bar");
  const elDropOverlay = $("drop-overlay");
  const elModalBackdrop = $("modal-backdrop");
  const elModalTitle = $("modal-title");
  const elModalBody = $("modal-body");

  // ---------------- Security-Safe API Helper ----------------

  async function apiFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set("X-Room-Token", SESSION_TOKEN);
    if (options.json !== undefined) {
      headers.set("Content-Type", "application/json");
      options.body = JSON.stringify(options.json);
      delete options.json;
    }
    const resp = await fetch(url, { ...options, headers });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  // ---------------- Safe HTML Escaping & Markdown Renderer ----------------

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderSafeMarkdown(text) {
    const src = String(text || "");
    if (!src.trim()) return "";

    // Extract fenced code blocks first so their contents stay untouched
    const codeBlocks = [];
    let working = src.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_m, _lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre><code>${escapeHtml(code)}</code></pre>`);
      return `\u0000CODEBLOCK_${idx}\u0000`;
    });

    const lines = working.split("\n");
    const htmlParts = [];
    let inUl = false;
    let inOl = false;

    const closeLists = () => {
      if (inUl) { htmlParts.push("</ul>"); inUl = false; }
      if (inOl) { htmlParts.push("</ol>"); inOl = false; }
    };

    const formatInline = (raw) => {
      let s = escapeHtml(raw);
      // Inline code
      s = s.replace(/`([^`]+)`/g, (_m, c) => `<code>${c}</code>`);
      // Bold
      s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      // Italic
      s = s.replace(/(^|[^*])\*([^*]+)\*(?!\*)/g, "$1<em>$2</em>");
      // Clickable material locators like [A1:L12], [A1:P2], [A1:S3], [A1:Sheet1!R5]
      s = s.replace(/\[(A\d+):([^\]]{1,40})\]/g, (_m, code, loc) =>
        `<button type="button" class="quote-jump-btn source-loc-btn" data-att-code="${code}" data-locator="${loc}">[${code}:${loc}]</button>`
      );
      return s;
    };

    for (const line of lines) {
      const cbMatch = line.match(/^\u0000CODEBLOCK_(\d+)\u0000$/);
      if (cbMatch) {
        closeLists();
        htmlParts.push(codeBlocks[Number(cbMatch[1])] || "");
        continue;
      }
      const trimmed = line.trim();
      if (!trimmed) {
        closeLists();
        continue;
      }
      const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        closeLists();
        const level = Math.min(4, Math.max(2, hMatch[1].length + 1));
        htmlParts.push(`<h${level}>${formatInline(hMatch[2])}</h${level}>`);
        continue;
      }
      if (trimmed.startsWith("> ")) {
        closeLists();
        htmlParts.push(`<blockquote>${formatInline(trimmed.slice(2))}</blockquote>`);
        continue;
      }
      const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
      if (ulMatch) {
        if (inOl) { htmlParts.push("</ol>"); inOl = false; }
        if (!inUl) { htmlParts.push("<ul>"); inUl = true; }
        htmlParts.push(`<li>${formatInline(ulMatch[1])}</li>`);
        continue;
      }
      const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
      if (olMatch) {
        if (inUl) { htmlParts.push("</ul>"); inUl = false; }
        if (!inOl) { htmlParts.push("<ol>"); inOl = true; }
        htmlParts.push(`<li>${formatInline(olMatch[1])}</li>`);
        continue;
      }
      closeLists();
      htmlParts.push(`<p>${formatInline(line)}</p>`);
    }
    closeLists();
    return htmlParts.join("");
  }

  function formatBytes(n) {
    const b = Number(n || 0);
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KiB`;
    return `${(b / (1024 * 1024)).toFixed(1)} MiB`;
  }

  function formatTime(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch {
      return "";
    }
  }

  function formatMs(ms) {
    if (ms === null || ms === undefined) return "—";
    if (ms < 1000) return `${ms} ms`;
    return `${(ms / 1000).toFixed(2)} s`;
  }

  // ---------------- Sidebar & Responsive Collapse ----------------

  function applyNarrowDefault() {
    if (window.innerWidth <= 900) {
      elShell.classList.add("sidebar-collapsed");
    }
  }

  function renderHistoryList() {
    elHistoryList.innerHTML = "";
    const curId = state.currentMeeting ? state.currentMeeting.id : null;
    if (!state.meetings.length) {
      const empty = document.createElement("div");
      empty.className = "history-item-meta";
      empty.style.padding = "10px";
      empty.textContent = "暂无历史会议";
      elHistoryList.appendChild(empty);
      return;
    }
    for (const item of state.meetings) {
      const row = document.createElement("div");
      row.className = `history-item${item.id === curId ? " active" : ""}`;
      row.setAttribute("role", "listitem");

      const body = document.createElement("div");
      body.className = "history-item-body";
      body.innerHTML = `
        <div class="history-item-title">${escapeHtml(item.title || "新会议")}</div>
        <div class="history-item-meta">${item.message_count || 0} 条发言 · ${formatTime(item.updated_at)}</div>
      `;
      row.addEventListener("click", () => selectMeeting(item.id));

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "history-del-btn";
      delBtn.title = "删除该会议";
      delBtn.textContent = "×";
      delBtn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        if (!confirm(`确定删除会议「${item.title || "新会议"}」吗？`)) return;
        await apiFetch(`/api/meetings/${item.id}`, { method: "DELETE" });
        state.meetings = state.meetings.filter((m) => m.id !== item.id);
        if (state.currentMeeting && state.currentMeeting.id === item.id) {
          if (state.meetings.length) {
            await selectMeeting(state.meetings[0].id);
          } else {
            await createNewMeeting();
          }
        } else {
          renderHistoryList();
        }
      });

      row.append(body, delBtn);
      elHistoryList.appendChild(row);
    }
  }

  // ---------------- Top Bar Model Selectors ----------------

  function renderModelSelectors() {
    for (const provider of ["gpt", "gemini"]) {
      const cat = state.catalog[provider] || { status: "unverified", status_label: "待验证", models: [] };
      const sel = (state.currentMeeting && state.currentMeeting.selected_models && state.currentMeeting.selected_models[provider]) || {};
      const labelEl = $(`label-${provider}-model`);
      const dotEl = $(`dot-${provider}-status`);
      const popEl = $(`popover-${provider}`);

      const models = cat.models || [];
      const found = models.find((m) => m.model_id === sel.model_id);
      const isDeprecated = Boolean(sel.model_id && cat.last_verified_at && models.length && !found);

      let pillText = sel.display_name || sel.model_id || (cat.refreshing ? "正在发现…" : "未选择");
      if (provider === "gpt" && sel.reasoning_effort) {
        pillText += ` · ${sel.reasoning_effort}`;
      }
      if (isDeprecated) {
        pillText += "（已下架）";
      }
      labelEl.textContent = pillText;

      dotEl.className = "status-dot " + (
        isDeprecated || cat.status === "missing_binary" || cat.error_code === "NOT_LOGGED_IN" || cat.error_code === "NO_PERMISSION"
          ? "dot-crimson"
          : (cat.status === "ready" || cat.status === "cached" ? "dot-slate" : "dot-amber")
      );
      dotEl.title = isDeprecated ? "所选型号已下架，请重选" : (cat.status_label || "");

      // Render popover contents
      const parts = [];
      parts.push(`
        <div class="popover-head">
          <div class="popover-status">
            <strong>${provider === "gpt" ? "GPT (Codex)" : "Gemini (Antigravity)"}</strong><br>
            <span>状态：${escapeHtml(cat.status_label || "待验证")}${cat.refreshing ? " · 刷新中…" : ""}</span>
          </div>
          <button type="button" class="subtle-btn btn-refresh-cat" data-provider="${provider}" ${cat.refreshing ? "disabled" : ""}>刷新目录</button>
        </div>
      `);

      if (isDeprecated) {
        parts.push(`<div class="popover-error">当前已选型号 <code>${escapeHtml(sel.model_id)}</code> 已不在可用目录中，系统不会自动替换，请手动重选。</div>`);
      }
      if (cat.error_message) {
        const cls = cat.models && cat.models.length ? "popover-warn" : "popover-error";
        parts.push(`<div class="${cls}">${escapeHtml(cat.error_message)}</div>`);
      }

      if (!models.length) {
        parts.push(`<div class="popover-status" style="padding:8px 0;">暂无可选模型，请点击上方「刷新目录」或检查本机官方 CLI 登录状态。</div>`);
      } else {
        for (const m of models) {
          const isSel = m.model_id === sel.model_id;
          const mods = (m.input_modalities || ["unknown"]).map((x) => ({
            text: "文本", image: "图像", audio: "音频", unknown: "能力未知",
          }[x] || x)).join(" / ");
          parts.push(`
            <button type="button" class="model-opt ${isSel ? `selected-${provider}` : ""}" data-provider="${provider}" data-model-id="${escapeHtml(m.model_id)}" data-display-name="${escapeHtml(m.display_name)}" data-default-effort="${escapeHtml(m.default_reasoning_effort || "")}">
              <div class="model-opt-name">
                <span>${escapeHtml(m.display_name)}</span>
                ${isSel ? `<span class="msg-badge badge-${provider}">已选</span>` : ""}
              </div>
              <div class="model-opt-id">${escapeHtml(m.model_id)}</div>
              <div class="model-opt-caps">输入能力：${escapeHtml(mods)}</div>
            </button>
          `);
        }
      }

      // Reasoning effort selector for GPT if selected model declares supported efforts
      if (provider === "gpt" && found && Array.isArray(found.supported_reasoning_efforts) && found.supported_reasoning_efforts.length) {
        const curEff = sel.reasoning_effort || found.default_reasoning_effort || "";
        parts.push(`
          <div class="effort-row">
            <div class="effort-label">推理档位（仅影响下一轮，不自动降档）</div>
            <div class="effort-chips">
              ${found.supported_reasoning_efforts.map((eff) => `
                <button type="button" class="effort-chip ${eff === curEff ? "active" : ""}" data-effort="${escapeHtml(eff)}">${escapeHtml(eff)}</button>
              `).join("")}
            </div>
          </div>
        `);
      }

      popEl.innerHTML = parts.join("");

      popEl.querySelectorAll(".btn-refresh-cat").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          await apiFetch("/api/catalog/refresh", { method: "POST", json: { provider, sync: false } });
        });
      });

      popEl.querySelectorAll(".model-opt").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          if (!state.currentMeeting) return;
          const mid = btn.dataset.modelId;
          const dname = btn.dataset.displayName;
          const defEff = btn.dataset.defaultEffort || null;
          const patch = {
            selected_models: {
              [provider]: {
                model_id: mid,
                display_name: dname,
                reasoning_effort: provider === "gpt" ? (defEff || null) : null,
              },
            },
          };
          const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}`, { method: "PATCH", json: patch });
          state.currentMeeting = res.meeting;
          state.preview = res.preview;
          renderModelSelectors();
          renderDispatchMeta();
          if (provider !== "gpt") popEl.hidden = true;
        });
      });

      popEl.querySelectorAll(".effort-chip").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          if (!state.currentMeeting) return;
          const eff = btn.dataset.effort;
          const curSel = (state.currentMeeting.selected_models && state.currentMeeting.selected_models.gpt) || {};
          const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}`, {
            method: "PATCH",
            json: { selected_models: { gpt: { ...curSel, reasoning_effort: eff } } },
          });
          state.currentMeeting = res.meeting;
          state.preview = res.preview;
          renderModelSelectors();
          renderDispatchMeta();
        });
      });
    }
  }

  function closeAllPopovers() {
    $("popover-gpt").hidden = true;
    $("popover-gemini").hidden = true;
    $("btn-picker-gpt").setAttribute("aria-expanded", "false");
    $("btn-picker-gemini").setAttribute("aria-expanded", "false");
  }

  // ---------------- Timeline Rendering ----------------

  function roleLabel(msg) {
    if (msg.sender === "user") return msg.role_tag === "interjection" ? "插话" : "提问";
    if (msg.sender === "system") return "会议提示";
    const map = {
      independent: "独立回答",
      peer_review: "互评",
      direct_reply: "点名回应",
    };
    return map[msg.role_tag] || "回答";
  }

  function statusBadge(msg) {
    if (msg.sender === "user" || msg.sender === "system") return "";
    const st = msg.status;
    if (st === "completed") return `<span class="msg-badge badge-slate">已完成</span>`;
    if (st === "stopped") return `<span class="msg-badge badge-amber">${msg.partial_preserved ? "已停止 · 保留片段" : "已停止"}</span>`;
    if (st === "failed") return `<span class="msg-badge badge-crimson">调用失败</span>`;
    const labels = {
      queued: "排队中",
      preparing: "准备附件",
      waiting_first_chunk: "等待首段",
      streaming: "生成中",
    };
    return `<span class="msg-badge badge-amber">${labels[st] || st}</span>`;
  }

  function buildMessageNode(msg, allMessagesById) {
    const art = document.createElement("article");
    art.className = `msg-entry sender-${msg.sender} role-${msg.role_tag || "normal"}`;
    art.id = `msg-node-${msg.id}`;
    art.dataset.messageId = msg.id;

    if (msg.sender === "system") {
      art.textContent = msg.content || "";
      return art;
    }

    const speaker = msg.sender === "user" ? "我" : (msg.sender === "gpt" ? "GPT" : "Gemini");
    const cd = msg.call_details || {};
    const modelLabel = cd.requested_display_name || cd.requested_model_id || "";
    const isActive = ["queued", "preparing", "waiting_first_chunk", "streaming"].includes(msg.status);

    if (isActive && !state.liveTimers.has(msg.id)) {
      const startMs = msg.created_at ? Date.parse(msg.created_at) : Date.now();
      state.liveTimers.set(msg.id, Number.isFinite(startMs) ? startMs : Date.now());
    } else if (!isActive) {
      state.liveTimers.delete(msg.id);
    }

    // Quote jump buttons
    let quoteLinksHtml = "";
    if (Array.isArray(msg.quoted_message_ids) && msg.quoted_message_ids.length) {
      const btns = msg.quoted_message_ids.map((qid) => {
        const target = allMessagesById.get(qid);
        const targetWho = target ? (target.sender === "gpt" ? "GPT" : (target.sender === "gemini" ? "Gemini" : "我")) : "原消息";
        const targetRole = target ? roleLabel(target) : "";
        return `<button type="button" class="quote-jump-btn jump-msg-btn" data-jump-id="${escapeHtml(qid)}">引用 ${escapeHtml(targetWho)}${targetRole ? "·" + escapeHtml(targetRole) : ""} ↗</button>`;
      }).join("");
      quoteLinksHtml = `<div class="msg-quote-links">${btns}</div>`;
    }

    // Unseen interjection banner
    let unseenHtml = "";
    if (Array.isArray(msg.unseen_interjection_ids) && msg.unseen_interjection_ids.length) {
      unseenHtml = `<div class="msg-unseen-banner">此回复属于第 ${msg.round_index} 轮，未看到后续插话（${msg.unseen_interjection_ids.length} 条）。</div>`;
    }

    // Active progress line
    let progressHtml = "";
    if (isActive) {
      const elapsed = Math.max(0, (Date.now() - (state.liveTimers.get(msg.id) || Date.now())) / 1000).toFixed(1);
      progressHtml = `
        <div class="msg-progress-line" data-progress-for="${msg.id}">
          <span class="pulse-dot"></span>
          <span class="progress-text">${escapeHtml(msg.progress_note || "处理中…")}</span>
          <span class="progress-timer" data-timer-for="${msg.id}">· ${elapsed}s</span>
        </div>
      `;
    } else if (msg.sender === "user" && msg.progress_note) {
      progressHtml = `<div class="msg-unseen-banner">${escapeHtml(msg.progress_note)}</div>`;
    }

    // Body
    const bodyHtml = `<div class="msg-body" data-body-for="${msg.id}">${renderSafeMarkdown(msg.content || "")}</div>`;

    // Error box
    let errHtml = "";
    if (msg.status === "failed" && cd.error_message) {
      errHtml = `<div class="msg-error-box"><strong>${escapeHtml(cd.error_code || "ERROR")}</strong>：${escapeHtml(cd.error_message)}</div>`;
    } else if (msg.status === "stopped" && msg.partial_preserved) {
      errHtml = `<div class="msg-unseen-banner">已停止生成，上方仅保留已显示片段，不作为完整结论。</div>`;
    }

    // Footer actions
    const actions = [];
    if ((msg.content || "").trim()) {
      actions.push(`<button type="button" class="msg-action-btn act-copy" data-mid="${msg.id}">复制</button>`);
      actions.push(`<button type="button" class="msg-action-btn act-quote" data-mid="${msg.id}">引用</button>`);
    }
    if ((msg.sender === "gpt" || msg.sender === "gemini") && msg.status === "completed") {
      const peer = msg.sender === "gpt" ? "Gemini" : "GPT";
      actions.push(`<button type="button" class="msg-action-btn act-ask-peer" data-mid="${msg.id}">请 ${peer} 回应</button>`);
    }
    if (isActive && (msg.sender === "gpt" || msg.sender === "gemini")) {
      actions.push(`<button type="button" class="msg-action-btn stop-btn act-stop-one" data-mid="${msg.id}">停止此条</button>`);
    }
    if ((msg.status === "failed" || msg.status === "stopped") && (msg.sender === "gpt" || msg.sender === "gemini")) {
      actions.push(`<button type="button" class="msg-action-btn retry-btn act-retry" data-mid="${msg.id}">仅重试此方</button>`);
    }
    if (msg.sender === "gpt" || msg.sender === "gemini") {
      const isOpen = state.expandedDetails.has(msg.id);
      actions.push(`<button type="button" class="msg-action-btn act-details" data-mid="${msg.id}">${isOpen ? "收起调用详情" : "调用详情"}</button>`);
    }

    const timingSummary = (msg.sender !== "user" && cd.elapsed_ms != null)
      ? `<span class="msg-time">首段 ${formatMs(cd.first_chunk_ms)} · 总计 ${formatMs(cd.elapsed_ms)}</span>`
      : `<span class="msg-time">${formatTime(msg.created_at)}</span>`;

    const detailsHtml = (msg.sender === "gpt" || msg.sender === "gemini") && state.expandedDetails.has(msg.id)
      ? renderCallDetailsHtml(msg)
      : "";

    art.innerHTML = `
      <div class="msg-head">
        <div class="msg-identity">
          <span class="msg-speaker">${speaker}</span>
          <span class="msg-badge ${msg.sender === "gpt" ? "badge-gpt" : (msg.sender === "gemini" ? "badge-gemini" : "")}">第 ${msg.round_index || 1} 轮 · ${roleLabel(msg)}</span>
          ${modelLabel ? `<span class="msg-badge">${escapeHtml(modelLabel)}${cd.reasoning_effort ? " · " + escapeHtml(cd.reasoning_effort) : ""}</span>` : ""}
          ${cd.degraded_from ? `<span class="msg-badge badge-amber">已降级: ${escapeHtml(cd.channel)}</span>` : ""}
          ${statusBadge(msg)}
        </div>
        ${timingSummary}
      </div>
      ${quoteLinksHtml}
      ${unseenHtml}
      ${progressHtml}
      ${bodyHtml}
      ${errHtml}
      <div class="msg-footer">
        <div class="msg-actions">${actions.join("")}</div>
        <span class="msg-time">材料版本 v${msg.material_version || 0}</span>
      </div>
      ${detailsHtml}
    `;

    bindMessageActions(art, msg);
    return art;
  }

  function renderCallDetailsHtml(msg) {
    const cd = msg.call_details || {};
    const returned = cd.returned_model_id ? escapeHtml(cd.returned_model_id) : "<em>未返回</em>";
    const scopeList = Array.isArray(cd.material_scope) && cd.material_scope.length
      ? cd.material_scope.map((s) => `${s.code} ${s.filename}（${s.scope}）`).join("；")
      : "无附件（纯文字）";
    const cb = cd.context_budget || {};
    const budgetText = cb.truncated
      ? `原文保留 ${cb.included_verbatim_count} 条，较早摘要 ${cb.summarized_count} 条（${(cb.omitted_ranges || []).join("；")}）`
      : `完整保留全部 ${cb.total_prior_messages || 0} 条前置历史`;
    const receiptPreview = escapeHtml(JSON.stringify(cd.redacted_receipt || {}, null, 2));

    return `
      <div class="call-details-box">
        <div class="call-details-grid">
          <div class="cd-item"><strong>通道：</strong>${escapeHtml(cd.channel || "—")}${cd.degraded_from ? `（由 ${escapeHtml(cd.degraded_from)} 降级）` : ""}</div>
          <div class="cd-item"><strong>请求模型 ID：</strong><code>${escapeHtml(cd.requested_model_id || "—")}</code></div>
          <div class="cd-item"><strong>客户端返回模型 ID：</strong>${returned}</div>
          <div class="cd-item"><strong>推理档位：</strong>${escapeHtml(cd.reasoning_effort || "默认/不适用")}</div>
          <div class="cd-item"><strong>会话标识：</strong><code>${escapeHtml(cd.session_id || "—")}</code></div>
          <div class="cd-item"><strong>请求标识：</strong><code>${escapeHtml(cd.request_id || "—")}</code></div>
          <div class="cd-item"><strong>开始时间：</strong>${escapeHtml(cd.started_at || "—")}</div>
          <div class="cd-item"><strong>耗时：</strong>首段 ${formatMs(cd.first_chunk_ms)} / 总计 ${formatMs(cd.elapsed_ms)}</div>
          <div class="cd-item"><strong>状态：</strong>${escapeHtml(cd.status || msg.status)}${cd.error_code ? ` (${escapeHtml(cd.error_code)})` : ""}</div>
          <div class="cd-item"><strong>材料范围：</strong>${escapeHtml(scopeList)}</div>
          <div class="cd-item"><strong>上下文预算：</strong>${escapeHtml(budgetText)}</div>
        </div>
        <div>
          <button type="button" class="link-btn act-load-full-receipt" data-receipt-id="${escapeHtml(cd.receipt_ref || "")}">查看完整脱敏回执与发送摘要</button>
        </div>
        <pre class="cd-receipt-pre">${receiptPreview}</pre>
      </div>
    `;
  }

  function bindMessageActions(art, msg) {
    art.querySelectorAll(".jump-msg-btn").forEach((btn) => {
      btn.addEventListener("click", () => jumpToMessage(btn.dataset.jumpId));
    });
    art.querySelectorAll(".source-loc-btn").forEach((btn) => {
      btn.addEventListener("click", () => openSourceLocatorModal(btn.dataset.attCode, btn.dataset.locator));
    });
    const copyBtn = art.querySelector(".act-copy");
    if (copyBtn) {
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(msg.content || "");
          copyBtn.textContent = "已复制";
          setTimeout(() => { copyBtn.textContent = "复制"; }, 1200);
        } catch {
          showComposerError("无法访问剪贴板，请手动选中复制。");
        }
      });
    }
    const quoteBtn = art.querySelector(".act-quote");
    if (quoteBtn) {
      quoteBtn.addEventListener("click", () => {
        if (!state.quotedIds.includes(msg.id)) {
          state.quotedIds.push(msg.id);
          renderQuoteStrip();
        }
        elComposerInput.focus();
      });
    }
    const askPeerBtn = art.querySelector(".act-ask-peer");
    if (askPeerBtn) {
      askPeerBtn.addEventListener("click", async () => {
        try {
          await apiFetch(`/api/meetings/${state.currentMeeting.id}/messages/${msg.id}/ask-peer`, { method: "POST" });
        } catch (e) {
          showComposerError(e.message);
        }
      });
    }
    const stopOneBtn = art.querySelector(".act-stop-one");
    if (stopOneBtn) {
      stopOneBtn.addEventListener("click", async () => {
        await apiFetch(`/api/meetings/${state.currentMeeting.id}/stop`, { method: "POST", json: { message_id: msg.id } });
      });
    }
    const retryBtn = art.querySelector(".act-retry");
    if (retryBtn) {
      retryBtn.addEventListener("click", async () => {
        try {
          await apiFetch(`/api/meetings/${state.currentMeeting.id}/messages/${msg.id}/retry`, { method: "POST" });
        } catch (e) {
          showComposerError(e.message);
        }
      });
    }
    const detBtn = art.querySelector(".act-details");
    if (detBtn) {
      detBtn.addEventListener("click", () => {
        if (state.expandedDetails.has(msg.id)) state.expandedDetails.delete(msg.id);
        else state.expandedDetails.add(msg.id);
        renderTimeline();
      });
    }
    const fullRecBtn = art.querySelector(".act-load-full-receipt");
    if (fullRecBtn) {
      fullRecBtn.addEventListener("click", async () => {
        const rid = fullRecBtn.dataset.receiptId;
        if (!rid || !state.currentMeeting) return;
        try {
          const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}/receipts/${rid}`);
          openModal("脱敏调用回执与依据核对", `<pre>${escapeHtml(JSON.stringify(res.receipt, null, 2))}</pre>`);
        } catch (e) {
          showComposerError(e.message);
        }
      });
    }
  }

  function jumpToMessage(msgId) {
    const node = document.getElementById(`msg-node-${msgId}`);
    if (!node) return;
    node.scrollIntoView({ behavior: "smooth", block: "center" });
    node.classList.add("highlight-jump");
    setTimeout(() => node.classList.remove("highlight-jump"), 1600);
  }

  function renderTimeline() {
    const mtg = state.currentMeeting;
    const msgs = (mtg && mtg.messages) || [];
    elEmptyRoom.hidden = msgs.length > 0;
    elMessagesList.innerHTML = "";

    const byId = new Map(msgs.map((m) => [m.id, m]));
    for (const msg of msgs) {
      elMessagesList.appendChild(buildMessageNode(msg, byId));
    }

    // Add manual "继续互评一轮" button after the latest completed round if both sides have valid replies
    if (mtg && msgs.length && !isAnyMessageActive()) {
      const rounds = mtg.rounds || [];
      const lastRound = rounds[rounds.length - 1];
      if (lastRound) {
        const rMsgs = msgs.filter((m) => m.round_id === lastRound.round_id && m.status === "completed");
        const hasGpt = rMsgs.some((m) => m.sender === "gpt");
        const hasGem = rMsgs.some((m) => m.sender === "gemini");
        if (hasGpt && hasGem) {
          const bar = document.createElement("div");
          bar.className = "round-continue-bar";
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "btn-continue-review";
          btn.textContent = "继续互评一轮（手动）";
          btn.addEventListener("click", async () => {
            try {
              await apiFetch(`/api/meetings/${mtg.id}/rounds/${lastRound.round_id}/review`, { method: "POST" });
            } catch (e) {
              showComposerError(e.message);
            }
          });
          bar.appendChild(btn);
          elMessagesList.appendChild(bar);
        }
      }
    }

    updateActiveComposerControls();
    if (state.isNearBottom) {
      elTimeline.scrollTop = elTimeline.scrollHeight;
    }
  }

  function isAnyMessageActive() {
    const msgs = (state.currentMeeting && state.currentMeeting.messages) || [];
    return msgs.some((m) => ["queued", "preparing", "waiting_first_chunk", "streaming"].includes(m.status));
  }

  function updateActiveComposerControls() {
    const mtg = state.currentMeeting;
    const busy = isAnyMessageActive() || state.activeBusy;
    const paused = Boolean(mtg && mtg.discussion_paused);
    const hasHeld = Boolean(mtg && mtg.paused_continuation);

    elBtnStop.hidden = !busy;
    elBtnInterrupt.hidden = !busy;
    elBtnSend.textContent = busy ? "发送插话" : "发送";
    elBtnSend.title = busy ? "立即发送插话：暂停旧轮待发互评，下一轮优先回应新问题" : "发送消息 (Enter)";

    elBtnPause.hidden = paused;
    elBtnResume.hidden = !paused;
    elPausedBanner.hidden = !paused;

    if (paused) {
      if (busy) {
        elPausedBannerMsg.textContent = "已暂停下一轮：当前正在生成的回复会继续写完，结束后不再自动开始下一轮讨论。";
      } else if (hasHeld) {
        elPausedBannerMsg.textContent = "讨论已暂停：双方本轮回答均已写完，等你慢慢看完。点「恢复讨论」一键接续互评。";
      } else {
        elPausedBannerMsg.textContent = "讨论已暂停：暂不自动开始新轮次。看完后点「恢复讨论」即可一键接续之前的讨论。";
      }
    }
  }

  // ---------------- Attachments & Quote Strips ----------------

  function renderQuoteStrip() {
    const mtg = state.currentMeeting;
    const msgs = (mtg && mtg.messages) || [];
    const byId = new Map(msgs.map((m) => [m.id, m]));
    state.quotedIds = state.quotedIds.filter((id) => byId.has(id));

    elQuoteStrip.hidden = state.quotedIds.length === 0;
    elQuoteStrip.innerHTML = "";
    for (const qid of state.quotedIds) {
      const m = byId.get(qid);
      const who = m.sender === "gpt" ? "GPT" : (m.sender === "gemini" ? "Gemini" : "我");
      const snippet = (m.content || "").replace(/\s+/g, " ").slice(0, 36);
      const chip = document.createElement("span");
      chip.className = "quote-chip";
      chip.innerHTML = `<span>引用 ${who}：${escapeHtml(snippet)}…</span><button type="button" aria-label="取消引用">×</button>`;
      chip.querySelector("button").addEventListener("click", () => {
        state.quotedIds = state.quotedIds.filter((x) => x !== qid);
        renderQuoteStrip();
      });
      elQuoteStrip.appendChild(chip);
    }
  }

  function renderAttachmentsStrip() {
    const mtg = state.currentMeeting;
    const atts = (mtg && mtg.attachments) || [];
    elAttachmentsStrip.hidden = atts.length === 0;
    elAttachmentsStrip.innerHTML = "";

    atts.forEach((att, idx) => {
      const code = `A${idx + 1}`;
      const chip = document.createElement("div");
      chip.className = `att-chip${att.status === "failed" ? " att-failed" : ""}`;

      let thumbHtml = "";
      if (att.kind === "image" && att.status === "ready") {
        const imgUrl = `/api/meetings/${mtg.id}/attachments/${att.id}/raw?token=${encodeURIComponent(SESSION_TOKEN)}`;
        thumbHtml = `<img class="att-thumb" src="${imgUrl}" alt="${escapeHtml(att.filename)}">`;
      }

      let statusText = "";
      if (att.status === "parsing") {
        statusText = `解析中 ${att.progress || 0}% · ${(att.summary && att.summary.stage) || ""}`;
      } else if (att.status === "ready") {
        statusText = `本机已就绪（待发送）· ${formatBytes(att.size_bytes)}${att.reused_cache ? " · 复用指纹" : ""}`;
      } else if (att.status === "cancelled") {
        statusText = "解析已取消";
      } else {
        statusText = att.error || "解析失败";
      }

      const rangeHtml = (att.status === "ready" && ["csv", "tsv", "pdf", "text", "docx", "xlsx"].includes(att.kind))
        ? `<input type="text" class="att-range-input" placeholder="范围如 1-50" value="${escapeHtml(att.range_override || "")}" title="可选指定行/页/工作表范围">`
        : "";

      const scannedPages = (att.summary && att.summary.scanned_pages) || [];
      const pdfImgBtnHtml = (att.kind === "pdf" && att.status === "ready" && scannedPages.length)
        ? `<button type="button" class="link-btn btn-pdf-img" title="将扫描页转为图片送入视觉通道">${(att.pdf_render_pages && att.pdf_render_pages.length) ? `已选转页图(${att.pdf_render_pages.join(",")})` : `转页图(${scannedPages.slice(0, 3).join(",")})`}</button>`
        : "";

      const cancelBtnHtml = att.status === "parsing"
        ? `<button type="button" class="link-btn btn-cancel-att">取消解析</button>`
        : "";

      const inspectBtnHtml = (att.status === "ready" && att.kind !== "image")
        ? `<button type="button" class="link-btn btn-inspect-att">查看原文</button>`
        : "";

      chip.innerHTML = `
        ${thumbHtml}
        <div class="att-meta">
          <div class="att-name" title="${escapeHtml(att.filename)}">[${code}] ${escapeHtml(att.filename)}</div>
          <div class="att-sub">${escapeHtml(statusText)}</div>
          ${att.status === "parsing" ? `<div class="att-progress-bar"><div class="att-progress-fill" style="width:${att.progress || 5}%"></div></div>` : ""}
        </div>
        ${rangeHtml}
        ${pdfImgBtnHtml}
        ${inspectBtnHtml}
        ${cancelBtnHtml}
        <button type="button" class="icon-btn btn-del-att" title="移除附件" aria-label="移除附件">×</button>
      `;

      const rangeEl = chip.querySelector(".att-range-input");
      if (rangeEl) {
        rangeEl.addEventListener("change", async () => {
          await apiFetch(`/api/meetings/${mtg.id}/attachments/${att.id}`, {
            method: "PATCH",
            json: { range_override: rangeEl.value.trim() || null },
          });
          att.range_override = rangeEl.value.trim() || null;
        });
      }
      const pdfBtn = chip.querySelector(".btn-pdf-img");
      if (pdfBtn) {
        pdfBtn.addEventListener("click", async () => {
          const nextPages = (att.pdf_render_pages && att.pdf_render_pages.length) ? [] : scannedPages.slice(0, 3);
          const res = await apiFetch(`/api/meetings/${mtg.id}/attachments/${att.id}`, {
            method: "PATCH",
            json: { pdf_render_pages: nextPages },
          });
          att.pdf_render_pages = res.attachment.pdf_render_pages;
          renderAttachmentsStrip();
        });
      }
      const cancelBtn = chip.querySelector(".btn-cancel-att");
      if (cancelBtn) {
        cancelBtn.addEventListener("click", async () => {
          await apiFetch(`/api/meetings/${mtg.id}/attachments/${att.id}/cancel`, { method: "POST" });
        });
      }
      const inspectBtn = chip.querySelector(".btn-inspect-att");
      if (inspectBtn) {
        inspectBtn.addEventListener("click", () => openSourceLocatorModal(code, ""));
      }
      chip.querySelector(".btn-del-att").addEventListener("click", async () => {
        await apiFetch(`/api/meetings/${mtg.id}/attachments/${att.id}`, { method: "DELETE" });
        mtg.attachments = mtg.attachments.filter((a) => a.id !== att.id);
        renderAttachmentsStrip();
        refreshPreview();
      });

      elAttachmentsStrip.appendChild(chip);
    });
  }

  function renderDispatchMeta() {
    const mtg = state.currentMeeting;
    const mode = (mtg && mtg.mode) || "discuss";
    document.querySelectorAll(".mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === mode);
    });
    const summaryMap = {
      discuss: "发给 GPT 与 Gemini · 并行独立首答，到齐后自动互评 1 次即停",
      quick: "发给 GPT 与 Gemini · 各快速独立作答 1 次（不自动互评）",
      only_gpt: "仅发给 GPT · 本次不调用 Gemini",
      only_gemini: "仅发给 Gemini · 本次不调用 GPT",
    };
    elDispatchSummary.textContent = summaryMap[mode] || summaryMap.discuss;

    const note = state.preview && state.preview.newly_shared_note;
    if (note) {
      elSharedNotice.textContent = note;
      elSharedNotice.hidden = false;
    } else {
      elSharedNotice.hidden = true;
    }
  }

  async function refreshPreview() {
    if (!state.currentMeeting) return;
    try {
      const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}/preview?mode=${encodeURIComponent(state.currentMeeting.mode || "discuss")}`);
      state.preview = res.preview;
      renderDispatchMeta();
    } catch {
      // ignore transient preview errors
    }
  }

  // ---------------- Modals ----------------

  function openModal(title, htmlContent) {
    elModalTitle.textContent = title;
    elModalBody.innerHTML = htmlContent;
    elModalBackdrop.hidden = false;
  }

  function closeModal() {
    elModalBackdrop.hidden = true;
  }

  async function openSourceLocatorModal(attCode, locator) {
    const mtg = state.currentMeeting;
    if (!mtg) return;
    const idx = Number(String(attCode || "A1").replace(/^A/i, "")) - 1;
    const att = (mtg.attachments || [])[idx];
    if (!att) {
      showComposerError(`未找到对应附件 ${attCode}`);
      return;
    }
    try {
      const res = await apiFetch(`/api/meetings/${mtg.id}/attachments/${att.id}/source?locator=${encodeURIComponent(locator || "")}`);
      let body = `<p><strong>文件：</strong>${escapeHtml(res.filename)} · <strong>定位：</strong>${escapeHtml(res.locator || "开头")}</p>`;
      if (Array.isArray(res.lines)) {
        body += `<pre>${res.lines.map((l) => `L${l.line}: ${escapeHtml(l.text)}`).join("\n")}</pre>`;
      } else if (res.page) {
        body += `<p>页类型：${escapeHtml(res.page.page_type || "")}</p><pre>${escapeHtml(res.page.text || "（无纯文本）")}</pre>`;
      } else if (Array.isArray(res.blocks)) {
        body += `<pre>${res.blocks.map((b) => `[S${b.index}|${escapeHtml(b.section)}] ${escapeHtml(b.text)}`).join("\n\n")}</pre>`;
      } else {
        body += `<pre>${escapeHtml(JSON.stringify(res, null, 2))}</pre>`;
      }
      openModal(`回看原文 · [${attCode}] ${att.filename}`, body);
    } catch (e) {
      showComposerError(e.message);
    }
  }

  async function openPreSendPreviewModal() {
    if (!state.currentMeeting) return;
    const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}/preview?mode=${encodeURIComponent(state.currentMeeting.mode || "discuss")}`);
    const p = res.preview;
    const targetsLabel = p.targets.map((t) => {
      const mc = (p.model_checks && p.model_checks[t]) || {};
      return `${t.toUpperCase()}：${mc.display_name || mc.model_id || "未选"}${mc.reasoning_effort ? " (" + mc.reasoning_effort + ")" : ""}${mc.deprecated ? " [已下架]" : ""}`;
    }).join("<br>");
    const attsHtml = p.ready_attachments.length
      ? `<ul>${p.ready_attachments.map((a, i) => `<li><strong>[A${i + 1}] ${escapeHtml(a.filename)}</strong>（${formatBytes(a.size_bytes)}）· ${escapeHtml(a.description || "")}${a.range_override ? ` · 指定范围：${escapeHtml(a.range_override)}` : ""}</li>`).join("")}</ul>`
      : "<p>当前无已就绪附件（仅发送文本与历史）。</p>";
    openModal("发送前材料与流向核对", `
      <p><strong>本次接收方：</strong><br>${targetsLabel}</p>
      <p><strong>自动互评：</strong>${p.auto_peer_review ? "开启（双首答到齐后自动互评 1 次即停）" : "关闭"}</p>
      ${p.newly_shared_note ? `<div class="popover-warn">${escapeHtml(p.newly_shared_note)}</div>` : ""}
      <p><strong>本机已就绪附件：</strong></p>
      ${attsHtml}
      <div class="popover-status" style="margin-top:10px;">${escapeHtml(p.external_service_notice)}</div>
    `);
  }

  // ---------------- Upload Handling (Chunked Streaming) ----------------

  async function uploadFiles(fileList) {
    if (!state.currentMeeting || !fileList || !fileList.length) return;
    clearComposerError();
    const mtgId = state.currentMeeting.id;

    for (const file of Array.from(fileList)) {
      try {
        const resp = await fetch(`/api/meetings/${mtgId}/attachments`, {
          method: "POST",
          headers: {
            "X-Room-Token": SESSION_TOKEN,
            "X-Filename": encodeURIComponent(file.name || `screenshot_${Date.now()}.png`),
            "Content-Type": file.type || "application/octet-stream",
          },
          body: file,
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.error || "上传失败");
        if (data.attachment && state.currentMeeting && state.currentMeeting.id === mtgId) {
          const exists = state.currentMeeting.attachments.some((a) => a.id === data.attachment.id);
          if (!exists) state.currentMeeting.attachments.push(data.attachment);
          renderAttachmentsStrip();
          refreshPreview();
        }
      } catch (e) {
        showComposerError(`上传「${file.name}」失败：${e.message}`);
      }
    }
  }

  // ---------------- Sending Messages & Live Interjection ----------------

  function showComposerError(msg) {
    elComposerError.textContent = msg;
    elComposerError.hidden = false;
  }

  function clearComposerError() {
    elComposerError.textContent = "";
    elComposerError.hidden = true;
  }

  async function sendMessage(strategy = "soft_interject") {
    if (!state.currentMeeting) return;
    const text = elComposerInput.value.trim();
    if (!text) return;
    clearComposerError();

    const payload = {
      content: text,
      mode: state.currentMeeting.mode || "discuss",
      quoted_message_ids: [...state.quotedIds],
      interjection_strategy: strategy,
    };

    // Clear composer immediately for crisp responsiveness
    elComposerInput.value = "";
    autoResizeTextarea();
    state.quotedIds = [];
    renderQuoteStrip();
    state.isNearBottom = true;

    try {
      const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}/messages`, {
        method: "POST",
        json: payload,
      });
      state.activeBusy = true;
      // Ensure immediate echo even before SSE arrives
      if (res.user_message) {
        upsertMessageLocal(res.user_message);
        renderTimeline();
      }
      refreshMeetingsListOnly();
    } catch (e) {
      elComposerInput.value = text;
      showComposerError(e.message);
    }
  }

  function upsertMessageLocal(msg) {
    if (!state.currentMeeting || state.currentMeeting.id !== msg.meeting_id) return;
    const list = state.currentMeeting.messages || (state.currentMeeting.messages = []);
    const idx = list.findIndex((m) => m.id === msg.id);
    if (idx >= 0) list[idx] = msg;
    else list.push(msg);
  }

  // ---------------- SSE Streams with Sequence Deduplication ----------------

  function shouldProcessSeq(data) {
    const seq = data && data._seq;
    if (!seq) return true;
    if (state.seenSeqs.has(seq)) return false;
    state.seenSeqs.add(seq);
    if (state.seenSeqs.size > 4000) {
      const first = state.seenSeqs.values().next().value;
      state.seenSeqs.delete(first);
    }
    return true;
  }

  function connectGlobalSSE() {
    if (state.sseGlobal) state.sseGlobal.close();
    const url = `/api/events?scope=global&token=${encodeURIComponent(SESSION_TOKEN)}${state.lastGlobalSeq ? `&last_event_id=${state.lastGlobalSeq}` : ""}`;
    const es = new EventSource(url);
    state.sseGlobal = es;

    es.addEventListener("catalog_updated", (ev) => {
      if (ev.lastEventId) state.lastGlobalSeq = Math.max(state.lastGlobalSeq, Number(ev.lastEventId));
      const data = JSON.parse(ev.data);
      if (!shouldProcessSeq(data)) return;
      if (data.catalog) {
        state.catalog = data.catalog;
        // Fill empty defaults on current meeting without overwriting user selections
        if (state.currentMeeting) {
          for (const p of ["gpt", "gemini"]) {
            const cur = state.currentMeeting.selected_models[p] || {};
            if (!cur.model_id && state.catalog[p] && state.catalog[p].models && state.catalog[p].models.length) {
              const def = state.catalog[p].models.find((m) => m.is_default) || state.catalog[p].models[0];
              state.currentMeeting.selected_models[p] = {
                model_id: def.model_id,
                display_name: def.display_name,
                reasoning_effort: def.default_reasoning_effort || null,
              };
            }
          }
        }
        renderModelSelectors();
      }
    });

    es.onerror = () => {
      es.close();
      setTimeout(connectGlobalSSE, 2000);
    };
  }

  function connectMeetingSSE(meetingId) {
    if (state.sseMeeting) state.sseMeeting.close();
    state.lastMeetingSeq = 0;
    const openStream = () => {
      if (!state.currentMeeting || state.currentMeeting.id !== meetingId) return;
      const url = `/api/events?scope=${encodeURIComponent(meetingId)}&token=${encodeURIComponent(SESSION_TOKEN)}${state.lastMeetingSeq ? `&last_event_id=${state.lastMeetingSeq}` : ""}`;
      const es = new EventSource(url);
      state.sseMeeting = es;

      const track = (ev) => {
        if (ev.lastEventId) state.lastMeetingSeq = Math.max(state.lastMeetingSeq, Number(ev.lastEventId));
      };

      es.addEventListener("message_created", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data)) return;
        if (data.meeting_title && state.currentMeeting) {
          state.currentMeeting.title = data.meeting_title;
          elTitleInput.value = data.meeting_title;
        }
        if (data.message) {
          upsertMessageLocal(data.message);
          renderTimeline();
        }
      });

      es.addEventListener("message_status", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data) || !state.currentMeeting) return;
        const msg = (state.currentMeeting.messages || []).find((m) => m.id === data.message_id);
        if (msg) {
          if (data.status) msg.status = data.status;
          if (data.progress_note) msg.progress_note = data.progress_note;
          renderTimeline();
        }
      });

      es.addEventListener("message_progress", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data) || !state.currentMeeting) return;
        const msg = (state.currentMeeting.messages || []).find((m) => m.id === data.message_id);
        if (msg) {
          msg.progress_note = data.label;
          const progEl = document.querySelector(`[data-progress-for="${data.message_id}"] .progress-text`);
          if (progEl) progEl.textContent = data.label;
        }
      });

      es.addEventListener("message_delta", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data) || !state.currentMeeting) return;
        const msg = (state.currentMeeting.messages || []).find((m) => m.id === data.message_id);
        if (!msg) return;
        msg.status = "streaming";
        msg.content = (msg.content || "") + (data.delta || "");
        // Fast incremental DOM update (<= 200ms render budget!)
        const bodyEl = document.querySelector(`[data-body-for="${data.message_id}"]`);
        if (bodyEl) {
          bodyEl.innerHTML = renderSafeMarkdown(msg.content);
          bodyEl.querySelectorAll(".source-loc-btn").forEach((btn) => {
            btn.addEventListener("click", () => openSourceLocatorModal(btn.dataset.attCode, btn.dataset.locator));
          });
          if (state.isNearBottom) {
            elTimeline.scrollTop = elTimeline.scrollHeight;
          } else {
            elScrollBottomBtn.hidden = false;
          }
        } else {
          renderTimeline();
        }
      });

      es.addEventListener("message_completed", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data)) return;
        if (data.message) {
          upsertMessageLocal(data.message);
          renderTimeline();
          refreshMeetingsListOnly();
        }
      });

      es.addEventListener("round_updated", async (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data)) return;
        if (data.status === "finished") {
          state.activeBusy = isAnyMessageActive();
          // Re-sync full meeting state cleanly to keep rounds/unseen badges 100% consistent
          if (state.currentMeeting && state.currentMeeting.id === meetingId) {
            const res = await apiFetch(`/api/meetings/${meetingId}`);
            state.currentMeeting = res.meeting;
            state.activeBusy = Boolean(res.active && res.active.busy);
            state.preview = res.preview;
            renderTimeline();
            renderDispatchMeta();
          }
        }
      });

      es.addEventListener("attachment_added", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data) || !state.currentMeeting) return;
        const att = data.attachment;
        if (att && !state.currentMeeting.attachments.some((a) => a.id === att.id)) {
          state.currentMeeting.attachments.push(att);
          renderAttachmentsStrip();
        }
      });

      es.addEventListener("attachment_progress", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data) || !state.currentMeeting) return;
        const att = (state.currentMeeting.attachments || []).find((a) => a.id === data.attachment_id);
        if (att) {
          if (data.status) att.status = data.status;
          if (data.progress !== undefined) att.progress = data.progress;
          if (data.summary) att.summary = data.summary;
          if (data.stage) att.summary = { ...(att.summary || {}), stage: data.stage };
          if (data.error) att.error = data.error;
          renderAttachmentsStrip();
          if (data.status === "ready") refreshPreview();
        }
      });

      es.addEventListener("attachment_removed", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data) || !state.currentMeeting) return;
        state.currentMeeting.attachments = (state.currentMeeting.attachments || []).filter((a) => a.id !== data.attachment_id);
        renderAttachmentsStrip();
      });

      es.addEventListener("discussion_pause_changed", (ev) => {
        track(ev);
        const data = JSON.parse(ev.data);
        if (!shouldProcessSeq(data) || !state.currentMeeting) return;
        if (data.meeting_id === state.currentMeeting.id) {
          state.currentMeeting.discussion_paused = Boolean(data.discussion_paused);
          state.currentMeeting.paused_continuation = data.paused_continuation || null;
          updateActiveComposerControls();
        }
      });

      es.onerror = () => {
        es.close();
        setTimeout(() => {
          if (state.currentMeeting && state.currentMeeting.id === meetingId) {
            openStream();
          }
        }, 1800);
      };
    };
    openStream();
  }

  // ---------------- Meeting Lifecycle ----------------

  async function refreshMeetingsListOnly() {
    try {
      const res = await apiFetch("/api/meetings");
      state.meetings = res.meetings || [];
      renderHistoryList();
    } catch {
      // ignore
    }
  }

  async function selectMeeting(meetingId) {
    const res = await apiFetch(`/api/meetings/${meetingId}`);
    state.currentMeeting = res.meeting;
    state.activeBusy = Boolean(res.active && res.active.busy);
    state.preview = res.preview;
    state.quotedIds = [];
    state.isNearBottom = true;
    localStorage.setItem(STORAGE_LAST_MEETING, meetingId);

    elTitleInput.value = state.currentMeeting.title || "新会议";
    renderHistoryList();
    renderModelSelectors();
    renderAttachmentsStrip();
    renderQuoteStrip();
    renderDispatchMeta();
    renderTimeline();
    connectMeetingSSE(meetingId);

    if (window.innerWidth <= 900) {
      elShell.classList.add("sidebar-collapsed");
    }
  }

  async function createNewMeeting() {
    const res = await apiFetch("/api/meetings", { method: "POST", json: {} });
    await refreshMeetingsListOnly();
    await selectMeeting(res.meeting.id);
    elComposerInput.focus();
  }

  // ---------------- Textarea & Event Bindings ----------------

  function autoResizeTextarea() {
    elComposerInput.style.height = "auto";
    elComposerInput.style.height = Math.min(180, Math.max(52, elComposerInput.scrollHeight)) + "px";
  }

  function bindGlobalEvents() {
    $("btn-toggle-sidebar").addEventListener("click", () => {
      elShell.classList.toggle("sidebar-collapsed");
    });
    $("btn-collapse-sidebar").addEventListener("click", () => {
      elShell.classList.add("sidebar-collapsed");
    });
    $("btn-new-meeting").addEventListener("click", createNewMeeting);

    elTitleInput.addEventListener("change", async () => {
      if (!state.currentMeeting) return;
      const t = elTitleInput.value.trim();
      if (!t) { elTitleInput.value = state.currentMeeting.title; return; }
      const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}`, { method: "PATCH", json: { title: t } });
      state.currentMeeting.title = res.meeting.title;
      refreshMeetingsListOnly();
    });

    for (const p of ["gpt", "gemini"]) {
      $(`btn-picker-${p}`).addEventListener("click", (e) => {
        e.stopPropagation();
        const pop = $(`popover-${p}`);
        const willOpen = pop.hidden;
        closeAllPopovers();
        pop.hidden = !willOpen;
        $(`btn-picker-${p}`).setAttribute("aria-expanded", String(willOpen));
      });
    }
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".model-picker-wrap")) closeAllPopovers();
    });

    document.querySelectorAll(".mode-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!state.currentMeeting) return;
        const mode = btn.dataset.mode;
        const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}`, { method: "PATCH", json: { mode } });
        state.currentMeeting = res.meeting;
        state.preview = res.preview;
        renderDispatchMeta();
      });
    });

    $("btn-preview-materials").addEventListener("click", openPreSendPreviewModal);
    $("btn-close-modal").addEventListener("click", closeModal);
    elModalBackdrop.addEventListener("click", (e) => {
      if (e.target === elModalBackdrop) closeModal();
    });

    // File picker & paste screenshot & drag-and-drop
    $("btn-attach-file").addEventListener("click", () => $("file-input").click());
    $("file-input").addEventListener("change", (e) => {
      uploadFiles(e.target.files);
      e.target.value = "";
    });

    elComposerInput.addEventListener("paste", (e) => {
      const items = (e.clipboardData && e.clipboardData.items) || [];
      const pastedFiles = [];
      for (const item of items) {
        if (item.kind === "file") {
          const f = item.getAsFile();
          if (f) pastedFiles.push(f);
        }
      }
      if (pastedFiles.length) {
        e.preventDefault();
        uploadFiles(pastedFiles);
      }
    });

    let dragDepth = 0;
    document.addEventListener("dragenter", (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) {
        dragDepth++;
        elDropOverlay.hidden = false;
      }
    });
    document.addEventListener("dragleave", () => {
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) elDropOverlay.hidden = true;
    });
    document.addEventListener("dragover", (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) {
        e.preventDefault();
      }
    });
    document.addEventListener("drop", (e) => {
      e.preventDefault();
      dragDepth = 0;
      elDropOverlay.hidden = true;
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        uploadFiles(e.dataTransfer.files);
      }
    });

    // STRICT Chinese IME Protection (pinyin Enter must NOT submit!)
    elComposerInput.addEventListener("compositionstart", () => { state.isComposing = true; });
    elComposerInput.addEventListener("compositionend", () => {
      setTimeout(() => { state.isComposing = false; }, 10);
    });
    elComposerInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        if (state.isComposing || e.isComposing || e.keyCode === 229) {
          return; // IME candidate selection — do NOT send!
        }
        e.preventDefault();
        sendMessage("soft_interject");
      }
    });
    elComposerInput.addEventListener("input", autoResizeTextarea);

    elBtnSend.addEventListener("click", () => sendMessage("soft_interject"));
    elBtnInterrupt.addEventListener("click", () => sendMessage("interrupt_and_reask"));
    elBtnStop.addEventListener("click", async () => {
      if (!state.currentMeeting) return;
      await apiFetch(`/api/meetings/${state.currentMeeting.id}/stop`, { method: "POST", json: {} });
    });

    elBtnPause.addEventListener("click", async () => {
      if (!state.currentMeeting) return;
      clearComposerError();
      try {
        const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}/pause`, { method: "POST", json: {} });
        state.currentMeeting.discussion_paused = Boolean(res.discussion_paused);
        state.currentMeeting.paused_continuation = res.paused_continuation || null;
        updateActiveComposerControls();
      } catch (e) {
        showComposerError(e.message);
      }
    });

    const handleResumeDiscussion = async () => {
      if (!state.currentMeeting) return;
      clearComposerError();
      try {
        const res = await apiFetch(`/api/meetings/${state.currentMeeting.id}/resume`, { method: "POST", json: {} });
        state.currentMeeting.discussion_paused = false;
        state.currentMeeting.paused_continuation = null;
        if (res.resumed_action === "resumed_held_peer_review" || res.resumed_action === "continued_next_round") {
          state.activeBusy = true;
        }
        updateActiveComposerControls();
      } catch (e) {
        showComposerError(e.message);
      }
    };
    elBtnResume.addEventListener("click", handleResumeDiscussion);
    elBtnResumeBanner.addEventListener("click", handleResumeDiscussion);

    // Smart scroll tracking — never hijack scrolling when reading history!
    elTimeline.addEventListener("scroll", () => {
      const dist = elTimeline.scrollHeight - elTimeline.scrollTop - elTimeline.clientHeight;
      state.isNearBottom = dist < 72;
      elScrollBottomBtn.hidden = state.isNearBottom;
    });
    elScrollBottomBtn.addEventListener("click", () => {
      state.isNearBottom = true;
      elTimeline.scrollTop = elTimeline.scrollHeight;
      elScrollBottomBtn.hidden = true;
    });

    window.addEventListener("resize", () => {
      if (window.innerWidth <= 900) elShell.classList.add("sidebar-collapsed");
    });

    // Live elapsed timer updater for active messages
    setInterval(() => {
      if (!state.liveTimers.size) return;
      const now = Date.now();
      for (const [mid, startMs] of state.liveTimers.entries()) {
        const el = document.querySelector(`[data-timer-for="${mid}"]`);
        if (el) {
          el.textContent = `· ${Math.max(0, (now - startMs) / 1000).toFixed(1)}s`;
        }
      }
    }, 250);
  }

  // ---------------- Boot ----------------

  async function init() {
    applyNarrowDefault();
    bindGlobalEvents();
    connectGlobalSSE();

    const boot = await apiFetch("/api/bootstrap");
    state.catalog = boot.catalog || { gpt: null, gemini: null };
    state.meetings = boot.meetings || [];
    renderModelSelectors();

    const lastId = localStorage.getItem(STORAGE_LAST_MEETING);
    const hasLast = lastId && state.meetings.some((m) => m.id === lastId);
    if (hasLast) {
      await selectMeeting(lastId);
    } else if (state.meetings.length) {
      await selectMeeting(state.meetings[0].id);
    } else {
      await createNewMeeting();
    }
  }

  init().catch((err) => {
    showComposerError(`初始化失败：${err.message}`);
  });
})();

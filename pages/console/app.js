/* N-Guard 控制台前端。
 *
 * 对接 AstrBot Plugin Pages bridge（`window.AstrBotPluginPage`）：
 *   - `bridge.apiGet(route, params)` / `bridge.apiPost(route, body)`
 *   - **只有 apiGet / apiPost**（没有 apiPut / apiDelete）→ 写操作一律用 POST 别名
 *
 * 路由**不带插件名前缀、也不以 `/` 开头** —— 前缀由框架按插件名拼。
 *
 * 设计约束（照抄旧版踩过的坑）：
 *   1. bridge 可能尚未注入（iframe 时序）→ **惰性取用 + 重试**，不要在顶层抓一次就存死；
 *   2. 任何一处失败都只影响它自己那一块，不允许整页白屏；
 *   3. 一律显示真实结果（尤其写操作要显示"是否真的改了"），不做乐观更新。
 */
(function () {
  "use strict";

  /* The asset cache key carries the front-end version. It is synchronized from
   * metadata.yaml by tools/sync_version.py, so the UI compares the loaded
   * asset version with the backend version without maintaining another value.
   */
  var appScriptUrl = document.currentScript ? document.currentScript.src : "";
  var appVersionMatch = appScriptUrl.match(/[?&]v=([^&]+)/);
  var APP_VERSION = appVersionMatch ? decodeURIComponent(appVersionMatch[1]) : "";

  var bridgeRef = null;
  var activeView = "";
  var navigationGeneration = 0;
  var readRequestSequence = 0;
  var activeReadRequests = {};
  var latestReadByRoute = {};
  var pendingReadByRoute = {};
  var queuedReadCancellations = [];
  var pendingReadCancellations = [];
  var readCancelTimer = null;

  function newReadRequestId() {
    readRequestSequence += 1;
    var cryptoApi = window.crypto || null;
    var randomPart = "";
    try {
      if (cryptoApi && typeof cryptoApi.randomUUID === "function") {
        randomPart = cryptoApi.randomUUID();
      }
    } catch (_e) { /* 不同沙箱暴露 crypto 的程度可能不同。 */ }
    if (!randomPart) randomPart = Math.random().toString(36).slice(2);
    return Date.now().toString(36) + "-" + readRequestSequence.toString(36) + "-" + randomPart;
  }

  function flushReadCancellations() {
    readCancelTimer = null;
    var batch = queuedReadCancellations.splice(0, 32);
    if (batch.length) {
      var bridge = getBridge();
      if (bridge && typeof bridge.apiPost === "function") {
        var cancellation;
        try {
          cancellation = Promise.resolve(bridge.apiPost("ui/read/cancel", { request_ids: batch }))
            .catch(function () { /* 失败时仍靠页面代次阻止过期回包显示。 */ });
        } catch (_e) {
          cancellation = Promise.resolve();
        }
        var trackedCancellation;
        trackedCancellation = cancellation.then(function () {
          var index = pendingReadCancellations.indexOf(trackedCancellation);
          if (index >= 0) pendingReadCancellations.splice(index, 1);
        });
        pendingReadCancellations.push(trackedCancellation);
      }
    }
    if (queuedReadCancellations.length) {
      readCancelTimer = setTimeout(flushReadCancellations, 0);
    }
    return Promise.all(pendingReadCancellations.slice());
  }

  function flushQueuedReadCancellations() {
    while (queuedReadCancellations.length) {
      if (readCancelTimer !== null) {
        clearTimeout(readCancelTimer);
        readCancelTimer = null;
      }
      flushReadCancellations();
    }
    return Promise.all(pendingReadCancellations.slice());
  }

  function invalidateReadRequest(requestId) {
    var token = activeReadRequests[requestId];
    if (!token) return;
    delete activeReadRequests[requestId];
    if (latestReadByRoute[token.route] === requestId) delete latestReadByRoute[token.route];
    queuedReadCancellations.push(requestId);
    if (readCancelTimer === null) readCancelTimer = setTimeout(flushReadCancellations, 0);
  }

  function invalidateAllReads() {
    Object.keys(activeReadRequests).forEach(invalidateReadRequest);
  }

  function invalidateReadRoutes(routes) {
    routes.forEach(function (route) {
      var requestId = latestReadByRoute[route];
      if (requestId) invalidateReadRequest(requestId);
    });
  }

  function currentRender(view, generation) {
    return (!activeView || activeView === view) && navigationGeneration === generation;
  }

  function getBridge() {
    // 惰性 + 每次现取：iframe 里 bridge 的注入时机不保证，顶层抓一次会拿到 undefined
    var b = window.AstrBotPluginPage || bridgeRef;
    if (b) bridgeRef = b;
    return b;
  }

  /* ── 统一请求：把 bridge 的两种返回形态都归一成 {ok, data, message} ── */
  async function call(method, route, payload) {
    var readGeneration = method === "apiGet" ? navigationGeneration : null;
    var readToken = null;
    var requestPayload = payload;
    if (method === "apiGet") {
      // Some routes have a server-side cancellation manager and some older or
      // lightweight routes do not. Cancel the former, then wait for the prior
      // bridge call to settle on every route before issuing another DB read.
      // This also closes the race where two renders reach this function in the
      // same turn while each is waiting at the cancellation barrier.
      while (true) {
        var previousId = latestReadByRoute[route];
        if (previousId) invalidateReadRequest(previousId);
        var previousRead = pendingReadByRoute[route] || Promise.resolve();
        await Promise.all([flushQueuedReadCancellations(), previousRead]);
        if (navigationGeneration !== readGeneration)
          return { ok: false, cancelled: true, message: "读取已取消" };
        if (!latestReadByRoute[route]) break;
      }
    }
    var bridge = getBridge();
    if (!bridge || typeof bridge[method] !== "function") {
      return { ok: false, message: "页面桥接未就绪（请刷新页面）" };
    }
    if (method === "apiGet") {
      var requestId = newReadRequestId();
      readToken = { id: requestId, route: route, generation: readGeneration };
      var finishRead;
      var readDone = new Promise(function (resolve) {
        finishRead = function () {
          if (pendingReadByRoute[route] === readDone) delete pendingReadByRoute[route];
          resolve();
        };
      });
      pendingReadByRoute[route] = readDone;
      activeReadRequests[requestId] = readToken;
      latestReadByRoute[route] = requestId;
      requestPayload = {};
      if (payload && typeof payload === "object" && !Array.isArray(payload)) {
        Object.keys(payload).forEach(function (key) { requestPayload[key] = payload[key]; });
      }
      requestPayload.request_id = requestId;
    }
    var res;
    try {
      res = method === "apiGet" ? await bridge.apiGet(route, requestPayload)
                                : await bridge.apiPost(route, payload);
    } catch (e) {
      if (readToken) {
        var stillCurrent = activeReadRequests[readToken.id] === readToken &&
          latestReadByRoute[route] === readToken.id &&
          navigationGeneration === readToken.generation;
        if (!stillCurrent) {
          finishRead();
          return { ok: false, cancelled: true, message: "读取已取消" };
        }
        delete activeReadRequests[readToken.id];
        if (latestReadByRoute[route] === readToken.id) delete latestReadByRoute[route];
        finishRead();
      }
      return { ok: false, message: "请求异常：" + (e && e.message ? e.message : e) };
    }
    if (readToken) {
      var accepted = activeReadRequests[readToken.id] === readToken &&
        latestReadByRoute[route] === readToken.id &&
        navigationGeneration === readToken.generation;
      if (activeReadRequests[readToken.id] === readToken) delete activeReadRequests[readToken.id];
      if (latestReadByRoute[route] === readToken.id) delete latestReadByRoute[route];
      if (!accepted) {
        finishRead();
        return { ok: false, cancelled: true, message: "读取已取消" };
      }
      finishRead();
    }
    // 框架信封：{status:"ok"|"error", message, data}
    var body = res && res.data !== undefined ? res.data : res;
    if (body && body.status === "error") {
      return { ok: false, message: body.message || "请求失败" };
    }
    return { ok: true, data: body && body.data !== undefined ? body.data : body };
  }

  /* ── 小工具 ───────────────────────────────────────────────── */
  function el(tag, attrs, html) {
    var node = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) { node.setAttribute(k, attrs[k]); });
    // 表单控件的 `value` 在真浏览器里默认是空串；假 DOM（测试用）里可能是
    // undefined。统一补成空串，免得 `.value.trim()` 在不同环境里表现不一致。
    if ((tag === "input" || tag === "textarea") && node.value === undefined) node.value = "";
    if (html !== undefined) node.innerHTML = html;
    return node;
  }
  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function helpTip(text, label) {
    var details = el("details", { class: "help-tip" });
    var summary = el("summary", {
      title: label || "查看说明",
      "aria-label": label || "查看说明"
    }, "?");
    var body = el("div", { class: "help-tip-body" });
    body.textContent = String(text || "")
      .replace(/\*\*/g, "")
      .replace(/`([^`]+)`/g, "$1");
    details.appendChild(summary);
    details.appendChild(body);
    return details;
  }
  function wrapBooleanChoice(control) {
    if (!control || control.tagName !== "INPUT" || control.type !== "checkbox") return control;
    if (control.classList.contains("boolean-choice-input")) {
      return control.parentNode && control.parentNode.classList && control.parentNode.classList.contains("boolean-choice")
        ? control.parentNode : control;
    }
    control.classList.add("boolean-choice-input");
    var box = el("span", { class: "boolean-choice" });
    box.appendChild(control);
    box.appendChild(el("span", { class: "boolean-choice-option boolean-choice-on" }, "启用"));
    box.appendChild(el("span", { class: "boolean-choice-option boolean-choice-off" }, "停用"));
    return box;
  }

  function wrapSwitch(control) {
    if (!control || control.tagName !== "INPUT" || control.type !== "checkbox") return control;
    if (control.classList.contains("ui-switch-input")) {
      return control.parentNode && control.parentNode.classList && control.parentNode.classList.contains("ui-switch")
        ? control.parentNode : control;
    }
    control.classList.add("ui-switch-input");
    control.setAttribute("role", "switch");
    var box = el("span", { class: "ui-switch" });
    box.appendChild(control);
    box.appendChild(el("span", { class: "ui-switch-track", "aria-hidden": "true" }));
    return box;
  }

  var uiFieldSequence = 0;
  function uiField(label, control, help) {
    uiFieldSequence += 1;
    var id = control.getAttribute("id") || "ui-field-" + uiFieldSequence;
    control.setAttribute("id", id);
    var field = el("div", { class: "ui-field" });
    var heading = el("div", { class: "ui-field-label" });
    var labelable = /^(INPUT|SELECT|TEXTAREA|BUTTON|METER|PROGRESS|OUTPUT)$/.test(control.tagName);
    if (labelable) heading.appendChild(el("label", { for: id }, esc(label)));
    else {
      var labelId = id + "-label";
      heading.appendChild(el("span", { id: labelId }, esc(label)));
      control.setAttribute("aria-labelledby", labelId);
      if (!control.getAttribute("role")) control.setAttribute("role", "group");
    }
    if (help) heading.appendChild(helpTip(help, "查看" + label + "说明"));
    field.appendChild(heading);
    field.appendChild(wrapBooleanChoice(control));
    return field;
  }
  function uiFieldGroup(title) {
    var group = el("fieldset", { class: "ui-field-group ui-form-stack" });
    if (title) group.appendChild(el("legend", null, esc(String(title))));
    return group;
  }

  function uiPanel(title, help) {
    var panel = el("section", { class: "ui-panel" });
    var header = el("div", { class: "ui-panel-header" });
    header.appendChild(el("h3", { class: "ui-panel-title" }, esc(title)));
    if (help) header.appendChild(help);
    var body = el("div", { class: "ui-panel-body" });
    panel.appendChild(header);
    panel.appendChild(body);
    return { panel: panel, header: header, body: body };
  }
  function navigateToView(view) {
    try { activate(view); } catch (_e) { /* Navigation failure must not break the current page. */ }
    try {
      if (location.hash !== "#" + view) location.hash = "#" + view;
    } catch (_e) { /* Sandboxed probes may omit location. */ }
  }
  function viewButton(label, view) {
    var button = el("button", { class: "btn btn-sm", type: "button" }, esc(label));
    button.addEventListener("click", function () { navigateToView(view); });
    return button;
  }
  function fmtTime(ts) {
    if (!ts) return "—";
    var d = new Date(Number(ts) * 1000);
    if (isNaN(d.getTime())) return "—";
    var p = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      " " + p(d.getHours()) + ":" + p(d.getMinutes());
  }

  /* 到期时间：平台字段（`expire_at`）的**确切形态未经本机实测**，可能是 ISO 串、
     也可能是 epoch 数字串。这里**永远先把原值原样显示**，只在能**无歧义**解析时
     才追加一句本地时间；解析不出就只显示原值。
     ⚠️ 绝不输出 `NaN` / `Invalid Date`（本项目纪律：界面里不许出现这种字样）。 */
  function fmtExpireAt(raw) {
    var s = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!s) return { text: "（平台未提供到期时间）", hint: "" };
    var hint = "";
    if (/^\d{9,13}$/.test(s)) {
      //: 纯数字串：按 epoch 解读（≤10 位当秒，其余当毫秒）
      var n = Number(s);
      var ms = s.length <= 10 ? n * 1000 : n;
      var d1 = new Date(ms);
      if (!isNaN(d1.getTime())) hint = "（本地时间 " + fmtTime(ms / 1000) + "）";
    } else {
      var parsed = Date.parse(s);
      if (!isNaN(parsed)) hint = "（本地时间 " + fmtTime(parsed / 1000) + "）";
    }
    return { text: s, hint: hint };
  }
  function empty(msg) { return el("div", { class: "empty" }, esc(msg)); }

  function safePageId(value) {
    if ((typeof value !== "number" && typeof value !== "string") || value === "") return null;
    var number = Number(value);
    return isSafeInteger(number) && number > 0 ? String(number) : null;
  }

  function safeSnapshot(value) {
    if (typeof value === "string") {
      var text = value.trim();
      return text && text.length <= 512 ? text : null;
    }
    return typeof value === "number" && isSafeInteger(value) && value >= 0 ? value : null;
  }

  function validRows(value) {
    if (!Array.isArray(value)) return [];
    return value.filter(function (row) { return row && typeof row === "object" && !Array.isArray(row); });
  }

  function setGroupOption(select, groupRef, label) {
    var ref = String(groupRef === null || groupRef === undefined ? "" : groupRef);
    if (!ref) return;
    var option = null;
    Array.prototype.forEach.call(select.querySelectorAll("option"), function (item) {
      if (item.getAttribute("value") === ref) option = item;
    });
    if (!option) {
      option = el("option", { value: ref });
      select.appendChild(option);
    }
    option.textContent = String(label || ref);
  }

  function auditCountIsReady(response, expectedSnapshot) {
    if (!response || response.ready !== true || response.status !== "ready" ||
        !isSafeInteger(response.count) || response.count < 0) return false;
    if (expectedSnapshot !== null && expectedSnapshot !== undefined &&
        response.snapshot_id !== null && response.snapshot_id !== undefined &&
        String(response.snapshot_id) !== String(expectedSnapshot)) return false;
    return true;
  }

  function isSafeInteger(value) {
    return typeof Number.isSafeInteger === "function"
      ? Number.isSafeInteger(value)
      : isFinite(value) && Math.floor(value) === value && Math.abs(value) <= 9007199254740991;
  }

  function makeAuditPager(state, rows, options) {
    var opts = options || {};
    var pager = el("div", { class: "ui-actions", role: "navigation", "aria-label": "记录分页" });
    pager.classList.add("audit-pager");
    var hasKnownCount = isSafeInteger(state.known_count) && state.known_count >= 0;
    var countState = {
      status: hasKnownCount ? "ready" : "pending",
      count: hasKnownCount ? state.known_count : null, message: ""
    };
    var validationMessage = "";

    function textOfCount() {
      if (countState.status === "ready") {
        var totalPages = countState.count === 0 ? 0 : Math.ceil(countState.count / state.limit);
        if (!totalPages) return "共 0 条，0 页。";
        var pageNo = Math.min(totalPages, Math.floor(state.offset / state.limit) + 1);
        var start = state.offset + 1;
        var end = Math.min(state.offset + rows.length, countState.count);
        return "共 " + countState.count.toLocaleString() + " 条，" + totalPages.toLocaleString() +
          " 页。当前第 " + pageNo.toLocaleString() + " 页，显示第 " + start.toLocaleString() +
          "–" + end.toLocaleString() + " 条。";
      }
      var currentPage = Math.floor(state.offset / state.limit) + 1;
      var prefix = rows.length
        ? "当前显示第 " + (state.offset + 1).toLocaleString() + "–" +
          (state.offset + rows.length).toLocaleString() + " 条。"
        : "当前页没有记录。";
      if (countState.status === "pending") return prefix + "正在统计总量，第 " + currentPage + " 页。";
      return prefix + (countState.message || "总量暂时无法读取，仍可使用上一页和下一页。" );
    }

    function update() {
      pager.replaceChildren();
      pager.appendChild(el("span", { class: "hint" }, esc(textOfCount())));
      if (validationMessage) pager.appendChild(el("span", { class: "hint" }, esc(validationMessage)));
      var totalPages = countState.status === "ready"
        ? (countState.count === 0 ? 0 : Math.ceil(countState.count / state.limit)) : null;
      var busy = !!state.busy;
      function addButton(label, disabled, action) {
        var button = el("button", { class: "btn btn-sm", type: "button" }, label);
        button.disabled = !!disabled || busy;
        button.addEventListener("click", function () {
          if (button.disabled || state.busy) return;
          action();
        });
        pager.appendChild(button);
        return button;
      }
      addButton("首页", state.offset <= 0, function () {
        state.offset = 0; state.before_id = null; state.after_id = null;
        state.busy = true; update(); opts.onNavigate();
      });
      addButton("上一页", state.offset <= 0 || !state.has_newer ||
        !rows.length || !safePageId(rows[0].id), function () {
        var newest = rows.length ? safePageId(rows[0].id) : null;
        if (!newest) return;
        state.offset = Math.max(0, state.offset - state.limit);
        state.before_id = null; state.after_id = newest;
        state.busy = true; update(); opts.onNavigate();
      });
      addButton("下一页", !state.has_older || !rows.length ||
        !safePageId(rows[rows.length - 1].id), function () {
        var oldest = rows.length ? safePageId(rows[rows.length - 1].id) : null;
        if (!oldest) return;
        state.offset += state.limit;
        state.before_id = oldest; state.after_id = null;
        state.busy = true; update(); opts.onNavigate();
      });
      addButton("末页", totalPages === null || totalPages === 0 ||
        state.offset >= (totalPages - 1) * state.limit, function () {
        state.offset = Math.max(0, (totalPages - 1) * state.limit);
        state.before_id = null; state.after_id = null;
        state.busy = true; update(); opts.onNavigate();
      });

      var pageInput = el("input", { type: "number", min: "1", step: "1", title: "输入页码", "aria-label": "跳转页码" });
      if (totalPages !== null && totalPages > 0) pageInput.setAttribute("max", String(totalPages));
      pageInput.style.width = "84px";
      var pageNo = Math.floor(state.offset / state.limit) + 1;
      pageInput.value = String(pageNo);
      pageInput.disabled = totalPages === null || totalPages === 0 || busy;
      pager.appendChild(pageInput);
      addButton("跳转", totalPages === null || totalPages === 0, function () {
        var wanted = Number(pageInput.value);
        if (!isSafeInteger(wanted) || wanted < 1 || totalPages === null || wanted > totalPages) {
          validationMessage = "请输入 1 到 " + totalPages + " 之间的整数页码。";
          update();
          return;
        }
        var wantedOffset = (wanted - 1) * state.limit;
        if (!isSafeInteger(wantedOffset)) return;
        validationMessage = "";
        state.offset = wantedOffset;
        state.before_id = null; state.after_id = null;
        state.busy = true; update(); opts.onNavigate();
      });
      if (countState.status === "error" && typeof opts.onRetry === "function") {
        addButton("重试统计", false, opts.onRetry);
      }
    }

    return {
      element: pager,
      update: update,
      setCount: function (count) {
        if (!isSafeInteger(count) || count < 0) {
          countState.status = "error";
          countState.count = null;
          countState.message = "总量返回值无效。";
          update();
          return false;
        }
        countState.status = "ready";
        countState.count = count;
        state.known_count = count;
        countState.message = "";
        var validOffset = count === 0 ? 0 : Math.floor((count - 1) / state.limit) * state.limit;
        if (state.offset > validOffset) {
          state.offset = validOffset;
          state.before_id = null; state.after_id = null;
          state.busy = true;
          update();
          opts.onNavigate();
          return true;
        }
        update();
        return false;
      },
      setStatus: function (message) {
        countState.status = "error";
        countState.count = null;
        countState.message = String(message || "总量暂时无法读取，仍可使用上一页和下一页。");
        update();
      },
      setBusy: function (busy) {
        state.busy = !!busy;
        update();
      }
    };
  }

  /* ── 页面内确认框（**不是** window.confirm）───────────────────────
   *
   * ⚠️ 面板沙箱缺 allow-modals ⇒ ``confirm()`` / ``alert()`` **恒无效**
   * （本项目早已为此把所有反馈改成元素自身的文字/样式变化）。
   * 但"不可逆 / 一次性"的操作需要一个明确的二次确认，所以这里用 DOM 自建
   * 一个模态框，返回 Promise<boolean>。
   *
   * 主要用途：词表**导入预演**（看清"新增/重复/非法/预计命中"再决定要不要落库）。
   * ``options.extra`` 可以挂一段自定义 DOM（例如"用导入内容替换"复选框）。 */
  function confirmDialog(opts) {
    var options = opts || {};
    return new Promise(function (resolve) {
      var overlay = el("div", { class: "modal-overlay" });
      var box = el("div", { class: "modal" });
      var settled = false;
      function done(val) {
        if (settled) return;
        settled = true;
        if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
        resolve(val);
      }
      box.appendChild(el("h3", null, esc(options.title || "请确认")));
      (options.lines || []).forEach(function (line) {
        box.appendChild(el("p", { class: "modal-line" }, esc(line)));
      });
      if (options.extra) box.appendChild(options.extra);
      var row = el("div", { class: "row" });
      var okBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" },
        esc(options.confirmText || "确认"));
      var cancelBtn = el("button", { class: "btn btn-sm", type: "button" },
        esc(options.cancelText || "取消"));
      okBtn.addEventListener("click", function () { done(true); });
      cancelBtn.addEventListener("click", function () { done(false); });
      // 点遮罩 = 取消（与其他面板工具的直觉一致）
      overlay.addEventListener("click", function (ev) { if (ev.target === overlay) done(false); });
      row.appendChild(okBtn);
      row.appendChild(cancelBtn);
      box.appendChild(row);
      overlay.appendChild(box);
      document.body.appendChild(overlay);
    });
  }

  /* ── 标识的显示（2026-10-05）───────────────────────────────────
     面板上的群标识 / 成员标识**完整显示**，因为它的用途就是被复制：
     粘贴进「生效范围与豁免 → 管理员名单」「本群免审名单」，或拿去核对
     "这条记录属于哪个群"。

     早前截断成"前 8…后 4"，理由是"与日志口径一致" —— 那是把**日志的脱敏
     纪律错用到了面板上**：日志会被贴到群里、提给第三方排查，面板是私有的
     管理员界面。截断之后标识就等于"看得到、复制不了、用不上"。

     复制本身见 copyText（**全文件只有那一个实现**，别在这里再写一个）。

  /* 标识单元格：完整显示 + 点一下复制。
     ⚠️ 这里**不绑事件** —— 绑定统一由下面的委托做，见那里的说明。 */
  function refCell(ref, fallbackText) {
    var text = String(ref === null || ref === undefined ? "" : ref).trim();
    var td = el("td", null, "");
    if (!text) {
      td.innerHTML = '<span class="muted">' +
        esc(fallbackText === undefined ? "—" : fallbackText) + "</span>";
      return td;
    }
    var code = el("code", { class: "copiable", title: "点击复制完整标识" }, esc(text));
    td.appendChild(code);
    return td;
  }

  /* 标识的**纯文本**形态（给 <option>、摘要句这类放不了按钮的地方用）。
     空值给可读的占位，而不是让页面出现 "undefined（0 条）"。 */
  function refLabel(ref, fallbackText) {
    var text = String(ref === null || ref === undefined ? "" : ref).trim();
    return text || String(fallbackText === undefined ? "—" : fallbackText);
  }

  /* 群的可读名：**备注优先 → 平台群名 → 群标识**。
   * 数据全部来自后端（members/list、violations、ops/page 各自已把 label/name 并好），
   * 前端**不自己查名字**。都没有时退回群标识，绝不显示 "undefined"。
   * 为什么要有它：裸群标识是一串 openid，用户认不出是哪个群 ——
   * 而"让用户对着一串 openid 做决策"是本项目反复踩的坑。 */
  function groupLabelOf(g) {
    var item = g || {};
    return String(item.label || "") || String(item.name || "") || refLabel(item.group_ref);
  }

  /* 一键复制：**事件委托**（不逐个绑）。
     为什么必须用委托：面板里大量单元格是 innerHTML 字符串拼出来的
     （`"<td><code>" + esc(x) + "</code></td>"`），那种节点**挂不上事件监听**；
     逐个改写成 DOM 拼法改动面大、而且下次新增页面必然又忘一处 ——
     委托只用这一处绑定，**所有** `.copiable` 都生效，以后加的地方也自动生效。 */
  document.addEventListener("click", function (ev) {
    var node = ev.target;
    if (!node || typeof node.closest !== "function") return;
    var hit = node.closest("code.copiable");
    if (!hit) return;
    // 原文存进 dataset：flash 期间 textContent 会变成"已复制 ✓"，
    // 不缓存的话"连点两下"第二次会复制到那句提示语。
    if (!hit.dataset.ref) hit.dataset.ref = hit.textContent;
    copyText(hit.dataset.ref, hit);
  });

  function banner(msg, kind) {
    var region = document.getElementById("globalBanner");
    if (!region) return;
    var text = String(msg === null || msg === undefined ? "" : msg);
    if (!text) { region.replaceChildren(); return; }
    var tone = kind === "ok" ? "ok" : (kind === "error" ? "error" : "warn");

    function clearTimer(node) {
      if (node && node._nguardToastTimer) {
        clearTimeout(node._nguardToastTimer);
        node._nguardToastTimer = null;
      }
    }
    function removeToast(node) {
      clearTimer(node);
      if (node && node.parentNode) node.parentNode.removeChild(node);
    }
    function armTimer(node, delay) {
      clearTimer(node);
      if (!delay) return;
      node._nguardToastTimer = setTimeout(function () { removeToast(node); }, delay);
    }

    // 相同内容连续触发时放到栈底重新弹出，避免旧提示遮住新操作反馈。
    Array.prototype.slice.call(region.children).forEach(function (node) {
      if (node.dataset && node.dataset.message === text) removeToast(node);
    });
    while (region.children.length >= 3) removeToast(region.firstElementChild);

    var toast = el("div", { class: "console-toast", "data-kind": tone, "data-message": text });
    var icon = el("span", { class: "console-toast-icon", "aria-hidden": "true" },
      tone === "ok" ? "✓" : "!");
    var copy = el("div", { class: "console-toast-copy" });
    copy.textContent = text;
    var close = el("button", {
      class: "console-toast-close", type: "button", "aria-label": "关闭提示", title: "关闭提示"
    }, "×");
    close.addEventListener("click", function () { removeToast(toast); });
    toast.addEventListener("mouseenter", function () { clearTimer(toast); });
    toast.addEventListener("mouseleave", function () {
      armTimer(toast, tone === "ok" ? 4500 : (tone === "warn" ? 8000 : 0));
    });
    toast.addEventListener("focusin", function () { clearTimer(toast); });
    toast.addEventListener("focusout", function (ev) {
      if (ev && ev.relatedTarget && toast.contains(ev.relatedTarget)) return;
      armTimer(toast, tone === "ok" ? 4500 : (tone === "warn" ? 8000 : 0));
    });
    toast.appendChild(icon);
    toast.appendChild(copy);
    toast.appendChild(close);
    region.appendChild(toast);
    region.scrollTop = region.scrollHeight;
    // 成功与普通提示自动收起；错误保留到用户关闭，避免长错误被抢走。
    armTimer(toast, tone === "ok" ? 4500 : (tone === "warn" ? 8000 : 0));
  }

  /* ── 各视图渲染 ───────────────────────────────────────────── */

  /* 「启动自检」块（概览页顶部）—— **问题与提示分成两块**。
   *
   * 背景：这些结论原先**只进日志**，面板上看不到 ⇒ 用户完全不知道插件正处于一个
   * "自己的启动自检已经报出 ⚠️" 的状态（例如模块被加载两份），于是
   * "控制台能看到消息、日志/原始记录里却没有" 这类现象无从解释。
   *
   * ★ 为什么要分两块（2026-10-16 用户报）：
   *   原先把「群成员名录已开启」「原始消息留痕已开启」这类**正常的功能状态**
   *   与真问题混在一条清单里、标题还写"发现 N 条问题" —— 用户原话：
   *   「为什么要把这种正常的功能设为发现的问题呢？」
   *   **把信息当问题报，真正的问题就会被淹没。**
   *   现在：真问题（⚠️）+ 功能状态提示（ℹ️）两栏分开，各自的标题如实说清是什么。
   *
   * 纪律：
   *   - 文案**直接用后端原文**（那些句子本身就带处理方法），不自己编成因；
   *   - **只读展示**，不给任何"一键修复"按钮；
   *   - 两栏都空 / 缺字段 ⇒ 调用方**一个元素都不渲染**（不画空壳、不显示 undefined）。 */
  function startupBlock(problems, notes) {
    //: 都空 ⇒ 交给调用方判断（这里返回 null，**不画空壳**）。
    if (!problems.length && !notes.length) return null;
    var box = el("div", { class: "banner startupnotes" });

    //: ① 真问题：醒目、默认展开（启动期的问题不看到，排查方向从第一步就是错的）。
    if (problems.length) {
      var d1 = el("details");
      d1.open = true;
      d1.appendChild(el("summary", null,
        "⚠️ 启动自检发现 " + problems.length + " 条问题（点击收起/展开）"));
      d1.appendChild(_noteList(problems));
      box.appendChild(d1);
    }

    //: ② 功能状态提示：**默认收起**（它们是"让你知道边界"，不是"要你去改什么"）。
    if (notes.length) {
      var d2 = el("details");
      d2.appendChild(el("summary", null,
        "ℹ️ 功能状态说明 " + notes.length + " 条（已开启的功能与它的边界）"));
      d2.appendChild(_noteList(notes));
      box.appendChild(d2);
    }
    return box;
  }

  /* 逐条渲染：``textContent``（不是 innerHTML）—— 原文含换行、也可能含 < >。 */
  function _noteList(items) {
    var ul = el("ul");
    ul.style.margin = "6px 0 0";
    ul.style.paddingLeft = "20px";
    items.forEach(function (t) {
      var li = el("li");
      li.style.whiteSpace = "pre-wrap";
      li.textContent = String(t);
      ul.appendChild(li);
    });
    return ul;
  }

  /* ── 总览（方案 B，v0.68.4）────────────────────────────────────
   *
   * 布局：状态条 → 版本不一致报警 → 启动自检分栏 → 今日四卡 → 需要你处理 →
   *       最近违规 → 群 Top5 → 模型与成本 → 「系统与版本」折叠（版本/服务统计/诊断详情）。
   *
   * 三条硬约束（契约 v0.68.4 §3）：
   *   1) 新字段缺失时**整块不显示**或显示「—」，绝不出现 undefined / NaN / Invalid Date；
   *   2) 违规数包括演练和仅记录，处置成功与失败分别统计。
   *      原始留痕，关闭时显示 —（留痕关闭，未统计）；大模型判定 = 成功 + 失败；
   *   3) 版本/重启说明移入底部折叠；前后端版本不一致的红色报警**仍然可见**。
   */
  async function renderOverview(host) {
    if (activeView && activeView !== "overview") return;
    var generation = navigationGeneration;
    var result = await call("apiGet", "overview");
    if (!currentRender("overview", generation) || result.cancelled) return;
    if (!result.ok) { host.replaceChildren(empty(result.message)); return; }

    var data = result.data && typeof result.data === "object" ? result.data : {};
    function objectOf(value) {
      return value && typeof value === "object" && !Array.isArray(value) ? value : {};
    }
    function arrayOf(value) { return Array.isArray(value) ? value : []; }
    function numberOf(value) {
      if (value === null || value === undefined || value === "" || typeof value === "boolean") return null;
      var parsed = Number(value);
      return isFinite(parsed) ? parsed : null;
    }
    function displayNumber(value) {
      var parsed = numberOf(value);
      return parsed === null ? "—" : String(parsed);
    }
    function goTo(view) {
      navigateToView(view);
    }
    function linkButton(label, view) {
      var button = el("button", { class: "btn btn-sm btn-overview-link", type: "button" }, esc(label));
      button.addEventListener("click", function () {
        goTo(view);
      });
      return button;
    }
    function sectionTitle(title, subtitle) {
      var head = el("div", { class: "overview-section-head" });
      head.appendChild(el("h3", null, esc(title)));
      if (subtitle) head.appendChild(el("div", { class: "muted overview-caption" }, esc(subtitle)));
      return head;
    }

    var today = objectOf(data.today);
    var status = objectOf(data.status);
    var groups = objectOf(status.groups);
    var model = objectOf(status.model);
    var ocr = objectOf(data.ocr);
    var backfill = objectOf(data.backfill);
    var join = objectOf(data.join);
    var todayFailed = !!today.error;
    var bound = numberOf(groups.bound);
    var reviewEnabled = numberOf(groups.review_enabled);
    var localOnly = numberOf(groups.local_only);
    var llmEnabled = numberOf(groups.llm_enabled);
    var reviewDisabled = numberOf(groups.review_disabled);
    var coverageKnown = bound !== null && reviewEnabled !== null;
    var scheduledPaused = numberOf(groups.review_scheduled_pause) || 0;
    var uncovered = coverageKnown ? Math.max(0, bound - reviewEnabled - scheduledPaused) : null;
    var storeReady = data.store_ready === true;
    var archiveEnabled = data.raw_archive_enabled;
    var frontVersion = String(APP_VERSION || "");
    var backendVersion = String(data.version || "").replace(/^v/, "");
    var versionMismatch = !!(frontVersion && backendVersion && frontVersion !== backendVersion);
    var startupProblems = arrayOf(data.startup_problems).filter(function (item) {
      return String(item || "").trim();
    });
    var startupNotes = arrayOf(data.startup_notes).filter(function (item) {
      return String(item || "").trim();
    });
    var noticeResult = { ok: false, data: null };
    var violationResult = { ok: false, data: null };
    var dayStart = numberOf(data.day_start);
    var dayEnd = numberOf(data.day_end);

    var pendingReads = [
      call("apiGet", "notify/status").catch(function () { return { ok: false }; })
    ];
    if (storeReady && dayStart !== null && dayEnd !== null && dayEnd >= dayStart) {
      pendingReads.push(call("apiGet", "violations", {
        limit: 5, offset: 0, group_ref: "", since: dayStart, until: dayEnd, q: ""
      }).catch(function () { return { ok: false }; }));
    }
    var extraResults = await Promise.all(pendingReads);
    if (!currentRender("overview", generation)) return;
    noticeResult = extraResults[0] || noticeResult;
    if (pendingReads.length > 1) violationResult = extraResults[1] || violationResult;
    var notifyStatus = noticeResult.ok ? objectOf(noticeResult.data) : {};

    var content = [];
    var versionBadge = document.getElementById("verBadge");
    if (versionBadge) versionBadge.textContent = String(data.version || "—");
    if (versionMismatch) {
      var mismatch = el("div", { class: "callout overview-alert overview-alert-danger" });
      mismatch.appendChild(el("strong", null, "浏览器页面与插件后端版本不一致。"));
      mismatch.appendChild(el("div", { class: "muted" },
        "页面 " + frontVersion + "，后端 " + String(data.version || "未知") + "。强制刷新浏览器，并确认后端已重启。"));
      content.push(mismatch);
    }

    var statusPanel = el("section", { class: "overview-status" });
    var statusLeft = el("div", { class: "overview-status-main" });
    var stateKind = "unknown";
    var stateTitle = "审核覆盖情况无法确认";
    var stateDetail = "读取群绑定或有效策略状态失败。请稍后刷新确认。";
    if (!storeReady) {
      stateKind = "danger";
      stateTitle = "存储未就绪";
      stateDetail = "插件无法确认今日记录和审核覆盖情况。";
    } else if (coverageKnown && bound === 0) {
      stateKind = "attention";
      stateTitle = "还没有已绑定群";
      stateDetail = "请先绑定需要管理的群，再配置审核策略。";
    } else if (coverageKnown && uncovered > 0) {
      stateKind = "attention";
      stateTitle = uncovered + " 个已绑定群当前未进入审核";
      stateDetail = "未配置策略、群审核开关关闭或全局审核开关关闭，都会使群不进入审核。";
    } else if (coverageKnown && scheduledPaused > 0) {
      stateKind = "ok";
      stateTitle = scheduledPaused + " 个群按计划暂停审核";
      stateDetail = "到达各群的开始时间后，自动恢复审核。";
    } else if (coverageKnown && bound > 0 && reviewEnabled === bound) {
      stateKind = "ok";
      stateTitle = "所有已绑定群均已启用审核";
      stateDetail = "仅本地规则与大模型审核都属于有效审核方式。";
    }
    statusPanel.classList.add("overview-status-" + stateKind);
    statusLeft.appendChild(el("div", { class: "overview-status-mark", "aria-hidden": "true" },
      stateKind === "ok" ? "✓" : (stateKind === "danger" ? "!" : "·")));
    var statusCopy = el("div");
    statusCopy.appendChild(el("div", { class: "overview-eyebrow" }, "审核运行情况"));
    statusCopy.appendChild(el("h2", null, esc(stateTitle)));
    statusCopy.appendChild(el("p", { class: "muted" }, esc(stateDetail)));
    statusLeft.appendChild(statusCopy);
    statusPanel.appendChild(statusLeft);

    var cover = el("div", { class: "overview-coverage" });
    var coverageValue = coverageKnown ? reviewEnabled + " / " + bound : "—";
    cover.appendChild(el("strong", null, esc(coverageValue)));
    cover.appendChild(el("span", { class: "muted" }, "当前审核中 / 已绑定群"));
    statusPanel.appendChild(cover);
    content.push(statusPanel);

    var modeNotes = [];
    if (localOnly !== null && localOnly > 0) modeNotes.push("仅本地规则 " + localOnly + " 群");
    if (llmEnabled !== null && llmEnabled > 0) modeNotes.push("启用大模型审核 " + llmEnabled + " 群");
    var dryGroups = numberOf(groups.dry_run_groups);
    var recordOnlyGroups = numberOf(groups.record_only_groups);
    if (status.dry_run === true) modeNotes.push("全局演练中");
    else if (dryGroups !== null && dryGroups > 0) modeNotes.push("分群演练 " + dryGroups + " 群");
    if (recordOnlyGroups > 0) modeNotes.push("普通违规仅记录 " + recordOnlyGroups + " 群");
    if (scheduledPaused > 0) modeNotes.push("按计划暂停 " + scheduledPaused + " 群");
    if (archiveEnabled === false) modeNotes.push("原始消息留痕未开启");
    if (modeNotes.length) {
      var modeBar = el("div", { class: "overview-mode-note" });
      modeBar.appendChild(el("span", { class: "overview-mode-label" }, "当前模式"));
      modeBar.appendChild(el("span", null, esc(modeNotes.join("　·　"))));
      content.push(modeBar);
    }

    var tasks = [];
    if (ocr.known === true && ocr.any_installed === false) {
      tasks.push({
        severity: 0,
        title: "没有安装 OCR 引擎",
        detail: "所有勾选了 OCR 的规则均不会生效：文字词表、自定义正则和系统内置「18位身份证号防护」都不会执行图片文字识别。请前往「设置 → 图片文字 OCR 引擎」安装。" +
          (ocr.enabled === false ? " 当前 OCR 总开关也处于关闭状态。" : ""),
        view: "settings",
        actionLabel: "前往安装 OCR 引擎"
      });
    } else if (ocr.known === true && ocr.engine_ready === false) {
      var selectedOcr = String(ocr.selected_label || ocr.selected_engine || "当前引擎");
      var installedOcr = arrayOf(ocr.available_engines).join("、");
      tasks.push({
        severity: 0,
        title: "当前选择的 OCR 引擎不可用",
        detail: "已安装引擎：" + (installedOcr || "无") + "。当前选择「" + selectedOcr +
          "」不可用，因此所有勾选了 OCR 的规则仍不会生效。请前往设置切换为已安装引擎，或安装当前选中的引擎。",
        view: "settings",
        actionLabel: "检查 OCR 引擎"
      });
    }
    if (!storeReady) {
      tasks.push({
        severity: 0, title: "数据库当前不可用", detail: "今日记录和状态无法读取，请查看插件启动日志。", view: "settings"
      });
    }
    if (coverageKnown && bound === 0) {
      tasks.push({
        severity: 1, title: "还没有绑定需要管理的群", detail: "尚无群进入审核范围。", view: "groups"
      });
    } else if (coverageKnown && uncovered > 0) {
      tasks.push({
        severity: 0, title: uncovered + " 个已绑定群未进入审核",
        detail: "检查群策略与审核开关。" + (reviewDisabled !== null ? " 当前未启用审核 " + reviewDisabled + " 群。" : ""),
        view: "groups"
      });
    }
    var groupsMissingModel = numberOf(model.groups_missing_judge_model);
    if (llmEnabled > 0 && groupsMissingModel !== null && groupsMissingModel > 0) {
      tasks.push({
        severity: 0,
        title: groupsMissingModel + " 个群已开启大模型审核，但尚未选择判定模型",
        detail: "到「群与绑定」打开对应群的「配置」，为“判定模型”选择一项。列表中的模型由 AstrBot 提供。",
        view: "groups", actionLabel: "检查群配置"
      });
    } else if (llmEnabled > 0 && model.service_ready === false && model.configured === true) {
      tasks.push({
        severity: 0, title: "已配置判定模型，但 AstrBot 未提供可用的模型服务",
        detail: "打开操作台查看模型诊断。模型服务由 AstrBot 提供，需要在 AstrBot 的模型服务中检查连接状态。",
        view: "ops", actionLabel: "查看模型诊断"
      });
    }
    var failedMessages = numberOf(today.disposed_failed_messages);
    if (failedMessages !== null && failedMessages > 0) {
      tasks.push({
        severity: 0, title: "今天有 " + failedMessages + " 条消息处置失败",
        detail: "查看平台返回原因，确认是否需要重新处理。", view: "evidence"
      });
    } else if (failedMessages === null && !todayFailed) {
      var failedActions = today.action_failed;
      var failedActionTotal = 0;
      var failedActionStatsKnown = failedActions !== null
        && typeof failedActions === "object" && !Array.isArray(failedActions);
      if (failedActionStatsKnown) Object.keys(failedActions).forEach(function (key) {
        var value = numberOf(failedActions[key]);
        if (value === null) failedActionStatsKnown = false;
        else failedActionTotal += value;
      });
      if (!failedActionStatsKnown) {
        tasks.push({
          severity: 1, title: "今天的处置结果无法确认",
          detail: "处置统计读取失败或后端尚未提供该数据，请查看动作证据页。", view: "evidence"
        });
      } else if (failedActionTotal > 0) {
        tasks.push({
          severity: 0, title: "今天发现 " + failedActionTotal + " 次动作失败",
          detail: "旧版后端按动作计数，请查看动作证据。", view: "evidence"
        });
      }
    }
    var queued = numberOf(backfill.queued);
    if (queued !== null && queued > 0) {
      tasks.push({
        severity: 1, title: "断网补判队列有 " + queued + " 条待处理消息",
        detail: backfill.oldest_ts ? "最早排队于 " + fmtTime(backfill.oldest_ts) : "网络恢复后会继续处理。",
        view: "settings"
      });
    }
    var pendingJoin = numberOf(join.pending);
    if (pendingJoin !== null && pendingJoin > 0) {
      tasks.push({ severity: 2, title: "有 " + pendingJoin + " 条入群申请待处理", detail: "打开操作台处理申请。", view: "ops" });
    }
    var recipientsMissing = arrayOf(notifyStatus.groups_without_recipients);
    if (recipientsMissing.length) {
      tasks.push({
        severity: 2, title: recipientsMissing.length + " 个群没有配置邮件告警收件人",
        detail: "只有需要接收邮件告警的群才需要补充收件人。", view: "groups"
      });
    }
    tasks.sort(function (a, b) { return a.severity - b.severity; });

    var taskPanel = el("section", { class: "overview-panel overview-tasks" });
    var taskHead = el("div", { class: "overview-section-head" });
    var taskHeading = el("div");
    taskHeading.appendChild(el("h3", null, "需要处理"));
    taskHeading.appendChild(el("div", { class: "muted overview-caption" },
      tasks.length ? "按影响优先排列，点击入口查看详情。" : "当前检查到的状态没有待处理事项。"));
    taskHead.appendChild(taskHeading);
    if (tasks.length) taskHead.appendChild(el("span", { class: "overview-count" }, tasks.length + " 项"));
    taskPanel.appendChild(taskHead);
    if (tasks.length) {
      var taskList = el("div", { class: "overview-task-list" });
      tasks.slice(0, 8).forEach(function (item) {
        var row = el("div", { class: "overview-task overview-task-sev-" + item.severity });
        var copy = el("div");
        copy.appendChild(el("strong", null, esc(item.title)));
        copy.appendChild(el("div", { class: "muted" }, esc(item.detail)));
        row.appendChild(copy);
        row.appendChild(linkButton(item.actionLabel || (item.view === "groups" ? "前往群与绑定" :
          item.view === "evidence" ? "查看动作证据" :
          item.view === "ops" ? "前往操作台" : "查看设置"), item.view));
        taskList.appendChild(row);
      });
      taskPanel.appendChild(taskList);
    } else {
      taskPanel.appendChild(el("div", { class: "overview-task-empty" }, "✓　目前没有待处理事项"));
    }
    content.push(taskPanel);

    var metrics = el("section", { class: "overview-panel overview-metrics" });
    var metricHead = el("div", { class: "overview-section-head" });
    var metricTitle = el("div");
    metricTitle.appendChild(el("h3", null, "今天的处理情况"));
    metricTitle.appendChild(el("div", { class: "muted overview-caption" },
      todayFailed ? "统计读取失败，无法确认数字。" : "服务器本地自然日统计，截止 " + (dayEnd ? fmtTime(dayEnd) : "—") + "。"));
    metricHead.appendChild(metricTitle);
    metricHead.appendChild(el("span", { class: "overview-timezone" }, esc(String(data.day_timezone || "服务器本地时区"))));
    metrics.appendChild(metricHead);
    var metricGrid = el("div", { class: "overview-metric-grid" });
    var metricDefs = [
      {
        label: "入站留痕", value: archiveEnabled === false ? "未开启" : displayNumber(today.received),
        unit: archiveEnabled === false ? "" : "条记录",
        note: archiveEnabled === false ? "当前不统计入站消息总量" : "按写入原始记录的时间统计"
      },
      {
        label: "违规记录", value: displayNumber(todayFailed ? null : today.blocked), unit: "条",
        note: "包含演练和仅记录的违规"
      },
      {
        label: "处置成功", value: displayNumber(todayFailed ? null : today.disposed_ok_messages), unit: "条消息",
        note: numberOf(today.disposed_ok_messages) === null ? "统计暂不可用" : "同一消息只计一次"
      },
      {
        label: "处置失败", value: displayNumber(todayFailed ? null : today.disposed_failed_messages), unit: "条消息",
        note: numberOf(today.disposed_failed_messages) === null ? "统计暂不可用" : "失败原因见动作证据"
      }
    ];
    metricDefs.forEach(function (definition) {
      var card = el("div", { class: "overview-metric" });
      card.appendChild(el("div", { class: "overview-metric-label" }, definition.label));
      var value = el("div", { class: "overview-metric-value" });
      value.appendChild(el("strong", null, esc(definition.value)));
      if (definition.unit) value.appendChild(el("span", { class: "muted" }, esc(definition.unit)));
      card.appendChild(value);
      card.appendChild(el("div", { class: "muted overview-metric-note" }, esc(definition.note)));
      metricGrid.appendChild(card);
    });
    metrics.appendChild(metricGrid);
    content.push(metrics);

    var incidents = el("section", { class: "overview-panel overview-incidents" });
    var incidentHead = el("div", { class: "overview-section-head" });
    var incidentHeading = el("div");
    var violationsData = violationResult.ok ? objectOf(violationResult.data) : {};
    var violationRows = arrayOf(violationsData.rows).filter(function (row) {
      return row && typeof row === "object";
    }).slice(0, 5);
    incidentHeading.appendChild(el("h3", null, "今日违规"));
    incidentHeading.appendChild(el("div", { class: "muted overview-caption" },
      "只显示今日时间范围内的记录；不足 5 条时按实际数量显示。"));
    incidentHead.appendChild(incidentHeading);
    incidentHead.appendChild(el("span", { class: "overview-count" },
      violationResult.ok ? violationRows.length + " 条" : "无法统计"));
    incidents.appendChild(incidentHead);
    if (!violationResult.ok || violationsData.ready === false) {
      incidents.appendChild(el("div", { class: "overview-empty" }, "今日违规记录读取失败，请刷新重试。"));
    } else if (!violationRows.length) {
      incidents.appendChild(el("div", { class: "overview-empty" }, "今天暂无违规记录。"));
    } else {
      var table = el("table", { class: "overview-incident-table" });
      table.appendChild(el("thead", null, "<tr><th>时间</th><th>群</th><th>判定类型</th><th>说明</th></tr>"));
      var body = el("tbody");
      violationRows.forEach(function (item) {
        var row = el("tr");
        row.appendChild(el("td", { class: "overview-incident-time" }, esc(fmtTime(item.ts))));
        row.appendChild(el("td", { class: "overview-incident-group" }, esc(item.label || item.group_ref || "未知群")));
        row.appendChild(el("td", null, esc(item.category_label || item.category || "违规记录")));
        var reason = String(item.reason || "");
        if (reason.length > 60) reason = reason.slice(0, 60) + "…";
        row.appendChild(el("td", { class: "overview-incident-reason" }, esc(reason || "—")));
        body.appendChild(row);
      });
      table.appendChild(body);
      incidents.appendChild(table);
    }
    var incidentFoot = el("div", { class: "overview-panel-foot" });
    incidentFoot.appendChild(el("span", { class: "muted overview-footnote" },
      "统计时段与上方今日概况使用同一服务器本地时间窗口。"));
    incidentFoot.appendChild(linkButton("查看违规记录", "violations"));
    incidents.appendChild(incidentFoot);
    content.push(incidents);

    var diagnostics = el("details", { class: "overview-diagnostics" });
    diagnostics.appendChild(el("summary", null, "诊断信息与启动检查"));
    var diagBody = el("div", { class: "overview-diagnostic-body" });
    var versionLine = el("div", { class: "muted" });
    versionLine.textContent = "插件版本 " + String(data.version || "未知") + " · 后端加载于 " + fmtTime(data.loaded_at);
    diagBody.appendChild(versionLine);
    if (status.platform && status.platform.ready === false && status.platform.reason) {
      diagBody.appendChild(el("div", { class: "muted overview-diagnostic-note" }, esc(status.platform.reason)));
    }
    if (startupProblems.length || startupNotes.length) {
      var sampledAt = numberOf(data.startup_notes_at);
      diagBody.appendChild(el("div", { class: "muted overview-diagnostic-note" },
        "启动检查快照" + (sampledAt ? " · 取样于 " + fmtTime(sampledAt) : "")));
      var startup = startupBlock(startupProblems, startupNotes);
      if (startup) diagBody.appendChild(startup);
    } else {
      diagBody.appendChild(el("div", { class: "muted overview-diagnostic-note" }, "启动检查没有可显示的提示。"));
    }
    diagnostics.appendChild(diagBody);
    content.push(diagnostics);

    host.replaceChildren.apply(host, content);
  }

  /* ── 「群与绑定」标签 ──────────────────────────────────────
   *
   * ⚠️ 这里踩过一个真机 bug，修法务必保留：
   *
   * 生成绑定码之后**不能整块重渲染** —— `host.replaceChildren()` 会把刚显示出来
   * 的码**一起冲掉**，用户看到码闪一下就消失，表现为"我的绑定码显示在哪里？"。
   *
   * 现在的做法：
   *   1. 最近一次生成的码存在模块级状态 `groupsPanel` 里；
   *   2. 码面板由 `paintCode()` **从状态**渲染 —— 切标签、重渲染都能恢复；
   *   3. 生成 / 撤销之后只刷新**表格区**，不碰工具栏与码面板。
   */

  var groupsPanel = { node: null, code: "", label: "", tableHost: null, capsHost: null, templateHost: null };

  /* 「确认撤销？」的当前持有者 —— 一次只允许一行处于待确认状态。
   *
   * ⚠️ **刻意不设超时**。第一版给了一个 4 秒自动收回，结果是：
   * 用户看完"确认撤销？"再抬手点第二下时状态已经过期，
   * 第二次点击只是**重新上膛** —— 用户又一次觉得"点了没反应"。
   * 把确认做成"要抢时间"的交互本身就是缺陷。
   *
   * 现在的收回时机是可预期的：点别的行、或表格刷新（生成/撤销/切标签）。
   */
  var armedButton = null;

  //: 当前展开着配置表单的记录（`record_id`）；空串表示都收起。
  var openConfigFor = "";

  //: 词表页状态（新词表系统）：选中哪份表（list_id）/ 词条分页 / 搜索 / 编辑哪个。
  var wordsState = {
    list_id: 0, offset: 0, limit: 50, query: "", importHint: "",
    editing: 0,   // 正在编辑的 list_id；-1 = 正在新建；0 = 没在编辑
    entriesFor: 0, // 正在看词条的 list_id；0 = 没展开
    //: 匹配档位下拉的选项与全局默认（由后端 `words/lists` 给；前端不另抄一份中文档位名）。
    levelOptions: [], defaultLevel: 0
  };

  /* 测试页状态：**必须记住**上次选的模式。
   *
   * ⚠️ 为什么这不是"体验优化"而是**必须**：两种模式的结论含义相反 ——
   * 「只测判定」绕过范围/豁免/未配置门，回答"这条内容会不会被判违规"；
   * 「完整策略模拟」照跑这些门，回答"这条消息进群会怎么处理"。
   * 若不记住，用户选「模拟」→ 看到结果 → 改文案再点一次 → 模式**已悄悄回到**
   * 「只测判定」，他会拿"绕过三道门"的结论去理解"进群会怎样" —— 得出**相反**的
   * 结论，而这正是本页最容易害人的地方。**静默的语义漂移**比报错更糟。
   *
   * 双保险：① 这里记住；② 结果区顶部**始终写出"本次模式：…"**（见
   * selftestModeBannerOf）—— 将来即便有人把这个状态删了，用户也还能看见
   * 自己实际跑的是哪一种。
   */
  var selftestState = { mode: "judge" };

  function disarmButton() {
    if (armedButton) {
      armedButton.node.textContent = armedButton.restore;
      armedButton = null;
    }
  }

  /* 二次确认：第一次点击只是"上膛"，返回 true 表示"这一次可以执行了"。
   *
   * 撤销与移除共用同一份"待确认"状态 —— 一次只允许一个按钮处于待确认，
   * 点别的按钮会自动把上一个收回。 */
  function armed(btn, confirmText, restoreText) {
    if (armedButton && armedButton.node === btn) {
      disarmButton();
      return true;
    }
    disarmButton();
    armedButton = { node: btn, restore: restoreText };
    btn.textContent = confirmText;
    return false;
  }

  /* 行内操作的结果 —— 就地显示，**原样带出平台给的原因**。
     为什么不用横幅：横幅在页顶，用户点的是表格里某一行，
     结果跑到页面另一端会让人以为"没反应"。这里紧贴按钮。 */
  function showRowResult(cell, btn, res) {
    var data = (res && res.data) || res || {};
    var ok = !!data.ok;
    var box = el("div", { class: "opresult " + (ok ? "ok" : "bad"),
                          style: "margin-top:4px;max-width:220px" });
    var text = (ok ? "✅ " : "❌ ") +
      (data.detail || (ok ? "已撤回" : "撤回失败"));
    if (!ok && data.code) text += "（" + data.code + "）";
    // hint 是给人看的解释（例如"平台说已超出撤回时限"），必须显示出来
    if (!ok && data.hint) text += "\n" + data.hint;
    box.textContent = text;
    // 插在按钮**之后**（不是替换 cell）—— 按钮得留着让用户重试
    var old = cell.querySelector(".opresult");
    if (old) old.remove();
    cell.appendChild(box);
    setTimeout(function () { if (box.parentNode) box.remove(); }, 9000);
  }

  function fmtRemain(ts) {
    if (!ts) return "";
    var left = Math.round(Number(ts) - Date.now() / 1000);
    if (!isFinite(left)) return "";
    if (left <= 0) return "已过期";
    if (left < 60) return "剩余 " + left + " 秒";
    return "剩余 " + Math.max(1, Math.floor(left / 60)) + " 分钟";
  }

  /* 复制到剪贴板 —— **全文件只有这一个实现**。
     ⚠️ 2026-10-05 踩过：我在文件前部又写了一个同名 copyText。
     JS 里函数声明**后定义者赢**，于是新写的那个整段成了死代码；
     而验证脚本按"第一个匹配"抽取源码 —— 抽到的正是那段死代码，
     **测试全绿，生效的却是另一个**。当时靠顺手 grep 同名函数才发现。
     现在 _phash_lab/static_check.py 对 JS 也做同名覆盖检查（Python 那份此前已有）。

     三级降级，**每一级失败都要让用户看见**：
       ① navigator.clipboard.writeText
       ② document.execCommand("copy")（临时 textarea，兼容旧内核）
       ③ 选中那段文字并提示"请按 Ctrl+C"
     ⚠️ 面板沙箱缺 allow-modals ⇒ confirm()/alert() 恒无效，
     所以反馈一律走**元素自身的文字与 class 变化**，不用弹窗。 */
  function copyText(text, node) {
    var original = node.textContent;
    function flash(msg, ok) {
      node.textContent = msg;
      if (node.classList) {
        node.classList.remove("copied", "copyfail");
        node.classList.add(ok ? "copied" : "copyfail");
      }
      setTimeout(function () {
        node.textContent = original;
        if (node.classList) node.classList.remove("copied", "copyfail");
      }, 1500);
    }
    function selectNode() {
      try {
        var range = document.createRange();
        range.selectNodeContents(node);
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      } catch (e) { /* 连选中都不行（极端环境）；下面的文字提示仍然会出现 */ }
    }
    function fallback() {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "readonly");
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        var ok = !!(document.execCommand && document.execCommand("copy"));
        document.body.removeChild(ta);
        if (ok) { flash("已复制 ✓", true); return; }
      } catch (e) { /* 落到 ③ */ }
      selectNode();
      flash("请按 Ctrl+C", false);
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(
          function () { flash("已复制 ✓", true); },
          function () { fallback(); }        // 权限被拒 → 降级，不是失败
        );
        return;
      }
    } catch (e) { /* 某些内核在无权限时同步抛 → 降级 */ }
    fallback();
  }

  function paintCode(panel) {
    if (panel) groupsPanel.node = panel;
    var host = groupsPanel.node;
    if (!host) return;
    if (!groupsPanel.code) {
      host.hidden = true;
      host.replaceChildren();
      return;
    }
    host.hidden = false;
    var copyBtn = el("button", { class: "btn btn-sm", type: "button" }, "复制绑定码");
    copyBtn.addEventListener("click", function () { copyText(groupsPanel.code, copyBtn); });
    var box = el("div", { class: "callout" },
      "<div><strong>绑定码已生成</strong>（备注：" + esc(groupsPanel.label) + "）</div>" +
      '<div class="codebox" style="margin:8px 0">' + esc(groupsPanel.code) + "</div>" +
      '<div class="muted" style="font-size:12px">把这串码发到<b>目标群</b>里（用哪个账号都行），' +
      "机器人认出后自动绑定。有效期有限，过期请重新生成。</div>");
    box.appendChild(copyBtn);
    host.replaceChildren(box);
  }

  /* 群名称一格：名称 + 人数 + 机器人群内角色。
   * 名称拿不到时**不显示红叉**，而是说明为什么（多半是平台没开白名单）。 */
  function groupNameCell(g) {
    if (g.name_known) {
      var extra = [];
      if (Number(g.member_num) > 0) extra.push(Number(g.member_num) + " 人");
      if (g.member_role_label) extra.push("机器人：" + g.member_role_label);
      return "<strong>" + esc(g.name) + "</strong>" +
        (extra.length
          ? ' <span class="muted" style="font-size:11px">' + esc(extra.join(" · ")) + "</span>"
          : "");
    }
    if (!g.can_configure) return '<span class="muted">—（还没绑定到群）</span>';
    var tag = g.meta_code === "not_enabled" ? "tag-warn" : "tag";
    var label = g.meta_code === "not_enabled" ? "平台未开通" : "未知";
    return '<span class="tag ' + tag + '">' + esc(label) + "</span>";
  }

  /* 「QQ 开放平台能给到哪些消息」—— 用户点名要看的东西：
   *   > 「绑定之后，把QQ开放平台能获取到的消息都显示出来。」
   *
   * 两块表：**读得到的**（审核的输入）与**给不到的**（连同原因）。
   * 内容全部来自后端，后端又必须与真实的提取代码对得上（那边有契约测试），
   * 所以这里不会出现"文档说有、代码里没有"的字段。 */
  function renderCapabilities(host, data) {
    if (!host) return;
    var can = validRows(data && data.message_capabilities);
    var cannot = validRows(data && data.unavailable_capabilities);
    if (!can.length && !cannot.length) { host.replaceChildren(); return; }

    var nodes = [];
    if (can.length) {
      var t1 = el("table");
      t1.appendChild(el("thead", null, "<tr><th>内容</th><th>字段</th><th>说明</th></tr>"));
      var b1 = el("tbody");
      can.forEach(function (c) {
        b1.appendChild(el("tr", null,
          "<td><strong>" + esc(c.label) + "</strong></td>" +
          "<td><code>" + esc(c.field) + "</code></td>" +
          '<td class="muted">' + esc(c.note) + "</td>"));
      });
      t1.appendChild(b1);
      var readableScroll = el("div", { class: "table-scroll" });
      readableScroll.appendChild(t1);
      nodes.push(readableScroll);
    }
    if (cannot.length) {
      nodes.push(el("h3", null, "平台给不到的"));
      var t2 = el("table");
      t2.appendChild(el("thead", null, "<tr><th>内容</th><th>原因</th></tr>"));
      var b2 = el("tbody");
      cannot.forEach(function (c) {
        b2.appendChild(el("tr", null,
          "<td><strong>" + esc(c.name) + "</strong></td>" +
          '<td class="muted">' + esc(c.reason) + "</td>"));
      });
      t2.appendChild(b2);
      var unavailableScroll = el("div", { class: "table-scroll" });
      unavailableScroll.appendChild(t2);
      nodes.push(unavailableScroll);
    }
    nodes.push(helpTip(
      "可读取能力与审核开关分别配置。卡片审核在设置中配置，图片黑名单在内容黑名单中配置，链接随消息正文审核。",
      "查看平台能力与审核范围说明"));
    var details = el("details", { class: "capabilities-details" });
    details.appendChild(el("summary", null,
      "平台消息能力 · 可读取 " + can.length + " 项 · 暂不提供 " + cannot.length + " 项"));
    var content = el("div", { class: "capabilities-content" });
    nodes.forEach(function (node) { content.appendChild(node); });
    details.appendChild(content);
    host.replaceChildren(details);
  }

  /* 「生效的机器人」—— 回答用户那个问题：
   *   > 「AstrBot 本身可以创建多个 QQ 开放平台的机器人，那我们的插件怎么识别
   *   >   到底在哪个机器人上生效呢？」
   *
   * 只有勾选的实例，插件才会处理它的消息（含群守卫命令）；一个都没勾 = 完全不工作。
   * 数据来自后端 `platform_instances`（只含 id / 类型 / appid / 备注，**无机密**）。 */
  function renderRobotsBlock(host, data) {
    if (!host) return;
    var instances = validRows(data && data.platform_instances);
    var enabled = Array.isArray(data && data.enabled_platform_ids) ? data.enabled_platform_ids : [];
    if (!instances.length) {
      /* 一个实例都列不出来时**不能**把区块清空：
       * AstrBot 的 load_platform 对 enable:false 的平台直接 return
       * （源码 astrbot/core/platform/manager.py），它根本不会进 platform_insts。
       * 于是"机器人在 AstrBot 里被停用"时这里就是一个实例都没有 ——
       * 清空区块会让用户看到一片空白，而启动自检又让他"来这里勾选"，
       * 指向一个界面上不存在的东西。所以如实说明 + 给出下一步。
       * ⚠️ 这里的文案必须与 features/startup_checks._empty_scope_hint 保持一致。 */
      groupsPanel.robotWarn = null;
      var unavailable = uiPanel("生效机器人", helpTip(
        "先在 AstrBot 的平台设置中启用 QQ 开放平台机器人，再重启 AstrBot。被停用的平台不会加载。",
        "查看机器人接入说明"));
      unavailable.body.appendChild(el("div", { class: "ui-status-strip fwarn" },
        "没有已启用的 QQ 开放平台机器人，插件目前不会处理消息。"));
      host.replaceChildren(unavailable.panel);
      return;
    }

    var robotPanel = uiPanel("生效机器人", helpTip(
      "只有勾选的实例会由 N-Guard 处理消息和群守卫命令。新接入的实例默认关闭，需在这里勾选。",
      "查看生效机器人说明"
    ));
    robotPanel.body.classList.add("ui-stack");
    var nodes = [];
    groupsPanel.robotWarn = null;
    if (!enabled.length) {
      // ★ 一个都没启用时给红色警告 —— 否则用户只会看到"什么都不响应"
      var warn = el("p", { class: "hint fdesc", style: "color:var(--danger)" },
        "⚠️ 插件目前不会处理任何消息（没有启用任何机器人）。");
      groupsPanel.robotWarn = warn;
      nodes.push(warn);
    }
    var box = el("div", { class: "robotlist" });
    instances.forEach(function (inst) {
      var cb = el("input", { type: "checkbox" });
      cb.setAttribute("data-platform-id", String(inst.id));
      cb.checked = enabled.indexOf(inst.id) >= 0;
      var item = el("label", { class: "robotitem" });
      var text = inst.description
        ? String(inst.description) + "（" + String(inst.id) + "）"
        : String(inst.id);
      if (inst.appid) text += " · AppID " + String(inst.appid);
      item.appendChild(wrapBooleanChoice(cb));
      item.appendChild(el("span", null, esc(text)));
      box.appendChild(item);
    });
    nodes.push(box);

    var status = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" },
      "保存机器人");
    saveBtn.addEventListener("click", async function () {
      var picked = [];
      box.querySelectorAll("input").forEach(function (c) {
        if (c.checked) picked.push(String(c.getAttribute("data-platform-id")));
      });
      saveBtn.disabled = true;
      status.textContent = "保存中…";
      // 走**已有的** settings/save，不新造写接口。
      var res = await call("apiPost", "settings/save", {
        values: { enabled_platform_ids: picked }
      });
      saveBtn.disabled = false;
      if (!res.ok) { status.textContent = "保存失败：" + res.message; return; }
      var failed = (res.data && res.data.failed) || {};
      if (Object.keys(failed).length) {
        status.textContent = "未生效：" +
          failuresText(failed, res.data && res.data.failed_detail);
        return;
      }
      // 启用之后红色警告就该消失 —— 就地移除，不整块重渲染
      // （重渲染会把下面那句"已保存…"一起冲掉）。
      if (picked.length && groupsPanel.robotWarn && groupsPanel.robotWarn.parentNode) {
        groupsPanel.robotWarn.parentNode.removeChild(groupsPanel.robotWarn);
        groupsPanel.robotWarn = null;
      }
      status.textContent = picked.length
        ? ("已保存：启用 " + picked.length + " 个机器人。")
        : "已保存：已停用全部机器人（插件不会处理任何消息）。";
    });
    var bar = el("div", { class: "ui-actions" });
    bar.appendChild(saveBtn);
    /* 一键清除复读缓存。
     *
     * 判定依据（提示词 / 阈值 / 词表 / 黑名单）一变，旧的"判定通过"缓存就过期成了错的
     * —— 同样的内容会被当成"已判过、不违规"直接略过，新依据永远不生效。
     * 绝大部分路口已在保存时自动清（见 drop_dedup_cache 的调用点），
     * 但总会有没枚举到的情形，人需要一个"直接重来"的出口。 */
    var clearCacheBtn = el("button", { class: "btn btn-sm", type: "button" },
      "清除复读缓存");
    clearCacheBtn.addEventListener("click", async function () {
      // ⚠️ 面板跑在 bridge 的 iframe 里，**不能用** window.confirm
      // （模态框会被吞掉，按钮看起来"点了没反应"）—— 契约测试也明令禁止。
      // 清缓存是**非破坏性**的（只让内容重新送审，不改任何配置），
      // 所以用"两步确认"而不是弹框。
      clearCacheBtn.disabled = true;
      var res = null;
      try {
        res = await call("apiPost", "cache/clear", {});
      } catch (err) {
        res = null;
      }
      clearCacheBtn.disabled = false;
      if (!res || !res.ok) {
        status.textContent = "清除缓存失败：" +
          ((res && res.message) ? res.message : "请求未成功，请看插件日志。");
        return;
      }
      var n = (res.data && typeof res.data.cleared === "number")
        ? res.data.cleared : "?";
      status.textContent = "已清除 " + n + " 条复读缓存；这些内容下次出现会重新送审。";
    });
    bar.appendChild(clearCacheBtn);
    bar.classList.add("ui-panel-footer");
    robotPanel.panel.appendChild(bar);
    nodes.push(status);
    nodes.forEach(function (node) { robotPanel.body.appendChild(node); });
    host.replaceChildren(robotPanel.panel);
  }

  async function refreshGroupTable(host) {
    var configHost = el("div", { class: "ui-stack ui-group-config-host" });
    var generation = navigationGeneration;
    if (activeView && activeView !== "groups") return;
    // 表格要重铺了，待确认状态跟着作废（否则会指向一个已经脱离文档的按钮）
    disarmButton();
    groupsPanel.tableHost = host;
    // 模型下拉的选项要先拿到再渲染表单 —— 否则 select 会退化成"还没有配置任何模型"
    await loadProviders();
    if (!currentRender("groups", generation)) return;
    var r = await call("apiGet", "groups");
    if (!currentRender("groups", generation) || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var data = r.data || {};
    var rows = validRows(data.groups);
    // 只有一个实例时不加「机器人」列（每行都相同 = 纯噪声）。
    groupsPanel.multiInstance = Boolean(data.multi_instance);
    // 群表格**上方**的默认模板：即使一个群都还没绑也要能设，所以放在提前返回之前
    renderRobotsBlock(groupsPanel.robotHost, data);
    renderTemplateBlock(groupsPanel.templateHost, data);
    renderCapabilities(groupsPanel.capsHost, data);
    if (!rows.length) {
      host.replaceChildren(empty("还没有绑定。用上面的表单生成一个绑定码。"));
      return;
    }
    var table = el("table");
    table.appendChild(el("thead", null,
      "<tr><th>备注</th><th>群名称</th><th>自填群号</th><th>状态</th><th>群标识</th>" +
      (groupsPanel.multiInstance ? "<th>机器人</th>" : "") +
      "<th>本群配置</th><th></th></tr>"));
    var tb = el("tbody");
    rows.forEach(function (g) {
      var tagClass = g.status === "bound" ? "tag-ok"
        : (g.status === "pending" ? (g.expired ? "tag-danger" : "tag-warn") : "tag");
      var note = g.status === "pending" ? fmtRemain(g.expires_at) : "";
      var tr = el("tr", null,
        "<td><strong>" + esc(g.label) + "</strong></td>" +
        "<td>" + groupNameCell(g) + "</td>" +
        "<td>" + (g.declared_no
          ? esc(g.declared_no) + ' <span class="tag" title="用户自填，平台不验证">自填</span>'
          : '<span class="muted">—</span>') + "</td>" +
        '<td><span class="tag ' + tagClass + '">' + esc(g.status_label || g.status) + "</span>" +
        (note ? ' <span class="muted" style="font-size:11px">' + esc(note) + "</span>" : "") + "</td>" +
        "<td>" + (g.group_ref
          ? "<code class=\"copiable\" title=\"点击复制完整标识\">" + esc(g.group_ref) + "</code>"
          : '<span class="muted">—（还没绑定到群）</span>') + "</td>" +
        // 多实例时才有的「机器人」列 —— 回答"这个群属于哪个机器人"。
        // 历史记录（platform_id 为空）由后端给「未知（历史记录）」，不猜。
        (groupsPanel.multiInstance
          ? "<td>" + (g.platform_label
            ? '<span class="tag">' + esc(g.platform_label) + "</span>"
            : '<span class="muted">—</span>') + "</td>"
          : "") +
        "<td>" + configSummary(g) + "</td>" +
        "<td></td>");

      /* 同一个群绑了不止一遍时的**如实提示**（用户问过："那我改配置的时候
       * 哪一套生效？"）。只在确实有多条时显示 —— 正常群不加噪声。
       *
       * config_note 是答案：配置按 group_ref 保存，改哪一条都是改同一份。
       * duplicate_hint 说明现状：撤销一条不会解除绑定，群仍会继续审核。 */
      if (g.duplicate_hint) {
        var dupBox = el("div", { class: "hint", style: "margin:2px 0 0" });
        dupBox.textContent = String(g.duplicate_hint);
        if (g.config_note) {
          var cnLine = el("div", { class: "hint", style: "margin:2px 0 0;color:var(--warn)" });
          cnLine.textContent = String(g.config_note);
          dupBox.appendChild(cnLine);
        }
        tr.children[0].appendChild(dupBox);
      }

      /* 群名称那一格：取一次就要说清"成没成、为什么没成"。
       *
       * 平台这个接口是**白名单**才开的（错误码 11253），所以"取不到"
       * 是常见且正常的状态 —— 界面必须给人话解释，不能显示成一个红叉，
       * 更不能什么都不说（那就是静默失效）。 */
      var nameCell = tr.children[1];
      var metaRow = el("div", { class: "hint", style: "margin:2px 0 0" });
      nameCell.appendChild(metaRow);
      if (g.meta_hint) metaRow.textContent = g.meta_hint;
      if (g.recv_msg_hint) {
        var recv = el("div", { class: "hint", style: "margin:2px 0 0" });
        recv.textContent = "接收设置：" + g.recv_msg_hint;
        if (g.recv_msg_setting && g.recv_msg_setting !== "all") {
          recv.classList.add("fdesc");
          recv.style.color = "var(--warn)";
        }
        nameCell.appendChild(recv);
      }
      if (g.can_fetch_meta) {
        var fetchBtn = el("button", { class: "btn btn-sm", type: "button" },
          g.name_known ? "重新取群信息" : "取群信息");
        fetchBtn.setAttribute("title", "向 QQ 开放平台查询本群名称与机器人群内状态");
        fetchBtn.addEventListener("click", async function () {
          fetchBtn.disabled = true;
          metaRow.textContent = "查询中…";
          var res = await call("apiPost", "groups/info", { record_id: g.record_id });
          fetchBtn.disabled = false;
          if (!res.ok) { metaRow.textContent = "取群信息失败：" + res.message; return; }
          var d = res.data || {};
          if (d.cached) {
            // 如实说清"这不是刚查的" —— 平台限频 30 次/分钟，
            // 同一群 60 秒内复用上次结果；假装刚查过就是假成功。
            metaRow.textContent = "用的是 " + Math.round(Number(d.age_seconds || 0)) +
              " 秒前的结果（同一群 60 秒内不重复请求平台）。";
          }
          await refreshGroupTable(host);
        });
        nameCell.appendChild(fetchBtn);
      }

      var cell = tr.children[tr.children.length - 1];
      var configBtn = el("button", { class: "btn btn-sm", type: "button" }, "配置");
      if (!g.can_configure) {
        // 待绑定的记录还没有「群」这个东西，无处可配 —— 禁用并说明原因
        configBtn.disabled = true;
        configBtn.setAttribute("title", "这条还没落到具体群：先在目标群里发一次绑定码，绑定后再回来配置");
        configBtn.textContent = "配置（待绑定）";
      } else {
        configBtn.addEventListener("click", function () {
          openConfigFor = (openConfigFor === g.record_id) ? "" : g.record_id;
          refreshGroupTable(host);
        });
      }
      cell.appendChild(configBtn);

      /* ⚠️ 已撤销的行**不能再撤**，按钮要禁用 —— 但必须让人一眼看出"它不能点"。
       *
       * 这一条踩过真机：第一版把按钮禁用了，却**没做任何视觉区分**，
       * 于是用户点了没反应 → 直接得出"撤销按钮还是不管用"的结论。
       * 一个看起来能点、实际点不动的按钮，比一个报错的按钮更糟。
       *
       * 现在的做法：文案直接写成「已撤销」（不再冒充可点），加 title 说明原因，
       * 并靠 CSS 的 `.btn:disabled` 置灰。
       */
      var revokeBtn = el("button", { class: "btn btn-sm btn-danger", type: "button" }, "撤销");
      if (g.status === "revoked") {
        revokeBtn.disabled = true;
        revokeBtn.textContent = "已撤销";
        revokeBtn.setAttribute("title", "这条已经是撤销状态，没有可撤销的东西了");
      } else if (!g.record_id) {
        revokeBtn.disabled = true;
        revokeBtn.textContent = "不可撤销";
        revokeBtn.setAttribute("title", "这条记录缺少内部标识，无法撤销");
      }
      cell.appendChild(revokeBtn);
      var btn = revokeBtn;

      /* 已失效的记录给一个**清理入口**。
       *
       * 为什么需要：撤销是**终态**（保留审计痕迹），所以撤销过的行不会消失。
       * 没有移除入口的话，测几次之后列表里全是"已撤销"的死行 ——
       * 既点不动也删不掉，看起来就像面板坏了。
       *
       * 只对**非 bound** 的行开放：生效中的绑定必须先撤销（那是显式动作），
       * 直接删等于悄悄解绑 —— 那个群会立刻变回"未配置→不审核"。
       */
      if (g.status !== "bound" && g.record_id) {
        var removeBtn = el("button", { class: "btn btn-sm", type: "button" }, "移除");
        removeBtn.setAttribute("title", "把这条记录从列表里删掉（撤销是终态，不会自动消失）");
        removeBtn.addEventListener("click", async function () {
          if (!armed(removeBtn, "确认移除？", "移除")) return;
          removeBtn.disabled = true;
          var res = await call("apiPost", "bindings/delete", { record_id: g.record_id });
          if (!res.ok) {
            removeBtn.disabled = false;
            banner("移除失败：" + res.message, "error");
            return;
          }
          var removed = Number((res.data && res.data.removed) || 0);
          banner(removed ? "已移除「" + g.label + "」。" : "没有可移除的记录。");
          await refreshGroupTable(host);
        });
        cell.appendChild(removeBtn);
      }
      /* ⚠️ 撤销的二次确认**不能用 `confirm()`** —— 这一条踩过真机：
       *
       * AstrBot 把插件页面放进 `sandbox="allow-scripts allow-forms allow-downloads"`
       * 的 iframe 里，**没有 `allow-modals`**。按 HTML 规范，沙箱缺少该关键字时
       * `window.confirm()` **直接返回 false**（只在控制台留一条提示）。
       * 于是 `if (!confirm(...)) return;` 会在**发出请求之前**就退出 ——
       * 用户看到的正是"撤销按钮点了完全没用"，而且连一个网络请求都没发出去。
       *
       * 现在改成**按钮自身的两步确认**：第一次点击变成「确认撤销？」，再点一次才执行。
       * 不依赖任何弹窗能力，在沙箱 iframe 里同样有效，也不限时。
       */
      btn.addEventListener("click", async function () {
        // 第一次点击只上膛，第二次才真的执行（不用 confirm：沙箱 iframe 里它恒为 false）
        if (!armed(btn, "确认撤销？", "撤销")) return;
        btn.disabled = true;
        // 传 record_id：按备注撤会一次带走所有同名记录
        var res = await call("apiPost", "bindings/revoke", {
          record_id: g.record_id, label: g.label
        });
        if (!res.ok) {
          btn.disabled = false;
          banner("撤销失败：" + res.message, "error");
          return;
        }
        var removed = Number((res.data && res.data.removed) || 0);
        // 如实反馈：撤销 0 条就说 0 条（禁止假成功）
        banner(removed
          ? "已撤销「" + g.label + "」（" + removed + " 条）。"
          : "未产生变化：「" + g.label + "」可能已经是撤销状态。");
        // 撤销后旧码就是废码了，留在页面上会误导人往群里发
        groupsPanel.code = "";
        paintCode();
        await refreshGroupTable(host);
      });
      tb.appendChild(tr);
      if (openConfigFor && openConfigFor === g.record_id && g.can_configure) {
        configHost.appendChild(buildConfigRow(g, host));
      }
    });
    table.appendChild(tb);
    var listing = uiPanel("群绑定");
    var scroll = el("div", { class: "table-scroll" });
    scroll.appendChild(table);
    listing.body.appendChild(scroll);
    if (configHost.children.length) {
      listing.body.appendChild(configHost);
    }
    host.replaceChildren(listing.panel);
  }

  /* ── 通用字段渲染（设置页与群配置页共用）──────────────────────
   *
   * 字段清单**由后端给出**，前端只管按 `kind` 渲染控件 —— 加一个可配项
   * 不需要改这里。这是"零硬编码"约定的一部分。
   *
   * 后端契约（两处形状已统一）：
   *   { key | name, label, kind, options:[{value,label}], value, description?,
   *     min?, max?, secret?, is_set?, restart_required?, group?, advanced?, section? }
   *   kind ∈ bool | int | float | text | multiline | list | choice | multi | provider
   *
   * 用户点名的两条都在这里落地：
   *   > 「为什么不直接用下拉菜单找在 AstrBot 里面已经添加的模型？」
   *   > 「为什么不直接提供勾选框来勾选，要用英文参数来代替？」
   * 前者是 kind=provider，后者是 kind=multi。**英文取值不再出现在界面上**。
   */

  var providersState = { loaded: false, items: [], error: "" };

  async function loadProviders() {
    if (providersState.loaded) return providersState;
    var r = await call("apiGet", "providers/list");
    providersState.loaded = true;
    if (!r.ok) { providersState.error = r.message; return providersState; }
    providersState.items = validRows(r.data && r.data.providers);
    return providersState;
  }

  function splitMulti(value) {
    if (Array.isArray(value)) return value.map(String);
    return String(value === null || value === undefined ? "" : value)
      .split(",").map(function (s) { return s.trim(); }).filter(Boolean);
  }

  function textOf(value) {
    if (value === null || value === undefined) return "";
    if (Array.isArray(value)) return value.join("\n");
    return String(value);
  }

  /* 返回 { name, line, read }：read() 把控件当前值取成**后端要的字符串/布尔**。
   * 取值一律显式，不做乐观更新 —— 保存后由后端回报真实结果。 */
  function renderField(f, role) {
    f = f && typeof f === "object" ? f : {};
    var name = String(f.key || f.name || "");
    var kind = String(f.kind || "text");
    var options = validRows(f.options);
    var node;
    var read;
    //: 数字项"超过建议值"的即时提醒节点 + 重算函数（只有 int/float 会填）。
    var overHint = null;
    var syncOverLater = null;

    if (kind === "bool") {
      node = el("input", { type: "checkbox" });
      node.classList.add("fb");
      node.checked = isOn(f.value);
      read = function () { return node.checked ? "1" : "0"; };

    } else if (kind === "multi") {
      // 勾选框组：值用逗号连接的字符串回传（后端按逗号解析）
      node = el("div", { class: "checks" });
      var picked = splitMulti(f.value);
      var boxes = [];
      options.forEach(function (opt) {
        var cb = el("input", { type: "checkbox" });
        cb.value = String(opt.value);
        cb.checked = picked.indexOf(String(opt.value)) >= 0;
        var lab = el("label");
        lab.appendChild(cb);
        lab.appendChild(el("span", null, esc(opt.label || opt.value)));
        node.appendChild(lab);
        boxes.push(cb);
      });
      read = function () {
        return boxes.filter(function (b) { return b.checked; })
          .map(function (b) { return b.value; }).join(",");
      };

    } else if (kind === "provider_chain") {
      /* 有序的模型列表（判定模型的降级顺序）。
       *
       * 为什么不能复用 `multi` 的勾选框组：**顺序有语义**。
       * 「先便宜后贵」是整个功能的意义所在，而勾选框组的顺序是 DOM 顺序、
       * 用户改不了、后端也看不到 —— 那样等于把用户配的优先级丢掉。
       *
       * 为什么不能只给一个逗号分隔的输入框：模型 id 形如
       * `provider-x/model-y`，手抄必错，而且抄错了
       * 要看日志才发现（本项目已经因为"要求用户搬运不可读长串"踩过坑）。
       *
       * ⚠️ 2026-10-15：这里原本写的是一串**实际存在**的模型 id（有人真在用它）。
       * 举"形状"的例子**永远要用明显虚构的值** —— 拿真值当例子，
       * 等于把真值抄进了要发出去的产物（本项目踩过两次）。
       *
       * ⚠️ 模型清单读不到时**绝不把已配的值丢掉**：值不在清单里就以
       * 「（不在当前模型清单里）」的形式照样显示出来。让人看见一个可疑值，
       * 好过让它从界面上凭空消失（那会让人以为"我没配过"）。
       */
      node = el("div", { class: "chain" });
      var rowsBox = el("div", { class: "chainrows" });
      var addBtn = el("button", { class: "btn btn-sm", type: "button" },
        "＋ 添加备用模型");
      node.appendChild(rowsBox);
      node.appendChild(addBtn);

      var chain = splitMulti(f.value);

      // 行内小按钮。disabled 的用 `disabled` 属性（不是靠样式），
      // 这样"第一项不能上移"是**真的点不动**，而不是"点了没反应"。
      var chainBtn = function (text, enabled, title, onClick) {
        var btn = el("button", { class: "btn btn-sm chainbtn", type: "button", title: title },
          esc(text));
        if (!enabled) btn.setAttribute("disabled", "disabled");
        btn.addEventListener("click", function () {
          if (enabled) onClick();
        });
        return btn;
      };

      function fillChainSelect(sel, value) {
        var known = Object.create(null);
        providersState.items.forEach(function (p) { known[String(p.id)] = true; });
        sel.replaceChildren();
        sel.appendChild(el("option", { value: "" }, "（选一个模型）"));
        if (value && !known[value]) {
          sel.appendChild(el("option", { value: value },
            esc(value) + "（不在当前模型清单里）"));
        }
        providersState.items.forEach(function (p) {
          sel.appendChild(el("option", { value: String(p.id) }, esc(p.label || p.id)));
        });
        sel.value = value || "";
      }

      function chainRow(value, index) {
        var row = el("div", { class: "chainrow" });
        row.appendChild(el("span", { class: "chainno" }, String(index + 1)));
        var sel = el("select");
        fillChainSelect(sel, value);
        sel.addEventListener("change", function () { chain[index] = String(sel.value); });
        row.appendChild(sel);
        row.appendChild(chainBtn("↑", index > 0, "上移（顺序即优先级）", function () {
          var tmp = chain[index - 1];
          chain[index - 1] = chain[index];
          chain[index] = tmp;
          rebuildChain();
        }));
        row.appendChild(chainBtn("↓", index < chain.length - 1, "下移", function () {
          var tmp = chain[index + 1];
          chain[index + 1] = chain[index];
          chain[index] = tmp;
          rebuildChain();
        }));
        row.appendChild(chainBtn("✕", true, "从降级链里移除", function () {
          chain.splice(index, 1);
          rebuildChain();
        }));
        return row;
      }

      function rebuildChain() {
        rowsBox.replaceChildren();
        if (!chain.length) {
          rowsBox.appendChild(el("div", { class: "muted chainempty" },
            "（空 = 只用「判定模型」这一个，失败就按「未判定」处理）"));
        } else {
          chain.forEach(function (value, index) {
            rowsBox.appendChild(chainRow(value, index));
          });
        }
      }

      addBtn.addEventListener("click", function () {
        chain.push("");
        rebuildChain();
      });

      rebuildChain();
      if (providersState.error) {
        node.appendChild(el("div", { class: "muted chainempty" },
          "读不到 AstrBot 的模型清单：" + esc(providersState.error) +
          " —— 已配置的值仍会照原样保存。"));
      }
      // 空槽位（只点了「添加」还没选）在提交前丢掉：与后端
      // `_parse_providers` 的处理一致，免得出现 ",,a" 这种让人困惑的值。
      read = function () {
        return chain.filter(function (v) { return v; }).join(",");
      };

    } else if (kind === "choice" || kind === "provider") {
      node = el("select");
      if (kind === "provider") {
        // 留空 = 跟随插件级默认（后端就是这么解释空值的）
        node.appendChild(el("option", { value: "" }, "跟随插件默认（不单独指定）"));
        providersState.items.forEach(function (p) {
          node.appendChild(el("option", { value: String(p.id) }, esc(p.label || p.id)));
        });
        if (!providersState.items.length) {
          node.appendChild(el("option", { value: "" }, esc(
            providersState.error
              ? "读不到模型清单：" + providersState.error
              : "AstrBot 里还没有配置任何模型")));
        }
        node.value = String(f.value || "");
      } else {
        options.forEach(function (opt) {
          node.appendChild(el("option", { value: String(opt.value) }, esc(opt.label || opt.value)));
        });
        node.value = String(f.value === null || f.value === undefined ? "" : f.value);
      }
      read = function () { return String(node.value); };

    } else if (kind === "int" || kind === "float") {
      node = el("input", { type: "number" });
      if (kind === "float") node.setAttribute("step", "any");
      if (f.min !== null && f.min !== undefined) node.setAttribute("min", String(f.min));
      if (f.max !== null && f.max !== undefined) node.setAttribute("max", String(f.max));
      //: ★ v0.67.2：`min`/`max` 属性本身**不给人看**（输入框不在 <form> 里，浏览器不校验也不提示）
      //: ⇒ 必须把范围**写成文字**。用户原话：「有隐性上限，不明确标明」。
      //: 只显示真正限制了的那个方向；两个都没有就不加这行（不写"无限制"这种废话）。
      var rangeText = numberRangeText(f);
      if (rangeText) node.setAttribute("title", rangeText);
      node.value = f.value === null || f.value === undefined ? "" : String(f.value);
      read = function () { return String(node.value).trim(); };
      //: ★ v0.67.3：超出**建议值**时当场给一句提醒（**不拦**、不拦保存）。
      //: 文案由后端算好的 `recommend_max` 驱动，前端不硬编码任何数字。
      var overText = overRecommendText(f);
      if (overText) {
        overHint = el("div", { class: "frange frangenote" });
        overHint.style.display = "none";
        var syncOver = function () {
          var v = Number(String(node.value).replace(/\s/g, ""));
          var over = String(node.value).trim() !== "" && isFinite(v) && v > Number(f.recommend_max);
          overHint.textContent = over ? overText : "";
          overHint.style.display = over ? "" : "none";
        };
        node.addEventListener("input", syncOver);
        node.addEventListener("change", syncOver);
        syncOverLater = syncOver;
      }

    } else if (kind === "time") {
      node = el("input", { type: "time", step: "60" });
      node.value = textOf(f.value).slice(0, 5);
      read = function () { return node.value; };

    } else if (kind === "list" || kind === "multiline") {
      node = el("textarea", { rows: kind === "list" ? "5" : "4" });
      node.value = textOf(f.value);
      read = function () { return node.value; };

    } else if (f.secret) {
      node = el("input", { type: "password" });
      // 密码**绝不回显** —— 只说"设过没有"。留空 = 不改（后端也是这么解释的）
      node.setAttribute("placeholder", f.is_set ? "已设置（留空 = 不改）" : "还没设置");
      node.value = "";
      read = function () { return node.value; };

    } else {
      node = el("input", { type: "text" });
      node.value = textOf(f.value);
      read = function () { return node.value; };
    }

    /* 小字副标题：`description`（字段说明）与 `hint`（输入框提示）**都**降级为小字。
     * 大字只来自后端给的 `label`（面板自己维护的短标题）。
     * 为什么强调这一点：AstrBot 的 description / hint 都不是标题，早前借 hint 当标题，
     * 结果大字显示的是长解释、小字才是本该当标题的短句 —— 主副正好颠倒（用户点名）。 */
    var fieldHelp = [];
    if (f.description && f.description !== f.label) fieldHelp.push(String(f.description));
    if (f.hint && f.hint !== f.label && f.hint !== f.description) fieldHelp.push(String(f.hint));
    //: 字段级警示（**数据驱动**：文案由后端 `warning` 算好，前端**不自己判规则**）。
    //: 典型场景：危险词总闸开着、两个子动作都关 —— 面板要一眼看出"开了却什么都不做"。
    //: 数字项的「可填范围 / 默认值 / 为什么有这个上限」——**写在界面上**，不是只在报错时才知道。
    // 范围简短常驻，机制与理由按需展开。
    var rangeLine = (kind === "int" || kind === "float") ? numberRangeText(f) : "";
    var noteLine = (kind === "int" || kind === "float") ? numberNoteText(f) : "";
    if (noteLine) fieldHelp.push(noteLine);
    function appendRange(container) {
      if (rangeLine) {
        container.appendChild(el("div", { class: "frange" }, esc(rangeLine)));
      }
      if (overHint) {
        container.appendChild(overHint);
      }
    }
    var warningText = String(f.warning || "").trim();
    function appendWarning(container) {
      if (!warningText) return;
      container.appendChild(el("div", { class: "fwarn", title: warningText }, esc(warningText)));
    }
    var wrap = uiField(String(f.label || name), node, fieldHelp.join("\n"));
    wrap.setAttribute("data-field", name);
    wrap.setAttribute("data-kind", kind);
    if (kind === "int" || kind === "float" || kind === "time") {
      wrap.classList.add("ui-field-narrow");
    } else if (kind === "choice" || kind === "provider") {
      wrap.classList.add("ui-field-medium");
    } else if (kind === "multiline" || kind === "provider_chain" || kind === "multi" || kind === "list") {
      wrap.classList.add("ui-field-wide");
    }
    if (f.restart_required) {
      wrap.children[0].appendChild(el("span", { class: "tag tag-warn" }, "需重启"));
    }
    appendRange(wrap);
    appendWarning(wrap);
    return { name: name, line: wrap, read: read, kind: kind, node: node };
  }

  /* 数字项的「能填多大 / 建议多大 / 默认值」人话。
   * 两种上限必须**说清楚是哪一种**（v0.67.3 用户原话：用户填什么是用户的意愿，
   * 可以给警告，但不要拦着用户）：
   *   `max`          —— 语义上限（0–10 的刻度、0–100 的百分比…），真的会拦；
   *   `recommend_max` —— 建议值，**超了照存**，只是提醒一句。
   * 两个都没有时返回空串（不写"无限制"这种废话）。 */
  function numberRangeText(f) {
    var low = (f.min === null || f.min === undefined) ? null : f.min;
    var high = (f.max === null || f.max === undefined) ? null : f.max;
    var rec = (f.recommend_max === null || f.recommend_max === undefined) ? null : f.recommend_max;
    var parts = [];
    if (low !== null && high !== null) parts.push(low + "–" + high);
    else if (high !== null) parts.push("≤ " + high);
    else if (low !== null && rec !== null) {
      parts.push("≥ " + low, "建议 ≤ " + rec);
    } else if (low !== null) {
      parts.push("≥ " + low);
    } else if (rec !== null) {
      parts.push("建议 ≤ " + rec);
    }
    if (!parts.length) return "";
    var def = (f.default === null || f.default === undefined) ? "" : String(f.default);
    if (def !== "") parts.push("默认 " + def);
    return parts.join(" · ");
  }

  /* 数值范围问号中的机制与理由。
   * 语义上限读 `bound_note`，建议值读 `recommend_note`（文案都只在 schema 里写一处）；
   * 一个都没有就什么都不显示。 */
  function numberNoteText(f) {
    if (String(f.bound_kind || "") === "semantic") {
      return String(f.bound_note || "").trim();
    }
    var note = String(f.recommend_note || f.bound_note || "").trim();
    if (f.recommend_max !== null && f.recommend_max !== undefined) {
      return "超过建议值仍可保存，并会显示提醒。" + (note ? "\n" + note : "");
    }
    return note;
  }

  /* 数字项超出**建议值**时的即时提醒（不是报错：这个值照样能存）。
   * 输入框里改一下就出现/消失，用户不用先保存才知道"我填大了"。 */
  function overRecommendText(f) {
    var rec = (f.recommend_max === null || f.recommend_max === undefined) ? null : f.recommend_max;
    if (rec === null) return "";
    return "已超过建议值 " + rec + "：仍然照你填的保存，只是提醒一下会多花模型上下文/时间。";
  }

  /* 把「未生效」的键翻译成人话：中文名（键名）：原因；范围；你填的；在哪改；为什么。
   *
   * 数据全部来自后端 `failed_detail`（见 features/settings_feedback.py）——
   * 前端**不自己拼规则**，也不许拿英文键名冒充中文名。
   * 老后端 / 老缓存没有 `failed_detail` 时退回原来的键名写法（不崩、不静默）。
   */
  function failuresText(failed, detail) {
    var out = [];
    Object.keys(failed || {}).forEach(function (key) {
      var row = (detail || {})[key];
      if (!row) { out.push(key + "（" + failed[key] + "）"); return; }
      var head = row.label ? (row.label + "（" + key + "）") : key;
      var parts = [head + "：" + (row.reason || failed[key] || "")];
      if (row.range) parts.push("可填 " + row.range);
      if (row.value !== undefined && row.value !== null && row.value !== "") {
        parts.push("你填的是 " + row.value);
      }
      if (row.where) parts.push("在「" + row.where + "」里改");
      if (row.note) parts.push(row.note);
      out.push(parts.join("；"));
    });
    return out.join(" ／ ");
  }

  /* 「超过建议值、但**已经照你填的存好了**」——措辞必须与失败区分开。
   *
   * 这一块最怕的就是被读成"没保存成功"：用户抱怨的正是"拦着不让改"，
   * 所以句式固定为「已按你填的 X 保存，超过建议值 N」，后面再接代价说明。
   * 数据全部来自后端 `advised_detail`（features/settings_feedback.py），
   * 前端不自己判规则、不硬编码任何数字。 */
  function advisoriesText(advised, detail) {
    var out = [];
    Object.keys(advised || {}).forEach(function (key) {
      var row = (detail || {})[key];
      if (!row) { out.push(String(advised[key] || key)); return; }
      var head = row.label ? (row.label + "（" + key + "）") : key;
      var parts = [head + "：已按你填的 " + (row.value || "") + " 保存，超过建议值 " +
        row.recommend_max];
      if (row.note) parts.push(String(row.note));
      out.push(parts.join("；"));
    });
    return out.join(" ／ ");
  }


  function pickField(g, name) {
    var list = validRows(g.config_fields);
    for (var i = 0; i < list.length; i += 1) {
      if (list[i].name === name) return list[i].value;
    }
    return "";
  }

  function isOn(value) {
    var token = String(value === null || value === undefined ? "" : value).toLowerCase();
    return token === "1" || token === "true" || token === "on" || token === "开启";
  }

  function dailyRange(start, end) {
    if (!start || !end) return "请选择开始和结束时间";
    if (start === end) return "全天（起止时间相同）";
    return "每日 " + start + " 至" + (start > end ? "次日 " : " ") + end;
  }

  // 群策略和默认模板共用时段提示。暂停只影响实际审核，不改写手动开关。
  function setupReviewFields(controls) {
    var byName = Object.create(null);
    controls.forEach(function (c) { byName[c.name] = c; });
    var actions = byName.actions;
    if (actions) {
      actions.line.classList.add("ui-field-wide");
      actions.line.appendChild(el("div", { class: "hint" },
        "全部留空时，普通违规只入库。勾选禁言后才会使用递增禁言。在审核时段内，文字和图片黑名单按各表的动作执行。"));
    }
    var master = byName.review_enabled;
    var schedule = byName.review_schedule_enabled;
    var start = byName.review_schedule_start;
    var end = byName.review_schedule_end;
    if (!master || !schedule || !start || !end) return function () { return true; };
    var hint = el("div", { class: "hint ui-field-wide", "aria-live": "polite" });
    end.line.parentNode.insertBefore(hint, end.line.nextSibling);
    function sync() {
      var active = isOn(schedule.read());
      start.line.hidden = end.line.hidden = !active;
      hint.hidden = !active && isOn(master.read());
      var paused = isOn(master.read()) ? "" : "本群审核已关闭，黑名单和大模型均暂停。";
      hint.textContent = paused + (active ? dailyRange(start.read(), end.read()) +
        "，按服务器本地时间，开始时生效，结束时停止。" : "");
    }
    [master, schedule, start, end].forEach(function (c) {
      c.node.addEventListener("input", sync);
    });
    sync();
    return function (values, status) {
      if (!isOn(schedule.read())) {
        if (!start.read()) delete values[start.name];
        if (!end.read()) delete values[end.name];
        return true;
      }
      if (start.read() && end.read()) return true;
      status.textContent = "请填写每日审核的开始和结束时间。";
      (start.read() ? end : start).node.focus();
      return false;
    };
  }

  function configSummary(g) {
    if (!g.can_configure) return '<span class="muted">绑定后配置</span>';
    if (!g.configured) {
      // 这一条很关键：没配置就等于**不审核**，必须一眼看得出来
      return '<span class="tag tag-danger">未配置</span>'
        + ' <span class="muted" style="font-size:11px">本群不审核</span>';
    }
    var off = !isOn(pickField(g, "review_enabled"));
    var scheduleEnabled = isOn(pickField(g, "review_schedule_enabled"));
    var scheduleStart = pickField(g, "review_schedule_start");
    var scheduleEnd = pickField(g, "review_schedule_end");
    var actionField = validRows(g.config_fields).find(function (f) { return f.name === "actions"; });
    var how = splitMulti(pickField(g, "actions")).map(function (value) {
      return labelFor(actionField, value);
    }).join("、") || "普通违规仅记录";
    var state = off ? "已配置·审核关闭" : (scheduleEnabled ? "已配置·定时审核" : "已配置");
    var scheduleText = scheduleEnabled && scheduleStart && scheduleEnd
      ? " · " + dailyRange(scheduleStart, scheduleEnd) : "";
    return '<span class="tag ' + (off ? "tag-warn" : "tag-ok") + '">'
      + state + "</span>"
      + ' <span class="muted" style="font-size:11px">' + esc(how + scheduleText) + "</span>";
  }

  /* 中文标签一律来自后端的 options —— 前端不再维护映射表。
   * （旧版这里有一份 CHOICE_LABELS，加了新取值就会漏，属于静默失效。） */
  function labelFor(field, value) {
    var opts = validRows(field && field.options);
    for (var i = 0; i < opts.length; i += 1) {
      if (String(opts[i].value) === String(value)) return opts[i].label || String(value);
    }
    return value === null || value === undefined || value === "" ? "—" : String(value);
  }

  function buildConfigRow(g, host) {
    var cell = el("div", { class: "ui-group-config" });

    var policyPanel = uiPanel("本群策略 · " + groupLabelOf(g), helpTip(
      "本页仅保存当前群的策略。未单独设置的字段使用默认模板。",
      "查看本群策略说明"));
    var wrap = policyPanel.body;
    wrap.classList.add("configform", "ui-stack");
    // 表单顶部标注"这个群属于哪个机器人" —— 用户问过"我到底在哪个机器人上生效"。
    var who = el("p", { class: "hint" },
      "机器人 · " + esc(g.platform_label || "未知（历史记录）"));
    wrap.appendChild(who);
    /* 配置表单本身就是"改配置"的地方，这里也要回答"改的是哪一份"：
     * 同群多条绑定时，两条记录的「配置」按钮打开的是**同一份**群配置。 */
    if (g.duplicate_hint) {
      var dupNote = el("p", { class: "hint" });
      dupNote.textContent = g.config_note
        ? g.config_note + " " + g.duplicate_hint
        : String(g.duplicate_hint);
      wrap.appendChild(dupNote);
    }
    var controls = [];
    var basic = uiFieldGroup("");
    var adv = el("div", { class: "advbox ui-stack" });
    adv.hidden = true;
    var advSections = Object.create(null);
    var advOrder = [];

    validRows(g.config_fields).forEach(function (f) {
      var ctl = renderField(f, "group");
      controls.push(ctl);
      if (f.primary === false || f.advanced) {
        // 高级项**按主题分组**：用户要的是"跟这一项有关的管理参数就在它旁边"，
        // 而不是把所有高级项糊成一块看不见底的「更多设置」。
        var section = String(f.section || "其他");
        if (!advSections[section]) {
          var box = uiFieldGroup(section);
          advSections[section] = box;
          advOrder.push(box);
          adv.appendChild(box);
        }
        advSections[section].appendChild(ctl.line);
      } else {
        basic.appendChild(ctl.line);
      }
    });
    var advCount = controls.length - basic.children.length;
    var validateReview = setupReviewFields(controls);

    var status = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    function markDirty() {
      wrap.setAttribute("data-dirty", "true");
      status.textContent = "有未保存修改。";
    }
    wrap.addEventListener("input", markDirty);
    wrap.addEventListener("change", markDirty);
    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存策略");
    var advBtn = el("button", { class: "btn btn-sm", type: "button" },
      advCount ? "高级（" + advCount + " 项）" : "高级");
    if (!advCount) advBtn.disabled = true;
    advBtn.addEventListener("click", function () {
      adv.hidden = !adv.hidden;
      advBtn.textContent = adv.hidden
        ? "高级（" + advCount + " 项）"
        : "收起高级项";
    });
    var closeBtn = el("button", { class: "btn btn-sm", type: "button" }, "收起");
    closeBtn.addEventListener("click", function () {
      openConfigFor = "";
      refreshGroupTable(host);
    });

    saveBtn.addEventListener("click", async function () {
      var fields = {};
      controls.forEach(function (c) { fields[c.name] = c.read(); });
      if (!validateReview(fields, status)) return;
      saveBtn.disabled = true;
      status.textContent = "保存中…";
      var res = await call("apiPost", "groups/config", {
        record_id: g.record_id, fields: fields
      });
      saveBtn.disabled = false;
      if (!res.ok) { status.textContent = "保存失败：" + res.message; return; }
      var saved = Number((res.data && res.data.saved) || 0);
      var failed = (res.data && res.data.failed) || {};
      var bad = Object.keys(failed);
      if (bad.length) {
        // 如实说清哪几项没成、为什么 —— 只回一句"失败"等于让人干瞪眼
        status.textContent = "已保存 " + saved + " 项；未生效 " + bad.length + " 项：" +
          failuresText(failed, res.data && res.data.failed_detail);
        return;
      }
      wrap.removeAttribute("data-dirty");
      status.textContent = "已保存 " + saved + " 项，立即生效。";
      await refreshGroupTable(host);
    });

    var bar = el("div", { class: "ui-actions" });
    bar.appendChild(saveBtn);
    bar.appendChild(advBtn);
    bar.appendChild(closeBtn);

    wrap.appendChild(basic);
    wrap.appendChild(adv);
    wrap.appendChild(status);
    bar.classList.add("ui-panel-footer");
    policyPanel.panel.appendChild(bar);
    // 「本群管理员」放在**每群配置表单下面** —— 它是权限、不是策略参数，
    // 而且存在独立表里（往 group_policies 写一行会顺带把审核打开）。
    cell.appendChild(policyPanel.panel);
    cell.appendChild(buildGroupAdminsBlock(g));
    return cell;
  }

  /* ── 本群管理员（只在本群生效）────────────────────────────────
   *
   * 为什么单独一块：名单是**权限**，不是策略参数；它在独立表里，与群配置无关。
   * 提交一律"整份替换"（面板上看到的就是提交的那一份），所以「移除」也走同一个接口。
   *
   * 全局名单那一行必须说清它**影响所有群** —— 清空是跨群动作，要用确认框。
   */
  function buildGroupAdminsBlock(g) {
    var adminPanel = uiPanel("本群管理员", helpTip(
      "手动名单仅在本群生效。平台群主和群管理员自动具有权限，无需重复添加。全局管理员在所有群生效。",
      "查看管理员权限范围"));
    adminPanel.panel.classList.add("adminbox");
    var box = adminPanel.body;
    box.classList.add("ui-stack");
    var area = el("textarea", { rows: "3" });
    area.setAttribute("placeholder", "每行一个成员标识");
    var current = el("div", { class: "ui-stack" });
    var globalRow = el("div", { class: "ui-toolbar" });
    var status = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    var bar = el("div", { class: "ui-actions" });
    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存名单");
    bar.appendChild(saveBtn);
    box.appendChild(uiField("成员标识", area, "支持换行、逗号或分号分隔。保存会替换本群手动名单。"));
    bar.classList.add("ui-panel-footer");
    adminPanel.panel.appendChild(bar);
    box.appendChild(status);
    box.appendChild(current);
    box.appendChild(globalRow);

    function localSenders() {
      return String(area.value || "")
        .split(/[,;，；\r\n\t]+/)
        .map(function (s) { return s.trim(); })
        .filter(Boolean);
    }

    async function load() {
      var res = await call("apiGet", "group_admins/list", { group_ref: g.group_ref });
      if (!res.ok) { status.textContent = "读取本群管理员失败：" + (res.message || ""); return; }
      var d = res.data || {};
      if (!d.ready) { status.textContent = d.notice || "存储未就绪，读不到名单。"; return; }
      var refs = validRows(d.rows).map(function (x) { return String(x.sender_ref || ""); }).filter(Boolean);
      area.value = refs.join("\n");
      current.replaceChildren();
      if (!refs.length) {
        current.appendChild(el("div", { class: "hint" },
          "本群还没有单独指定管理员（平台群主/管理员仍然有效）。"));
      } else {
        refs.forEach(function (ref) {
          var line = el("div", { class: "ui-toolbar" });
          line.appendChild(el("code", null, esc(ref)));
          var rm = el("button", { class: "btn btn-sm", type: "button" }, "移除");
          rm.addEventListener("click", function () {
            var rest = refs.filter(function (x) { return x !== ref; });
            save(rest, {}, rm);
          });
          line.appendChild(rm);
          current.appendChild(line);
        });
      }
      globalRow.replaceChildren();
      var gcount = Number(d.global_count || 0);
      globalRow.appendChild(el("span", { class: "hint" },
        "全局管理员 · " + gcount + " 人" +
        (gcount ? " · " + esc((Array.isArray(d.global) ? d.global : []).join("，")) : "")));
      var mergeBtn = el("button", { class: "btn btn-sm", type: "button" }, "并入全局名单");
      mergeBtn.addEventListener("click", function () {
        save(localSenders(), { from_global: true }, mergeBtn);
      });
      var clearBtn = el("button", { class: "btn btn-sm btn-danger", type: "button" }, "清空全局名单");
      clearBtn.disabled = !gcount;
      if (!gcount) clearBtn.setAttribute("title", "全局名单已经是空的");
      clearBtn.addEventListener("click", async function () {
        var go = await confirmDialog({
          title: "清空全局管理员？",
          lines: ["这会「影响所有群」：清空后，其他群也不再认他们。",
                  "本群单独的名单不受影响。"],
          confirmText: "清空全局名单", cancelText: "取消"
        });
        if (!go) return;
        save(localSenders(), { clear_global: true }, clearBtn);
      });
      globalRow.appendChild(mergeBtn);
      globalRow.appendChild(clearBtn);
      if (status.textContent === "读取中…") status.textContent = "";
    }

    async function save(senders, extra, btn) {
      var target = btn || saveBtn;
      target.disabled = true;
      status.textContent = "保存中…";
      try {
        var payload = { group_ref: g.group_ref, senders: (senders || []).join("\n") };
        if (extra && extra.from_global) payload.from_global = true;
        if (extra && extra.clear_global) payload.clear_global = true;
        var res = await call("apiPost", "group_admins/save", payload);
        if (!res.ok) { status.textContent = "保存失败：" + (res.message || "请求失败"); return; }
        var d = res.data || {};
        if (!d.ok) {
          status.textContent = "保存失败（" + (d.code || "未知原因") + "）：" + (d.detail || "");
          return;
        }
        status.textContent = (d.detail || "已保存。") + (d.notice ? "　" + d.notice : "");
        await load();
      } finally { target.disabled = false; }
    }

    saveBtn.addEventListener("click", function () { save(localSenders(), {}, saveBtn); });
    status.textContent = "读取中…";
    load();
    return adminPanel.panel;
  }

  /* 「新群默认模板」—— 群级字段的**默认层**。
   *
   * 为什么需要它：用户选定的「每群一份配置」模型下，每建一个新群都要把
   * 提示词 / 模型 / 处置 / 收件人重配一遍。模板就是消除这个重复的：
   * **没单独设过该项的群跟随模板；已经单独设过的群不受影响。**
   *
   * 字段清单来自后端（`template_fields`），前端**不硬编码任何字段名** ——
   * 加一个可配项，这里自动多出对应控件。默认收起，免得占满整屏。
   */
  function renderTemplateBlock(host, data) {
    if (!host) return;
    var fields = validRows(data && data.template_fields);
    if (!fields.length) { host.replaceChildren(); return; }

    var templatePanel = uiPanel("默认模板", helpTip(
      "模板只为新群提供默认值，也会作为现有群未单独设置字段的兜底。已经单独配置过的字段不会被模板覆盖。",
      "查看模板的生效范围"
    ));
    var details = el("details", { class: "templatebox" });
    details.appendChild(el("summary", null, "编辑新群默认模板"));
    var wrap = el("div", { class: "configform templateform ui-stack" });

    var controls = [];
    var basic = uiFieldGroup("");
    var adv = el("div", { class: "advbox ui-stack" });
    adv.hidden = true;
    var advSections = Object.create(null);

    fields.forEach(function (f) {
      var ctl = renderField(f, "group");
      controls.push(ctl);
      if (f.primary === false || f.advanced) {
        // 与群配置表单同一套「按主题折叠」的呈现
        var section = String(f.section || "其他");
        if (!advSections[section]) {
          var box = uiFieldGroup(section);
          advSections[section] = box;
          adv.appendChild(box);
        }
        advSections[section].appendChild(ctl.line);
      } else {
        basic.appendChild(ctl.line);
      }
    });
    var advCount = controls.length - basic.children.length;
    var validateReview = setupReviewFields(controls);

    var status = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存模板");
    var advBtn = el("button", { class: "btn btn-sm", type: "button" },
      advCount ? "高级（" + advCount + " 项）" : "高级");
    if (!advCount) advBtn.disabled = true;
    advBtn.addEventListener("click", function () {
      adv.hidden = !adv.hidden;
      advBtn.textContent = adv.hidden ? "高级（" + advCount + " 项）" : "收起高级项";
    });

    saveBtn.addEventListener("click", async function () {
      var values = {};
      controls.forEach(function (c) { values[c.name] = c.read(); });
      if (!validateReview(values, status)) return;
      saveBtn.disabled = true;
      status.textContent = "保存中…";
      var res = await call("apiPost", "groups/template/save", { fields: values });
      saveBtn.disabled = false;
      if (!res.ok) { status.textContent = "保存失败：" + res.message; return; }
      var saved = Number((res.data && res.data.saved) || 0);
      var failed = (res.data && res.data.failed) || {};
      var bad = Object.keys(failed);
      if (bad.length) {
        // 如实说清哪几项没成、为什么（禁止假成功）
        status.textContent = "已保存 " + saved + " 项；未生效 " + bad.length + " 项：" +
          failuresText(failed, res.data && res.data.failed_detail);
        return;
      }
      status.textContent = "已保存 " + saved + " 项，立即生效。新群将沿用这些默认值。";
    });

    var bar = el("div", { class: "ui-actions" });
    bar.appendChild(saveBtn);
    bar.appendChild(advBtn);

    wrap.appendChild(basic);
    wrap.appendChild(adv);
    wrap.appendChild(bar);
    wrap.appendChild(status);
    details.appendChild(wrap);
    templatePanel.body.appendChild(details);
    templatePanel.panel.classList.add("template-block");
    host.replaceChildren(templatePanel.panel);
  }

  async function renderGroups(host) {
    if (activeView && activeView !== "groups") return;
    var bindingPanel = uiPanel("新增群绑定", helpTip(
      "生成后将绑定码发送到目标群。群号用于辨认群聊，由你填写，平台不验证。",
      "查看群绑定步骤"));
    bindingPanel.body.classList.add("ui-stack");
    var toolbar = el("div", { class: "ui-form-row" });
    var labelInput = el("input", { placeholder: "例如 技术交流群" });
    var noInput = el("input", { placeholder: "例如 123456789" });
    var makeBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "生成绑定码");
    var status = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    toolbar.appendChild(uiField("群备注", labelInput));
    toolbar.appendChild(uiField("群号（可选）", noInput));
    var actions = el("div", { class: "ui-actions" });
    actions.appendChild(makeBtn);
    bindingPanel.body.appendChild(toolbar);
    bindingPanel.body.appendChild(status);
    actions.classList.add("ui-panel-footer");
    bindingPanel.panel.appendChild(actions);

    var codePanel = el("div", { "data-role": "binding-result" });
    var robotHost = el("div");
    groupsPanel.robotHost = robotHost;
    var templateHost = el("div");
    groupsPanel.templateHost = templateHost;
    var tableHost = el("div");
    var capsHost = el("div");
    groupsPanel.capsHost = capsHost;

    // 先铺骨架再填内容：码面板由状态恢复，所以重渲染不会丢码
    host.replaceChildren(bindingPanel.panel, codePanel, robotHost, templateHost, tableHost, capsHost);
    paintCode(codePanel);

    makeBtn.addEventListener("click", async function () {
      var label = labelInput.value.trim();
      if (!label) { status.textContent = "请先填备注。"; return; }
      makeBtn.disabled = true;
      status.textContent = "生成中…";
      var res = await call("apiPost", "bindings/create", {
        label: label, declared_no: noInput.value.trim()
      });
      makeBtn.disabled = false;
      if (!res.ok) { status.textContent = "生成失败：" + res.message; return; }
      var code = res.data && res.data.code;
      if (!code) { status.textContent = "生成失败：服务端没有返回绑定码。"; return; }
      status.textContent = "";
      // 记进状态后就地重绘 —— **绝不重渲染整块**，否则码会被冲掉
      groupsPanel.code = code;
      groupsPanel.label = (res.data && res.data.label) || label;
      paintCode();
      labelInput.value = "";
      noInput.value = "";
      await refreshGroupTable(tableHost);
    });

    await refreshGroupTable(tableHost);
  }

  /* ── 违规记录：分页 + 筛选 ──────────────────────────────────
   *
   * 用户 2026-10-05 问：「违规记录你做了分页查看吗？如果没做的话会不会太长
   * 导致加载失败？」
   *
   * 查明的事实（两个都不能含糊）：
   *   * **不会加载失败** —— 面板只要 50 条，存储层还有上限钳制，表再大也不会卡；
   *   * **但以前看不到第 51 条以前** —— 没有任何翻页入口，那才是真缺陷。
   *
   * 现在这里与「原始记录」页**共用同一套筛选控件形态**（群下拉 / 两个时间框 /
   * 关键词 / 查询 / 重置），用户在两个页面之间不需要重新学一遍。
   */
  var vioState = {
    group_ref: "", since: "", until: "", q: "", offset: 0, limit: 50,
    snapshot_id: null, known_count: null, before_id: null, after_id: null,
    has_older: false, has_newer: false, busy: false
  };
  var vioRenderSeq = 0;

  async function renderViolations(host) {
    if (activeView && activeView !== "violations") return;
    host.classList.add("ui-stack");
    var seq = ++vioRenderSeq;
    invalidateReadRoutes(["violations/count", "violations/groups"]);
    var generation = navigationGeneration;
    var beforeId = vioState.before_id;
    var afterId = vioState.after_id;
    var q = {
      limit: vioState.limit, offset: (beforeId || afterId) ? 0 : vioState.offset,
      group_ref: vioState.group_ref, since: vioState.since,
      until: vioState.until, q: vioState.q,
      snapshot_id: vioState.snapshot_id
    };
    if (isSafeInteger(vioState.known_count) && vioState.known_count >= 0) q.known_count = vioState.known_count;
    if (beforeId) q.before_id = beforeId;
    if (afterId) q.after_id = afterId;
    var r = await call("apiGet", "violations", q);
    if (!currentRender("violations", generation) || seq !== vioRenderSeq || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data || {};
    if (!d.ready) { host.replaceChildren(empty("存储未就绪，无法读取违规记录。")); return; }
    vioState.snapshot_id = safeSnapshot(d.snapshot_id);
    vioState.before_id = null;
    vioState.after_id = null;
    vioState.has_older = d.has_older === true || d.has_more === true;
    vioState.has_newer = d.has_newer === true;
    vioState.busy = false;

    var nodes = [];
    // 老存储层没有分页方法时，后端会如实降级并给出这句话 —— 直接显示，不猜
    if (d.warning) nodes.push(el("div", { class: "banner" }, esc(d.warning)));

    var paint = function () { renderViolations(host); };

    /* ── 筛选区（与原始记录页同一形态）── */
    var filterPanel = uiPanel("筛选记录");
    var row = el("div", { class: "ui-filter-grid" });
    var groupSel = el("select");
    groupSel.appendChild(el("option", { value: "" }, "全部群"));
    setGroupOption(groupSel, vioState.group_ref, vioState.group_ref);
    groupSel.value = vioState.group_ref;
    var sinceInput = el("input", { type: "datetime-local", title: "起始时间（含）" });
    var untilInput = el("input", { type: "datetime-local", title: "结束时间（含）" });
    var qInput = el("input", { placeholder: "搜索说明 / 发送者 / 类型" });
    qInput.value = vioState.q;
    var goBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "查询");
    var resetBtn = el("button", { class: "btn btn-sm", type: "button" }, "重置");
    row.appendChild(uiField("群", groupSel));
    row.appendChild(uiField("关键词", qInput));
    row.appendChild(uiField("起始时间（含）", sinceInput));
    row.appendChild(uiField("结束时间（含）", untilInput));
    filterPanel.body.appendChild(row);
    var filterActions = el("div", { class: "ui-actions ui-panel-footer" });
    filterActions.appendChild(goBtn);
    filterActions.appendChild(resetBtn);
    filterPanel.panel.appendChild(filterActions);
    nodes.push(filterPanel.panel);

    function localToTs(v) {
      if (!v) return "";
      var dt = new Date(v);
      return isNaN(dt.getTime()) ? "" : String(Math.floor(dt.getTime() / 1000));
    }
    goBtn.addEventListener("click", function () {
      vioState.group_ref = groupSel.value || "";
      vioState.since = localToTs(sinceInput.value);
      vioState.until = localToTs(untilInput.value);
      vioState.q = qInput.value.trim();
      vioState.offset = 0;
      vioState.snapshot_id = null; vioState.known_count = null;
      vioState.before_id = null; vioState.after_id = null;
      vioState.has_older = false; vioState.has_newer = false;
      paint();
    });
    resetBtn.addEventListener("click", function () {
      vioState = {
        group_ref: "", since: "", until: "", q: "", offset: 0, limit: 50,
        snapshot_id: null, known_count: null, before_id: null, after_id: null,
        has_older: false, has_newer: false, busy: false
      };
      paint();
    });

    var rows = validRows(d.rows);
    var emptyNode = null;
    if (!rows.length) {
      emptyNode = empty("当前筛选条件下没有记录，正在确认总量…");
      nodes.push(emptyNode);
    } else {
      /* ── 列宽预算：**唯一来源**（CSS 里不再写第二份数字）─────────────
       *
       * 2026-10-23 用户报：「命中内容黑名单名字会太长……把原文位置挤占，导致
       * 下方大量原文跨多行显示……建议优先保障原文列和说明列的显示。」
       *
       * 分配原则：**原文 25% + 说明 12% 先占住**，其余 6 列都是元信息，
       * 一律单行省略、点行展开看全文（见 index.html 的 ``.viotable td.vio-nw``）。
       *
       * 这几个数字是**实测出来的**，不是拍的（1100px 视口、最坏数据：
       * category 64 字 / 昵称 24 字 / 说明 200 字 / 原文 60 字含换行）：
       *   * 时间 13% ≈ 131px —— 再窄，「2026-09-21 23:59」会被省略成「2026-09-21 2…」；
       *   * 严重度 7% —— 再窄会把「演练」标签裁掉，而那是"没真处置"的唯一标记，
       *     **不许不可见**；
       *   * 群 14% —— 32 位 openid 在 ``break-all`` 下折 2 行，与「原始记录」页同量级。
       * 合计必须 = 100%，``tests/test_violation_table_layout.py`` 会断言这一点。
       */
      var VIO_COLS = [
        ["时间", "13%"], ["群", "14%"], ["发送者", "9%"], ["严重度", "7%"],
        ["类型", "11%"], ["命中规则", "9%"], ["原文（仅发送者正文前 200 字）", "25%"], ["说明", "12%"]
      ];
      var table = el("table", { class: "viotable" });
      //: ★ 固定布局（``table-layout: fixed``）靠 **colgroup** 定列宽，
      //: 没有它 fixed 会退化成"等分"，等于没设。
      var colgroup = el("colgroup");
      var headHtml = "<tr>";
      VIO_COLS.forEach(function (c) {
        colgroup.appendChild(el("col", { style: "width:" + c[1] }));
        headHtml += "<th>" + esc(c[0]) + "</th>";
      });
      table.appendChild(colgroup);
      table.appendChild(el("thead", null, headHtml + "</tr>"));
      var tb = el("tbody");
      //: 「原文」列最多显示这么多字，超出的折进下面的详情行 ——
      //: 一列塞几百字会把整张表撑得没法看。
      var TEXT_INLINE = 60;
      rows.forEach(function (v) {
        var reason = String(v.reason || "");
        var textFull = String(v.text || "");
        //: 「类型」「命中规则」「发送者」在主行里是**单行省略**的（见 index.html
        //: 的 ``.viotable td.vio-nw``）。完整值必须在这里拿得到，否则"省略"就
        //: 变成了"看不见" —— 那是本项目最忌讳的静默失效。
        //: 所以详情行的第一段**恒为元信息全文**，与下面两段（说明/原文）无关。
        var detailRow = el("tr", { class: "vio-detail" });
        var detailCell = el("td", { colspan: "8" });
        detailRow.appendChild(detailCell);
        detailRow.hidden = true;

        var meta = el("div", { class: "vio-meta" });
        meta.style.whiteSpace = "pre-wrap";
        meta.style.wordBreak = "break-word";
        //: 用 textContent 逐段拼，**不用 innerHTML** —— 这三个值都来自库/平台，
        //: 可能含 < > & 与引号（与下面原文同一条理由）。
        [
          ["类型", String(v.category || "")],
          ["命中规则", String(v.rules || "")],
          ["发送者", String(v.sender_name || "")]
        ].forEach(function (kv) {
          var line = el("div");
          line.appendChild(document.createTextNode(kv[0] + "：" + (kv[1] || "（空）")));
          meta.appendChild(line);
        });
        detailCell.appendChild(meta);

        //: 详情行内容**一次建好**（元信息 + 说明 + 原文各一段），
        //: 行内「展开」按钮与"点整行"共用它 —— 两处各写一套折叠逻辑
        //: 正是"改一处漏一处"的来源。
        //:
        //: ★ 「说明」**恒显示**（2026-10-23 用户指出）：
        //:   说明列在主行里是**单行省略**的（``td.vio-nw``），如果详情行只在
        //:   ``reason_clipped``（后端砍到 200 字）时才输出全文，那么**绝大多数**
        //:   被 CSS 省略的记录展开后**仍然看不到完整说明** —— 只有鼠标悬浮的
        //:   ``title`` 能看。用户原话：「展开之后你并没有显示完整的说明列呀，
        //:   说明列只能鼠标悬浮在上面显示，为什么不干脆把说明也展开显示完全呢？」
        //:   ⇒ 这就是"省略"退化成"看不见"，本项目最忌讳的形态。
        //:   ``reason_clipped`` 只决定**要不要多一句"上游已截断"的提示**，
        //:   不再决定要不要显示正文。
        detailCell.appendChild(el("div", { class: "hint" },
          "说明" + (v.reason_clipped
            ? "（列表最多显示 200 字；更长的说明当前无处查看，完整判定依据见「原始记录」里的大模型原文）"
            : "")));
        var rPre = el("div");
        rPre.style.whiteSpace = "pre-wrap";
        //: 与原文同一条理由：说明里可能有用户可控文本，必须 textContent。
        rPre.textContent = reason;
        detailCell.appendChild(rPre);
        if (textFull.length > TEXT_INLINE) {
          //: ⚠️ 不许在这里写死"截断到 N 字" —— 阈值在后端（``_TEXT_KEEP``），
          //: 前端写死一个数字就会与后端漂移（本项目最恨的"两处各算一遍"）。
          //: 也**只有** ``text_clipped`` 为真（真的被后端砍过）才提示去原始记录；
          //: 只是前端折叠（>60 字）不算"看不到全文"。
          detailCell.appendChild(el("div", { class: "hint" },
            "违规原文（列表只保存发送者正文前 200 字；完整内容请到「原始记录」页按该群的时间查看）" + (v.text_clipped
              ? "（超过列表上限，已截断）"
              : "")));
          var tPre = el("div");
          tPre.style.whiteSpace = "pre-wrap";
          //: ★ 必须 textContent —— 原文可能含 < > & 与换行，塞进 innerHTML 就是 XSS 面。
          tPre.textContent = textFull;
          detailCell.appendChild(tPre);
        }

        /* ── 平台原始数据（含图片链接）—— 展开后按需加载 ────────────────
         *
         * 用户 2026-10-23：「原始数据里包含图片链接之类的，如果我发现了违规图片，
         * 我可以顺着链接找到图片。建议把平台返回的原始 JSON 结构也显示在展开的下方」
         *
         * 三点设计约束：
         *  ① **按需取**，不塞进列表：一页 50 条 × 每条几 KB 会把 `violations`
         *     接口撑肥，而用户只在展开那一条时才需要它。所以列表只给 ``raw_id``。
         *  ② **复用**「原始记录」页的 ``buildRawDetail``（平台原始结构 + 送审全文 +
         *     「复制原文」按钮）。那边已经写好了，**不在这里写第二套** ——
         *     两套渲染必然漂移。
         *  ③ 取不到时**如实说明**，不留白：``raw_id`` 为空（旧记录 / 本条未留痕 /
         *     原始记录已被保留期清理）与"查到了但记录没了"要分开讲。
         */
        var rawBox = el("div", { class: "vio-raw" });
        detailCell.appendChild(rawBox);
        var rawState = 0;   //: 0=未加载 1=加载中 2=已加载（失败不置 2，允许重试）
        async function loadRaw() {
          if (rawState !== 0) return;
          if (!v.raw_id) {
            rawState = 2;
            rawBox.appendChild(el("div", { class: "muted" },
              "这条没有对应的原始记录（旧记录 / 本条未留痕 / 原始记录已被保留期清理），" +
              "所以取不到平台原始数据。"));
            return;
          }
          rawState = 1;
          rawBox.appendChild(el("div", { class: "hint" }, "平台原始数据：加载中…"));
          var res = await call("apiGet", "raw/detail", { id: v.raw_id });
          rawBox.replaceChildren();
          if (!res.ok) {
            rawState = 0;   //: 允许下次展开重试
            rawBox.appendChild(el("div", { class: "muted" },
              "读取平台原始数据失败：" + res.message));
            return;
          }
          if (!res.data || !res.data.found) {
            rawState = 2;
            rawBox.appendChild(el("div", { class: "muted" },
              "原始记录里查不到这一条（可能已被保留期清理）。"));
            return;
          }
          var parts = [el("h4", { class: "hint" }, "平台原始数据（含图片链接等）")]
            .concat(buildRawDetail(res.data));
          rawBox.replaceChildren.apply(rawBox, parts);
          rawState = 2;
        }

        //: 展开/收起由**整行**触发（``tr.vio-row``）—— 省略号会把格内按钮一起
        //: 裁掉，所以格内不再放按钮；「展开原文」那一个留在原文列（它不裁）。
        var detailOpen = false;
        var detailBtns = [];
        function setOpen(open) {
          detailOpen = !!open;
          detailRow.hidden = !detailOpen;
          mainRow.setAttribute("aria-expanded", detailOpen ? "true" : "false");
          detailBtns.forEach(function (it) {
            it.btn.textContent = detailOpen ? "收起" : it.label;
          });
          //: 平台原始数据**只在第一次展开时取**（见 ``loadRaw``）。
          //: 收起再展开不重复请求；失败会复位成"未加载"允许重试。
          if (detailOpen) { loadRaw(); }
        }
        function makeToggle(label) {
          var b = el("button", { class: "btn btn-sm", type: "button" }, label);
          b.style.marginLeft = "6px";
          b.addEventListener("click", function (ev) {
            //: ★ 必须挡住冒泡：按钮在行内，行自己也挂了开关，
            //: 不挡就是"点一次翻两次" —— 表现成"点了没反应"。
            if (ev && ev.stopPropagation) ev.stopPropagation();
            setOpen(!detailOpen);
          });
          detailBtns.push({ btn: b, label: label });
          return b;
        }

        // 「说明」列：**单行省略**（``td.vio-nw``）。完整值走 ``title`` 悬浮 +
        // 点行展开；"上游截断"这件事写在详情行里 —— 格内放标签会被 ellipsis 裁掉，
        // 那就等于没提示（本项目最忌讳的静默）。
        var reasonCell = el("td", { class: "vio-nw", title: reason });
        reasonCell.appendChild(document.createTextNode(reason));

        // 「原文」列 = 用户在群里看到的那条消息本身。空就是空，**明说** ——
        // 留白会让人以为"原文丢了"，而它只是本来就没有（旧记录 / 本条未留痕）。
        var textCell = el("td");
        if (!textFull) {
          textCell.className = "muted";
          textCell.appendChild(document.createTextNode("（无原文）"));
        } else {
          //: ★ 原文列 = `td.excerpt`（**共享**样式，原本只有「原始记录」页用）：
          //:   它带 `white-space: pre-wrap; word-break: break-word`，是这张表里
          //:   **唯一允许折行、也是该去吸收剩余宽度**的那一列。
          //:   2026-10-23 起它的宽度由 `<colgroup>` 保底 25%，不再被类型列抢走。
          textCell.className = "excerpt";
          textCell.appendChild(document.createTextNode(
            textFull.length > TEXT_INLINE ? textFull.slice(0, TEXT_INLINE) + "…" : textFull));
          if (textFull.length > TEXT_INLINE) {
            textCell.appendChild(makeToggle("展开原文"));
          }
        }

        //: 主行：整行可点（鼠标 + 键盘）。`aria-expanded` 由 ``setOpen`` 同步。
        var mainRow = el("tr", {
          class: "vio-row", tabindex: "0", "aria-expanded": "false"
        });
        mainRow.innerHTML =
          //: 时间 / 发送者 / 严重度 / 类型 / 命中规则 五列都是 ``vio-nw``
          //: （单行 + 省略号）⇒ **永不换行、永不撑高行**；完整值在 ``title``
          //: 与详情行里，两处都拿得到。
          "<td class=\"vio-nw\" title=\"" + esc(fmtTime(v.ts)) + "\">" +
            esc(fmtTime(v.ts)) + "</td>" +
          //: ★ 群标识列 = `td.refcell`：这一列**允许折行**（32 位 openid 折 2~3 行），
          //:   宽度下限由 colgroup 的 14% 保底（固定布局下 `min-width` 不再生效，
          //:   所以那个 11em 搬进了 VIO_COLS，见 index.html 里 `td.refcell` 的注释）。
          "<td class=\"refcell\"><code class=\"copiable\" title=\"点击复制完整标识\">" +
            esc(v.group_ref) + "</code></td>" +
          "<td class=\"vio-nw\" title=\"" + esc(v.sender_name) + "\">" +
            esc(v.sender_name) + "</td>" +
          "<td class=\"vio-nw\">" + esc(v.severity) +
            (v.dry_run ? ' <span class="tag tag-warn">演练</span>' : "") + "</td>" +
          //: 类型列显示**短名**（``命中词表「X」``→``命中词表``），
          //: ``title`` 里放**完整**类型 —— 短名是视图层给的，库里的 category 没动。
          "<td class=\"vio-nw\" title=\"" + esc(v.category) + "\">" +
            esc(v.category_label || v.category) + "</td>" +
          "<td class=\"vio-nw\" title=\"" + esc(v.rules) + "\"><code>" +
            esc(v.rules) + "</code></td>";
        mainRow.appendChild(textCell);
        mainRow.appendChild(reasonCell);

        //: 点整行 = 展开/收起。键盘：Enter / Space（与原生 button 一致）。
        mainRow.addEventListener("click", function () { setOpen(!detailOpen); });
        mainRow.addEventListener("keydown", function (ev) {
          var k = ev && (ev.key || ev.keyCode);
          if (k === "Enter" || k === " " || k === "Spacebar" || k === 13 || k === 32) {
            if (ev.preventDefault) ev.preventDefault();
            setOpen(!detailOpen);
          }
        });

        tb.appendChild(mainRow);
        tb.appendChild(detailRow);
      });
      table.appendChild(tb);
      //: 固定布局 + ``min-width:960px``：窄屏时滚动条**关在容器里**，
      //: 页面本身不出现横向滚动（``.viotable-wrap{overflow-x:auto}``）。
      var wrap = el("div", { class: "viotable-wrap table-scroll" });
      wrap.appendChild(table);
      nodes.push(wrap);

    }

    var pager = makeAuditPager(vioState, rows, { onNavigate: paint, onRetry: paint });
    pager.update();
    nodes.push(pager.element);
    host.replaceChildren.apply(host, nodes);
    call("apiGet", "violations/count", {
      group_ref: vioState.group_ref, since: vioState.since, until: vioState.until,
      q: vioState.q, snapshot_id: vioState.snapshot_id
    }).then(function (countResult) {
      if (!currentRender("violations", generation) || seq !== vioRenderSeq || countResult.cancelled) return;
      var countData = countResult.data || {};
      if (!countResult.ok || !auditCountIsReady(countData, vioState.snapshot_id)) {
        pager.setStatus(countData.message || countResult.message ||
          "总量暂时无法读取，仍可使用上一页和下一页。");
        return;
      }
      pager.setCount(countData.count);
      if (emptyNode && countData.count === 0) {
        emptyNode.textContent = (!vioState.q && !vioState.group_ref && !vioState.since && !vioState.until)
          ? "还没有违规记录。" : "当前筛选条件下没有记录。";
      }
    }).catch(function () {
      if (currentRender("violations", generation) && seq === vioRenderSeq)
        pager.setStatus("总量暂时无法读取，仍可使用上一页和下一页。");
    });
    call("apiGet", "violations/groups", {}).then(function (groupResult) {
      if (!currentRender("violations", generation) || seq !== vioRenderSeq ||
          !groupResult.ok || groupResult.cancelled) return;
      var groupData = groupResult.data || {};
      var groups = Array.isArray(groupData.groups) ? groupData.groups : [];
      groups.forEach(function (g) {
        if (!g || typeof g !== "object" || !g.group_ref) return;
        var count = Number(g.count);
        var suffix = isSafeInteger(count) && count >= 0 ? "（" + count + " 条）" : "";
        setGroupOption(groupSel, g.group_ref, groupLabelOf(g) + suffix);
      });
      groupSel.value = vioState.group_ref;
    }).catch(function () { /* 群筛选清单失败不影响当前记录。 */ });
  }

  /* 生效范围的**显示**（数据来自后端 global_scope / targets / enabled，前端只做呈现）。
   * ★ 「不生效」与「一个群都没选」必须**显式标出来** —— 否则用户以为它在生效
   *   （这正是本项目的头号忌）。
   * ★ 而且要把**两件不同的事**分开说，不能混成一句：
   *     ① **整表停用**（enabled=false）—— 任何群都不参与匹配；
   *     ② **生效范围=不生效**（表是启用的，但没选任何群）—— 哪个群都不生效。
   *   混着说会让人去改错的地方（去改范围，其实表根本没开）。前者明说"停用"，
   *   后者明说"未选任何群"，两句一眼可分。
   * ⚠️ ② 那句的措辞**不要改**：`_raw_archive_2026-10-05/e2e_panel_wordlists.py`
   *   的反向证伪以这一行为注入口（改字面量会让它注入失败、如实报"未执行"）。 */
  function scopeInfoOf(list) {
    var item = list || {};
    if (!item.enabled) return { text: "此表已停用（整表不参与匹配）", cls: "tag-warn" };
    if (item.global_scope) return { text: "全局", cls: "tag-ok" };
    var n = (item.targets || []).length;
    if (n > 0) return { text: n + " 个群", cls: "tag" };
    return { text: "不生效（未选任何群）", cls: "tag-danger" };
  }

  /* 后果摘要（把几个后果拼成一句给列表看）。 */
  function effectSummaryOf(list) {
    var item = list || {};
    var parts = [];
    if (item.recall) parts.push("撤回消息");
    if (item.warn) parts.push("群内警告");
    if (item.notify) parts.push("邮件通知管理员");
    if (item.mute) parts.push("禁言 " + Number(item.mute_seconds || 0) + " 秒");
    return parts.length ? parts.join(" · ") : "无处置（仅记录）";
  }

  /* ── 内容黑名单（文字 / 图片，2026-10-22 合并）──────────────────────
   *
   * 用户原话：「Web 面板中词表和图片黑名单实际上是同一类功能。把这两个分页合并，
   * 统一叫内容黑名单。然后在内容黑名单下面再分大类，图片还是文字。」
   *
   * 为什么它们确实是同一类：两张表都是"**命中什么 → 怎么处置**" ——
   *   两种表都按生效范围独立配置命中动作，并支持导入导出。
   * 差别只在**条目长什么样**（文字 vs 图片指纹）与**怎么录**（粘贴 vs 传图）。
   *
   * 实现上**不合并两套渲染器**：只在外面套一层分段切换。两页各自的
   * `renderWords` / `renderImages` 一行不改 —— 它们的内部状态（`wordsState` /
   * `imageListState`）也因此天然保留，来回切不会丢。
   */
  var blacklistState = { tab: "words" };
  var regexListState = {
    editing: 0, rulesFor: 0, offset: 0, limit: 500, query: "",
    ruleEditing: 0, importHint: ""
  };
  var builtinRuleState = { editing: "", editingRow: null };

  async function renderBlacklist(host, sub) {
    if (activeView && activeView !== "blacklist") return;
    var tabs = ["words", "images", "regex", "builtin"];
    var tab = tabs.indexOf(sub) >= 0 ? sub : blacklistState.tab;
    blacklistState.tab = tab;
    var panes = {
      words: document.getElementById("view-words"),
      images: document.getElementById("view-images"),
      regex: document.getElementById("view-regex"),
      builtin: document.getElementById("view-builtin")
    };
    Object.keys(panes).forEach(function (key) {
      if (!panes[key]) panes[key] = el("div", { class: "subview", id: "view-" + key });
      panes[key].hidden = key !== tab;
    });
    var bar = el("div", { class: "subtabs", role: "tablist" });
    [
      ["words", "文字词表", "管理用户创建的关键词词表"],
      ["images", "图片黑名单", "管理图片哈希和感知哈希黑名单"],
      ["regex", "自定义正则", "管理用户编写的正则规则组"],
      ["builtin", "系统内置规则", "配置由插件代码实现的专门检测能力"]
    ].forEach(function (item) {
      var btn = el("button", { class: "subtab", type: "button" }, item[1]);
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", String(tab === item[0]));
      btn.setAttribute("title", item[2]);
      btn.addEventListener("click", function () { renderBlacklist(host, item[0]); });
      bar.appendChild(btn);
    });
    host.replaceChildren(bar, panes.words, panes.images, panes.regex, panes.builtin);
    if (tab === "words") await renderWords(panes.words);
    else if (tab === "images") await renderImages(panes.images);
    else if (tab === "regex") await renderRegexLists(panes.regex);
    else await renderBuiltinRules(panes.builtin);
  }
  /* ── 词表（新系统：可以自己建的词表实体）─────────────────────────
   *
   * 用户 2026-10-13：把"词表"从「三种固定种类 + 一堆分群开关」变成**可以自己建的实体**
   * 每份表独立保存生效群、动作和词条。
   *
   * ★ 前端**不写死**任何种类/字段：列表、群清单、后果全部来自后端。
   * ★ 「不生效」必须显式标出来（见 scopeInfoOf）。
   */
  async function renderWords(host) {
    if (activeView && activeView !== "blacklist") return;
    host.classList.add("ui-stack");
    var r = await call("apiGet", "words/lists");
    if (r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data || {};
    if (!d.ready) { host.replaceChildren(empty(d.message || "存储未就绪，无法读取词表。")); return; }
    var lists = d.lists || [];
    var groups = d.groups || [];
    //: ★ 档位下拉选项来自后端（唯一出处是 core/wordlist_norm.LABELS）——
    //: 前端只缓存，供编辑表单使用，不另抄一份中文档位名。
    wordsState.levelOptions = d.level_options || [];
    wordsState.defaultLevel = Number(d.default_level != null ? d.default_level : 0);

    var catalog = uiPanel("文字词表", helpTip(
      "每份词表分别保存生效范围、匹配档位、命中动作与词条。审核时段内命中后直接按表处理，跳过模型。",
      "查看文字词表说明"));
    catalog.body.classList.add("ui-stack");
    var taskOpen = wordsState.editing !== 0 || wordsState.entriesFor > 0;
    var nodes = taskOpen ? [] : [catalog.panel];
    if (taskOpen) {
      var backBar = el("div", { class: "ui-actions" });
      var backBtn = el("button", { class: "btn btn-sm", type: "button" }, "返回词表");
      backBtn.addEventListener("click", function () {
        wordsState.editing = 0; wordsState.entriesFor = 0; renderWords(host);
      });
      backBar.appendChild(backBtn);
      nodes.push(backBar);
    }
    if (!groups.length) {
      catalog.body.appendChild(el("div", { class: "banner" },
        "尚无已配置的群。请先在「群与绑定」配置群，再使用指定群范围。"));
    }

    var status = el("div", { class: "hint", role: "status" });
    var toolbar = el("div", { class: "ui-toolbar" });
    var newBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "新建词表");
    var importBtn = el("button", { class: "btn btn-sm", type: "button" }, "导入…");
    var exportJsonBtn = el("button", { class: "btn btn-sm", type: "button" }, "导出 JSON");
    var exportCsvBtn = el("button", { class: "btn btn-sm", type: "button" }, "导出 CSV");
    var toolbarActions = el("div", { class: "ui-actions" });
    toolbarActions.appendChild(newBtn);
    toolbarActions.appendChild(importBtn);
    toolbar.appendChild(toolbarActions);
    var exportActions = el("div", { class: "ui-actions" });
    exportActions.appendChild(exportJsonBtn);
    exportActions.appendChild(exportCsvBtn);
    toolbar.appendChild(exportActions);
    catalog.body.appendChild(toolbar);
    catalog.body.appendChild(status);

    var editorHost = el("div", { class: "ui-stack" });
    var entriesHost = el("div", { class: "ui-stack" });
    var importHost = el("div", { class: "ui-stack" });
    importHost.hidden = true;

    var table = el("table");
    table.appendChild(el("thead", null,
      "<tr><th>名字</th><th>词条数 / 规则</th><th>生效范围</th><th>后果</th>" +
      "<th>开关</th><th></th></tr>"));
    var tb = el("tbody");
    if (!lists.length) {
      tb.appendChild(el("tr", null,
        '<td colspan="6" class="muted">还没有词表。点「新建词表」建一份。</td>'));
    }
    lists.forEach(function (list) {
      var isDetector = !!list.detector_type && list.detector_type !== "keyword";
      var scope = scopeInfoOf(list);
      var targetLine = (!list.global_scope && (list.targets || []).length)
        ? '<div class="muted" style="font-size:11px">' + esc(list.targets.join("、")) + "</div>"
        : "";
      var levelNote = (!isDetector && list.level_note)
        ? '<div class="muted" style="font-size:11px">档位：' + esc(String(list.level_note)) + "</div>"
        : "";
      var badge = isDetector ? ' <span class="tag tag-ok">内置规则</span>' : "";
      var countText = isDetector ? "规则" : esc(list.entry_count || 0);
      var tr = el("tr", null,
        "<td><strong>" + esc(list.name) + "</strong>" + badge + levelNote + "</td>" +
        "<td>" + countText + "</td>" +
        '<td><span class="tag ' + scope.cls + '">' + esc(scope.text) + "</span>" + targetLine + "</td>" +
        "<td>" + esc(effectSummaryOf(list)) + "</td>" +
        "<td>" + (list.enabled
          ? '<span class="tag tag-ok">开</span>'
          : '<span class="tag">关</span>') + "</td>" +
        "<td></td>");
      var cell = tr.children[5];
      var actions = el("div", { class: "ui-actions" });
      cell.appendChild(actions);
      var rowBtn = function (text, onClick, cls) {
        var btn = el("button", { class: "btn btn-sm" + (cls ? " " + cls : ""), type: "button" }, text);
        btn.addEventListener("click", onClick);
        return btn;
      };
      actions.appendChild(rowBtn("编辑", function () {
        wordsState.editing = list.id; wordsState.entriesFor = 0; renderWords(host);
      }));
      if (!isDetector) {
        actions.appendChild(rowBtn("词条", function () {
          wordsState.entriesFor = list.id; wordsState.editing = 0;
          wordsState.offset = 0; wordsState.query = "";
          renderWords(host);
        }));
      }
      actions.appendChild(rowBtn("试算", function () { previewList(status, list); }));
      if (!isDetector) {
        actions.appendChild(rowBtn("删除", function () { deleteList(host, list); }, "btn-danger"));
      }
      tb.appendChild(tr);
    });
    table.appendChild(tb);
    var tableScroll = el("div", { class: "table-scroll" });
    tableScroll.appendChild(table);
    catalog.body.appendChild(tableScroll);

    if (wordsState.editing === -1) {
      nodes.push(editorHost);
      paintEditor(editorHost, groups, null, function () { renderWords(host); }, status, host);
    } else if (wordsState.editing > 0) {
      var editing = null;
      lists.forEach(function (item) { if (item.id === wordsState.editing) editing = item; });
      if (editing) {
        nodes.push(editorHost);
        paintEditor(editorHost, groups, editing, function () { renderWords(host); }, status, host);
      }
    }
    if (wordsState.entriesFor > 0) {
      nodes.push(entriesHost);
      //: ⚠️ 第三个参数是**函数**，不是 DOM 节点（曾经传成 `host` ⇒ 增删词条时
      //: `rerender()` 抛 TypeError，页面看着"点了没反应"）。用全量重渲染，
      //: 这样列表的「词条数」列也跟着更新 —— 只刷词条表会让那个数字停在旧值。
      paintEntries(entriesHost, wordsState.entriesFor, function () { renderWords(host); });
    }
    if (!taskOpen) {
      importBtnWrap(importHost, importBtn, function () { renderWords(host); }, host);
      nodes.push(importHost);
    }
    if (wordsState.importHint) nodes.push(el("div", { class: "hint" }, esc(wordsState.importHint)));

    host.replaceChildren.apply(host, nodes);

    newBtn.addEventListener("click", function () {
      wordsState.editing = -1; wordsState.entriesFor = 0; renderWords(host);
    });
    importBtn.addEventListener("click", function () {
      importHost.hidden = !importHost.hidden;
      importBtn.textContent = importHost.hidden ? "导入…" : "收起导入";
    });
    exportJsonBtn.addEventListener("click", function () { doWordlistExport(status, "json"); });
    exportCsvBtn.addEventListener("click", function () { doWordlistExport(status, "csv"); });
  }

  /* 导入面板（只在展开时可见）。单击「预演导入」走两步：预演 → 确认 → 落库。 */
  function importBtnWrap(importHost, importBtn, after, host) {
    var area = el("textarea", { class: "importText", rows: "6" });
    area.setAttribute("placeholder", "粘贴 JSON、CSV 或一行一词的 TXT");
    var fileInput = el("input", { type: "file", accept: ".json,.csv,.txt,text/plain,text/csv,application/json" });
    fileInput.addEventListener("change", function () {
      var files = fileInput.files || [];
      if (!files.length) return;
      try {
        var reader = new FileReader();
        reader.onload = function () { area.value = String(reader.result || ""); };
        reader.readAsText(files[0]);
      } catch (e) { /* 沙箱里没有 FileReader：让用户直接粘贴 */ }
    });
    var goBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "预演导入");
    var hint = el("div", { class: "hint" });
    hint.setAttribute("role", "status");
    goBtn.addEventListener("click", function () {
      var into = !!rInto.input.checked;
      var create = !!rCreate.input.checked;
      var target = into ? String(targetSel.value || "") : "";
      if (into && !target) {
        hint.textContent = "选了「全部并入」但还没挑词表 —— 先在右边选一张。";
        return;
      }
      goBtn.disabled = true;
      runImportPreview(area.value, hint, goBtn, after, host, {
        target_list_id: into ? Number(target) : null,
        //: 「按名字」模式下，无名文件落到**当前选中的词表**（不再一律落「导入词表」）；
        //: 「每张都新建」模式下必须传 null，否则无名文件又会被吸进当前表 ——
        //: 那正是用户抱怨的"我明明选了新建，它却并进去了"。
        current_list_id: (into || create) ? null : (wordsState.list_id || null)
      }).finally(function () { goBtn.disabled = false; });
    });
    var importer = uiPanel("导入词表", helpTip(
      "支持 JSON、CSV 和一行一词的 TXT。预演会显示新增、重复及非法词条数量，确认后写入。可按名称合并、合并到指定词表或为每张表新建。",
      "查看词表导入说明"));
    importer.body.classList.add("ui-stack");
    var box = importer.panel;
    var sourceGrid = el("div", { class: "ui-form-stack" });
    sourceGrid.appendChild(uiField("导入文件", fileInput));
    sourceGrid.appendChild(uiField("导入内容", area));
    importer.body.appendChild(sourceGrid);

    //: ★ 2026-10-19（用户报「不能每导入一次就新建一个词表」）：
    //: 三选一 —— 按文件里的名字（原行为）/ **并入现有某张表** / 新建。
    //: 选「并入现有」时，文件里的词表列会被**忽略**，预演会明确说"合并了哪几张表"。
    function radio(name, value, label, checked) {
      var input = el("input", { type: "radio", name: name, value: value });
      input.checked = !!checked;
      var lab = el("label");
      lab.appendChild(input);
      lab.appendChild(el("span", null, " " + label));
      return { input: input, label: lab };
    }
    var modeName = "ngImportMode";
    var rByName = radio(modeName, "name", "按词表名称合并", true);
    var rInto = radio(modeName, "into", "合并到指定词表", false);
    var targetSel = el("select", { class: "importTarget" });
    targetSel.appendChild(el("option", { value: "" }, "（选择词表…）"));
    var rCreate = radio(modeName, "create", "全部新建词表", false);
    var modeHelp = helpTip("", "查看合并方式说明");
    var modeHeading = el("div", { class: "ui-field-label" }, "导入方式");
    modeHeading.appendChild(modeHelp);
    var choices = el("div", { class: "ui-choice-list" });
    choices.appendChild(rByName.label);
    choices.appendChild(rInto.label);
    choices.appendChild(rCreate.label);
    var modeField = el("div", { class: "ui-field" });
    modeField.appendChild(modeHeading);
    modeField.appendChild(choices);
    importer.body.appendChild(modeField);
    var targetField = uiField("目标词表", targetSel);
    importer.body.appendChild(targetField);
    var modeHint = modeHelp.querySelector(".help-tip-body");

    /* 选择框只在「并入」时才有意义 —— 一直摆着会让人以为"按名字"也要选目标。
     * 用 hidden 而不是重建节点：重建会让已选的词表**被清空**，而用户看不出来。 */
    function syncImportMode() {
      targetField.hidden = !rInto.input.checked;
      modeHint.textContent = rInto.input.checked
        ? "文件内全部词条合并到指定词表，文件中的词表名称将被忽略。"
        : (rCreate.input.checked
          ? "文件中的每张表分别新建，无名文件也会新建词表。"
          : "与现有词表同名时合并，其余名称新建。无名文件合并到当前选中词表。");
    }
    [rByName, rInto, rCreate].forEach(function (r) {
      r.input.addEventListener("change", syncImportMode);
    });
    syncImportMode();

    // 现有词表清单（复用既有读接口，不新造）
    call("apiGet", "words/lists", {}).then(function (r) {
      var rows = (r && r.data && r.data.lists) || [];
      rows.forEach(function (w) {
        if (w.detector_type && w.detector_type !== "keyword") return;
        targetSel.appendChild(el("option", { value: String(w.id || "") },
          esc(String(w.name || "（未命名）") + "（" + Number(w.entry_count || 0) + " 条）")));
      });
      //: 默认预选"当前正在看的那张表" —— 用户点了哪张表的导入，多半就是想并进它。
      if (wordsState.list_id) targetSel.value = String(wordsState.list_id);
    }).catch(function () { /* 拿不到就手选；不阻断 */ });

    var row = el("div", { class: "ui-panel-footer ui-actions" });
    row.appendChild(goBtn);
    box.appendChild(row);
    row.appendChild(hint);
    importHost.replaceChildren(box);
    return importHost;
  }

  async function runImportPreview(content, hint, goBtn, after, host, opts) {
    var o = opts || {};
    var text = String(content || "").trim();
    if (!text) { hint.textContent = "先粘贴要导入的内容。"; return; }
    hint.textContent = "预演中…";
    var res = await call("apiPost", "words/import_preview", {
      content: text,
      target_list_id: o.target_list_id == null ? null : Number(o.target_list_id),
      current_list_id: o.current_list_id == null ? null : Number(o.current_list_id)
    });
    if (!res.ok) { hint.textContent = "预演失败：" + res.message; return; }
    var d = res.data || {};
    if (!d.ready) { hint.textContent = d.message || "无法预演（存储未就绪？）"; return; }
    var totals = d.totals || {};
    var preview = d.preview || {};
    var lines = [];
    //: ★ 并入指定词表时必须**显式说出来**（多表合一是不可逆的语义合并）。
    if (d.merge_notice) {
      lines.push("⚠️ " + esc(String(d.merge_notice)));
    } else if (d.target && d.target.exists) {
      lines.push("将**并入**『" + esc(String(d.target.name || "")) + "』（不受文件里的词表名影响）。");
    }
    lines.push("识别为 " + String(d.format || "").toUpperCase() + "。" +
      "将新建 " + Number(totals.create || 0) + " 份、并入 " + Number(totals.merge || 0) + " 份。" +
      "（缺失的「群内警告」等列按「不勾」处理；单个词超过 200 字会被算作非法）");
    lines.push("合计：新增 " + Number(totals.added || 0) + " 条 · 重复跳过 " +
      Number(totals.duplicate || 0) + " 条 · 非法 " + Number(totals.invalid || 0) + " 条。");
    //: ★ 缺「匹配档位」列时后端会给出**带计数**的说明，必须照实转述（不许静默）。
    if (d.level_note) lines.push("⚠️ " + esc(String(d.level_note)));
    (d.lists || []).forEach(function (p) {
      var label = (p.action === "create" ? "新建" : "并入") + "「" + (p.name || "（无名）") + "」";
      var detail = "新增 " + Number(p.added || 0) + " · 重复 " + Number(p.duplicate || 0) +
        " · 非法 " + Number(p.invalid || 0);
      if ((p.samples || []).length) detail += "；样例：" + p.samples.join("、");
      if ((p.invalid_samples || []).length) detail += "；非法样例：" + p.invalid_samples.join("、");
      lines.push(label + "：" + detail);
    });
    lines.push("预计命中近期历史 " + Number(preview.hit_messages || 0) + " 条（扫描 " +
      Number(preview.scanned || 0) + " 条" + (preview.capped ? "，**只扫了前 " +
      Number(preview.scanned || 0) + " 条**" : "") + "）。");
    // ★ 有多少条词**真正参与了试算** / 有没有因超上限被截断 —— 截断必须有可见数字。
    if (preview.available === false) {
      lines.push("⚠️ 试算不可用：" + esc(preview.message || "词表服务未就绪") +
        "（不影响导入本身，但「会不会误伤」这次看不到）。");
    } else {
      lines.push("参与试算的词 " + Number(preview.word_count || 0) + " 条" +
        (preview.words_capped ? "（⚠️ **词条数超上限，已截断**，超出的词没有参与试算）" : "") + "。");
    }
    if (d.truncated) {
      lines.push("⚠️ 导入内容超过上限（" + Number((d.limits && d.limits.words) || 0) +
        " 条 / " + Number((d.limits && d.limits.bytes) || 0) + " 字节），**已截断**。");
    }
    hint.textContent = "";

    var replaceCb = el("input", { type: "checkbox" });
    replaceCb.classList.add("replaceCb");
    var replaceLab = el("label", { class: "modal-line ui-check-card" });
    replaceLab.appendChild(replaceCb);
    replaceLab.appendChild(el("span", null,
      "用导入内容替换**目标表**的全部词条（默认只并入、不删除；替换不可恢复）"));
    var confirmed = await confirmDialog({
      title: "导入预演结果 —— 确认后才落库",
      lines: lines,
      extra: replaceLab,
      confirmText: "确认导入",
      cancelText: "取消"
    });
    if (!confirmed) { hint.textContent = "已取消（没有写入任何数据）。"; return; }
    hint.textContent = "落库中…";
    var applyRes = await call("apiPost", "words/import_apply", {
      content: text, replace: !!replaceCb.checked,
      target_list_id: o.target_list_id == null ? null : Number(o.target_list_id),
      current_list_id: o.current_list_id == null ? null : Number(o.current_list_id)
    });
    if (!applyRes.ok) { hint.textContent = "导入失败：" + applyRes.message; return; }
    var a = applyRes.data || {};
    if (!a.ready) { hint.textContent = a.message || "导入失败（存储未就绪？）"; return; }
    var t = a.totals || {};
    if (a.partial) {
      // ★ 部分成功：**不许**说成"全成功" —— 已写入的不会回滚，必须让人知道。
      wordsState.importHint = "⚠️ 导入**部分成功**：" + Number(t.ok || 0) + " 张表成功、" +
        Number(t.failed || 0) + " 张失败；**已写入的不会回滚**。" +
        "（新增 " + Number(t.added || 0) + " 条 · 删除 " + Number(t.removed || 0) +
        " 条 · 非法 " + Number(t.invalid || 0) + " 条）失败的表请单独重试。";
    } else {
      wordsState.importHint = "导入完成：新增 " + Number(t.added || 0) + " 条 · 删除 " +
        Number(t.removed || 0) + " 条 · 非法 " + Number(t.invalid || 0) + " 条 · 失败 " +
        Number(t.failed || 0) + " 张表。";
    }
    after();
  }

  /* 新建 / 编辑一份词表的表单。★ 后果与生效范围全部按 list_id 保存。 */
  function paintEditor(host, groups, existing, after, status, rerenderHost) {
    var list = existing || {};
    var isDetector = !!list.detector_type && list.detector_type !== "keyword";
    var editor = uiPanel(
      existing ? ((isDetector ? "编辑内置规则 · " : "编辑词表 · ") + list.name) : "新建词表"
    );
    var wrap = editor.panel;
    editor.body.classList.add("ui-form-stack", "ui-form-stack-wide");
    var basic = uiFieldGroup("基本信息");
    var matching = uiFieldGroup("匹配与范围");
    var actions = uiFieldGroup("命中处理");
    editor.body.appendChild(basic);
    editor.body.appendChild(matching);
    editor.body.appendChild(actions);

    var nameInput = el("input", { class: "nameInput", placeholder: "例如，广告与引流" });
    nameInput.value = String(list.name || "");
    if (isDetector) {
      nameInput.readOnly = true;
      nameInput.setAttribute("aria-readonly", "true");
    }
    basic.appendChild(uiField("词表名称", nameInput));

    // 启用开关 —— 提交**真实值**（原来写死 `enabled: true`，于是"停用"只能是只读展示，
    // 面板上根本没有让用户把一张表停下来的地方）。
    var enabledCb = el("input", { type: "checkbox" });
    enabledCb.classList.add("enabledCb");
    enabledCb.checked = existing ? !!list.enabled : true;
    basic.appendChild(uiField("启用词表", enabledCb));

    // 匹配档位（每张表自己的；库里 -1 = 跟随全局）
    var levelOpts = (wordsState.levelOptions || []).slice();
    if (!levelOpts.length) {
      //: 后端没给选项时（旧版后端 / 请求异常）的兜底。**只写短名** ——
      //: 完整文案的唯一定义在后端 ``core/wordlist_norm.LABELS``，这里不复制。
      levelOpts = [
        { value: -1, label: "跟随全局（" + Number(wordsState.defaultLevel || 0) + "）" },
        { value: 0, label: "0 严格" },
        { value: 1, label: "1 去噪" },
        { value: 2, label: "2 去噪 + 繁简" },
        { value: 3, label: "3 去噪 + 繁简 + 数字（推荐）" }
      ];
    }
    var levelSel = el("select", { class: "levelSel" });
    levelOpts.forEach(function (opt) {
      levelSel.appendChild(el("option", { value: String(opt.value) },
        esc(String(opt.label == null ? "" : opt.label))));
    });
    var currentLevel = (existing && list.match_level != null) ? String(list.match_level) : "-1";
    levelSel.value = levelSel.querySelector('option[value="' + currentLevel + '"]')
      ? currentLevel : "-1";
    var levelField = uiField("匹配档位", levelSel,
      "跟随全局使用设置页默认档位。指定档位将固定用于本表。较高档位可归一化噪声、繁简与数字，提高匹配范围。");
    levelField.hidden = isDetector;
    matching.appendChild(levelField);

    // 生效范围三选一
    var scopeSel = el("select", { class: "scopeSel" });
    scopeSel.appendChild(el("option", { value: "global" }, "全局（含以后新增的群）"));
    scopeSel.appendChild(el("option", { value: "targets" }, "选定群（从已配置的群中多选）"));
    scopeSel.appendChild(el("option", { value: "off" }, "不生效"));
    var initialScope = "global";
    if (existing) {
      if (list.global_scope) initialScope = "global";
      else if ((list.targets || []).length) initialScope = "targets";
      else initialScope = "off";
    }
    scopeSel.value = initialScope;
    matching.appendChild(uiField("生效范围", scopeSel));

    // 选定群（多选）
    var targetBox = el("div", { class: "checks targetBox ui-choice-list" });
    var picked = {};
    (list.targets || []).forEach(function (t) { picked[t] = true; });
    groups.forEach(function (g) {
      var cb = el("input", { type: "checkbox" });
      cb.classList.add("targetCb");
      cb.setAttribute("data-group-ref", g.group_ref);
      cb.checked = !!picked[g.group_ref];
      var lab = el("label");
      lab.appendChild(cb);
      // 群名优先（备注 > 平台群名 > 裸标识）—— 与其它群下拉同一口径，标识不再排在最前。
      lab.appendChild(el("span", null, esc(groupLabelOf(g))));
      targetBox.appendChild(lab);
    });
    if (!groups.length) {
      targetBox.appendChild(el("span", { class: "muted" }, "（没有已配置的群可选）"));
    }
    var targetLine = el("div", { class: "ui-field" });
    targetLine.appendChild(el("div", { class: "ui-field-label" }, "选定群"));
    targetLine.appendChild(targetBox);
    targetLine.hidden = initialScope !== "targets";
    matching.appendChild(targetLine);
    scopeSel.addEventListener("change", function () { targetLine.hidden = scopeSel.value !== "targets"; });

    // 后果
    var effectBox = el("div", { class: "checks ui-choice-list" });
    function effectCb(label, key, checked) {
      var cb = el("input", { type: "checkbox" });
      cb.classList.add("effectCb");
      cb.setAttribute("data-effect", key);
      cb.checked = !!checked;
      var lab = el("label");
      lab.appendChild(cb);
      lab.appendChild(el("span", null, esc(label)));
      effectBox.appendChild(lab);
      return cb;
    }
    var recallCb = effectCb("撤回消息", "recall", list.recall);
    var warnCb = effectCb("群内警告", "warn", list.warn);
    var notifyCb = effectCb("邮件通知管理员", "notify", list.notify);
    var muteCb = effectCb("禁言", "mute", list.mute);
    var effectLine = el("div", { class: "ui-field" });
    var effectHeading = el("div", { class: "ui-field-label" }, "命中动作");
    effectHeading.appendChild(helpTip("命中后跳过模型并按本表动作执行，不受普通违规的阈值和动作限制。仍遵循审核开关、时段、豁免和演练设置。", "查看命中动作说明"));
    effectLine.appendChild(effectHeading);
    effectLine.appendChild(effectBox);
    effectLine.appendChild(el("div", { class: "hint" }, "命中后直接执行勾选的动作，全部留空时只记录。"));
    actions.appendChild(effectLine);

    var muteInput = el("input", { type: "number", class: "muteInput", min: "0", step: "1" });
    muteInput.value = String(Number(list.mute_seconds == null ? 600 : list.mute_seconds));
    actions.appendChild(uiField("禁言时长（秒）", muteInput, "勾选禁言后使用本表的固定时长，填 0 秒跳过禁言。"));


    // v0.71.0：图片文字本地 OCR（仅文字词表；图片黑名单表没有这个开关）。
    var ocrCb = el("input", { type: "checkbox" });
    ocrCb.classList.add("ocrCb");
    ocrCb.checked = isDetector ? true : !!list.ocr_image_text;
    ocrCb.disabled = isDetector;
    matching.appendChild(uiField("识别图片中的文字", ocrCb,
      isDetector
        ? "内置规则固定检测消息正文和图片 OCR 文本。"
        : "图片在本地进行 OCR，识别文字用于本表匹配并入库供查询。请先在设置页确认 OCR 引擎就绪。"));

    // 严重度
    var sevInput = el("input", { type: "number", class: "sevInput", min: "0", max: "10", step: "1" });
    sevInput.value = String(Number(list.severity != null ? list.severity : 10));
    actions.appendChild(uiField("严重度（0–10）", sevInput, "用于违规记录，不受群处置阈值限制。"));

    var st = el("div", { class: "hint" });
    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, isDetector ? "保存规则" : "保存词表");
    var cancelBtn = el("button", { class: "btn btn-sm", type: "button" }, "取消");
    cancelBtn.addEventListener("click", function () { wordsState.editing = 0; after(); });
    saveBtn.addEventListener("click", async function () {
      var pickedTargets = [];
      targetBox.querySelectorAll("input").forEach(function (cb) {
        if (cb.checked) pickedTargets.push(String(cb.getAttribute("data-group-ref")));
      });
      var body = {
        list_id: existing ? list.id : null,
        name: nameInput.value.trim(),
        enabled: !!enabledCb.checked,
        recall: !!recallCb.checked,
        warn: !!warnCb.checked,
        notify: !!notifyCb.checked,
        mute: !!muteCb.checked,
        mute_seconds: Number(muteInput.value || 0),
        severity: Number(sevInput.value || 10),
        global_scope: scopeSel.value === "global",
        ocr_image_text: isDetector ? true : !!ocrCb.checked,
        targets: scopeSel.value === "targets" ? pickedTargets : []
      };
      /* ⚠️ 空串必须当"没选"而不是 0 —— 这里**不用** Number("")（它等于 0）。
       * 拿不到值就整个不发这个键 ⇒ 后端保持库里原值（不会把用户设过的档位冲掉）。 */
      var levelText = isDetector ? "" : (levelSel.value == null ? "" : String(levelSel.value).trim());
      if (levelText !== "") {
        var levelNum = parseInt(levelText, 10);
        if (!isNaN(levelNum)) body.match_level = levelNum;
      }
      if (!body.name) { st.textContent = "请先填词表名。"; return; }
      saveBtn.disabled = true;
      st.textContent = "保存中…";
      var res = await call("apiPost", "words/list_save", body);
      saveBtn.disabled = false;
      if (!res.ok) { st.textContent = "保存失败：" + res.message; return; }
      wordsState.editing = 0;
      if (status) status.textContent = "已保存「" + body.name + "」。";
      after();
    });
    var bar = el("div", { class: "ui-panel-footer ui-actions" });
    bar.appendChild(saveBtn);
    bar.appendChild(cancelBtn);
    bar.appendChild(st);
    wrap.appendChild(bar);
    host.replaceChildren(wrap);
  }

  /* 某份词表的词条管理：分页 + 搜索 + 单条增删。 */
  function paintEntries(host, listId, rerender) {
    var entriesPanel = uiPanel("词条管理");
    entriesPanel.body.classList.add("ui-stack");
    var wrap = entriesPanel.panel;
    var searchInput = el("input", { placeholder: "搜索词条（部分匹配）" });
    searchInput.value = wordsState.query || "";
    var addInput = el("input", { placeholder: "要添加的词" });
    var addBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "添加");
    var searchBtn = el("button", { class: "btn btn-sm", type: "button" }, "搜索");
    var clearBtn = el("button", { class: "btn btn-sm", type: "button" }, "清空搜索");
    var listHost = el("div");
    listHost.classList.add("ui-stack");
    var row = el("div", { class: "ui-form-row" });
    var searchField = uiField("搜索词条", searchInput);
    var searchActions = el("div", { class: "ui-actions" });
    searchActions.appendChild(searchBtn);
    searchActions.appendChild(clearBtn);
    searchField.appendChild(searchActions);
    var addField = uiField("添加词条", addInput);
    var addActions = el("div", { class: "ui-actions" });
    addActions.appendChild(addBtn);
    addField.appendChild(addActions);
    row.appendChild(searchField);
    row.appendChild(addField);
    entriesPanel.body.appendChild(row);
    entriesPanel.body.appendChild(listHost);

    async function refresh() {
      var res = await call("apiGet", "words/list_entries", {
        list_id: listId, offset: wordsState.offset, limit: wordsState.limit, q: wordsState.query
      });
      if (!res.ok) { listHost.replaceChildren(empty(res.message)); return; }
      var page = res.data || {};
      if (!page.ready) { listHost.replaceChildren(empty(page.message || "存储未就绪。")); return; }
      var entries = page.entries || [];
      var total = Number(page.total || 0);
      var base = wordsState.offset;
      var table = el("table");
      table.appendChild(el("thead", null,
        '<tr><th style="width:70px">#</th><th>词条</th><th style="width:90px">来源</th><th style="width:90px">操作</th></tr>'));
      var tb = el("tbody");
      if (!entries.length) {
        tb.appendChild(el("tr", null, '<td colspan="4" class="muted">' +
          (wordsState.query ? "没有匹配的词条。" : "这份词表还没有词条。") + "</td>"));
      }
      entries.forEach(function (entry, i) {
        var tr = el("tr", null,
          '<td class="muted">' + (base + i + 1) + "</td>" +
          "<td><code>" + esc(entry.word) + "</code></td>" +
          '<td class="muted">' + esc(entry.source || "") + "</td><td></td>");
        var del = el("button", { class: "btn btn-sm btn-danger", type: "button" }, "删除");
        del.addEventListener("click", async function () {
          var res2 = await call("apiPost", "words/entry_remove", { list_id: listId, word: entry.word });
          if (!res2.ok) { banner("删除失败：" + res2.message, "error"); return; }
          var removed = Number((res2.data && res2.data.removed) || 0);
          banner(removed ? "已删除「" + entry.word + "」。" : "没有删到（可能已经不存在）。");
          rerender();
        });
        tr.children[3].appendChild(del);
        tb.appendChild(tr);
      });
      table.appendChild(tb);
      var shownTo = Math.min(base + entries.length, total);
      var pageNo = entries.length ? Math.floor(base / wordsState.limit) + 1 : 0;
      var pageCount = Math.max(1, Math.ceil(total / wordsState.limit));
      var pager = el("div", { class: "ui-panel-footer ui-actions" });
      var prev = el("button", { class: "btn btn-sm", type: "button" }, "上一页");
      var next = el("button", { class: "btn btn-sm", type: "button" }, "下一页");
      prev.disabled = base <= 0;
      next.disabled = shownTo >= total;
      prev.addEventListener("click", function () {
        wordsState.offset = Math.max(0, base - wordsState.limit); refresh();
      });
      next.addEventListener("click", function () {
        wordsState.offset = base + wordsState.limit; refresh();
      });
      pager.appendChild(prev);
      pager.appendChild(next);
      pager.appendChild(el("span", { class: "hint" },
        "共 " + total + " 条" + (entries.length ? "，当前显示第 " + (base + 1) + "–" + shownTo +
          " 条（第 " + pageNo + "/" + pageCount + " 页）" : "")));
      var tableScroll = el("div", { class: "table-scroll" });
      tableScroll.appendChild(table);
      listHost.replaceChildren(tableScroll, pager);
    }

    addBtn.addEventListener("click", async function () {
      var word = addInput.value.trim();
      if (!word) { banner("请先填词条。", "error"); return; }
      var res = await call("apiPost", "words/entry_add", { list_id: listId, word: word });
      if (!res.ok) { banner("添加失败：" + res.message, "error"); return; }
      banner(res.data && res.data.changed ? "已添加。" : "这条词已经存在。");
      addInput.value = "";
      rerender();
    });
    function doSearch() { wordsState.query = searchInput.value.trim(); wordsState.offset = 0; refresh(); }
    searchBtn.addEventListener("click", doSearch);
    clearBtn.addEventListener("click", function () {
      searchInput.value = ""; wordsState.query = ""; wordsState.offset = 0; refresh();
    });
    searchInput.addEventListener("keydown", function (ev) { if (ev.key === "Enter") doSearch(); });

    host.replaceChildren(wrap);
    refresh();
  }

  /* ── 自定义正则（独立于文字词表）────────────────────────────── */
  function regexActionChecks(box, item) {
    var keys = [
      ["recall", "撤回消息"], ["warn", "群内警告"], ["notify", "邮件通知管理员"],
      ["mute", "禁言"]
    ];
    var result = {};
    keys.forEach(function (pair) {
      var cb = el("input", { type: "checkbox" });
      cb.checked = !!item[pair[0]];
      var lab = el("label");
      lab.appendChild(cb);
      lab.appendChild(el("span", null, " " + pair[1]));
      box.appendChild(lab);
      result[pair[0]] = cb;
    });
    return result;
  }

  function regexGroupPicker(box, groups, selected) {
    var picked = {};
    (selected || []).forEach(function (x) { picked[String(x)] = true; });
    groups.forEach(function (g) {
      var ref = String(g.group_ref || "");
      var cb = el("input", { type: "checkbox" });
      cb.setAttribute("data-group-ref", ref);
      cb.checked = !!picked[ref];
      var lab = el("label");
      lab.appendChild(cb);
      lab.appendChild(el("span", null, " " + (g.label || g.name || ref)));
      box.appendChild(lab);
    });
  }

  function regexSelectedTargets(box) {
    var picked = [];
    box.querySelectorAll("input").forEach(function (cb) {
      if (cb.checked) picked.push(String(cb.getAttribute("data-group-ref") || ""));
    });
    return picked.filter(Boolean);
  }

  async function renderRegexLists(host) {
    if (activeView && activeView !== "blacklist") return;
    host.classList.add("ui-stack");
    var res = await call("apiGet", "regexlists/list", {});
    if (res.cancelled) return;
    if (!res.ok) { host.replaceChildren(empty(res.message)); return; }
    var data = res.data || {};
    if (!data.ready) { host.replaceChildren(empty(data.message || "存储未就绪")); return; }
    var lists = data.lists || [];
    var groups = data.groups || [];
    if (regexListState.rulesFor > 0) {
      var active = lists.filter(function (x) { return Number(x.id) === Number(regexListState.rulesFor); })[0];
      if (!active) { regexListState.rulesFor = 0; return renderRegexLists(host); }
      host.replaceChildren(await paintRegexRules(active, host));
      return;
    }
    if (regexListState.editing !== 0) {
      var existing = regexListState.editing > 0
        ? lists.filter(function (x) { return Number(x.id) === Number(regexListState.editing); })[0] : null;
      paintRegexEditor(host, groups, existing || null, data, function () { renderRegexLists(host); });
      return;
    }
    var panel = uiPanel("自定义正则", helpTip(
      "规则组与文字词表、图片黑名单同级。每条正则按原样匹配当前提取文本，规则组拥有独立的生效范围、动作、严重度和图片 OCR 设置。", "查看自定义正则说明"));
    panel.body.classList.add("ui-stack");
    var status = el("div", { class: "hint", role: "status" });
    var toolbar = el("div", { class: "ui-toolbar" });
    var newBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "新建规则组");
    var importBtn = el("button", { class: "btn btn-sm", type: "button" }, "导入");
    var exportJson = el("button", { class: "btn btn-sm", type: "button" }, "导出 JSON");
    var exportCsv = el("button", { class: "btn btn-sm", type: "button" }, "导出 CSV");
    var toolbarActions = el("div", { class: "ui-actions" });
    [newBtn, importBtn, exportJson, exportCsv].forEach(function (b) { toolbarActions.appendChild(b); });
    toolbar.appendChild(toolbarActions);
    panel.body.appendChild(toolbar);
    panel.body.appendChild(status);
    if (!data.hard_timeout) {
      panel.body.appendChild(el("div", { class: "banner" },
        "当前运行环境没有正则硬超时引擎，保存仍可用，但复杂表达式可能占用事件循环。请安装插件依赖 requirements.txt 中的 regex。"));
    }
    var importArea = el("div", { class: "ui-stack" });
    importArea.hidden = true;
    var importText = el("textarea", { rows: "5", placeholder: "粘贴自定义正则 JSON 或 CSV" });
    var previewImportBtn = el("button", { class: "btn btn-sm", type: "button" }, "预演导入");
    var applyImportBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "确认导入");
    var importStatus = el("div", { class: "hint", role: "status" });
    var importBar = el("div", { class: "ui-actions" });
    importBar.appendChild(previewImportBtn);
    importBar.appendChild(applyImportBtn);
    importArea.appendChild(uiField("导入内容", importText));
    importArea.appendChild(importBar);
    importArea.appendChild(importStatus);
    panel.body.appendChild(importArea);

    var table = el("table");
    table.appendChild(el("thead", null,
      "<tr><th>规则组</th><th>规则数</th><th>生效范围</th><th>处置</th><th>开关</th><th>操作</th></tr>"));
    var tb = el("tbody");
    if (!lists.length) {
      tb.appendChild(el("tr", null, '<td colspan="6" class="muted">还没有自定义正则规则组。</td>'));
    }
    lists.forEach(function (item) {
      var scope = scopeInfoOf(item);
      var tr = el("tr", null,
        "<td><strong>" + esc(item.name) + "</strong>" +
          '<div class="muted" style="font-size:11px">正则表达式</div></td>' +
        "<td>" + Number(item.rule_count || 0) + "</td>" +
        '<td><span class="tag ' + scope.cls + '">' + esc(scope.text) + "</span></td>" +
        "<td>" + esc(effectSummaryOf(item)) + "</td>" +
        "<td>" + (item.enabled ? '<span class="tag tag-ok">开</span>' : '<span class="tag">关</span>') + "</td><td></td>");
      var ops = el("div", { class: "ui-actions" });
      function addBtn(text, fn, cls) {
        var b = el("button", { class: "btn btn-sm" + (cls ? " " + cls : ""), type: "button" }, text);
        b.addEventListener("click", fn); ops.appendChild(b);
      }
      addBtn("编辑", function () { regexListState.editing = item.id; renderRegexLists(host); });
      addBtn("规则", function () { regexListState.rulesFor = item.id; regexListState.offset = 0; regexListState.query = ""; renderRegexLists(host); });
      addBtn("试算", async function () {
        status.textContent = "试算中…";
        var r = await call("apiGet", "regexlists/preview", { list_id: item.id });
        if (!r.ok) { status.textContent = "试算失败：" + r.message; return; }
        var d = r.data || {};
        status.textContent = "扫描 " + Number(d.scanned || 0) + " 条历史，预计命中 " +
          Number(d.hit_messages || 0) + " 条，超时消息 " + Number(d.timed_out || 0) + " 条。";
      });
      addBtn("删除", async function () {
        var ok = await confirmDialog({
          title: "删除正则规则组「" + item.name + "」？",
          lines: ["将一并删除 " + Number(item.rule_count || 0) + " 条正则规则，此操作不可恢复。"],
          confirmText: "确认删除", cancelText: "取消"
        });
        if (!ok) return;
        var r = await call("apiPost", "regexlists/delete", { list_id: item.id });
        if (!r.ok) { status.textContent = "删除失败：" + r.message; return; }
        renderRegexLists(host);
      }, "btn-danger");
      tr.children[5].appendChild(ops); tb.appendChild(tr);
    });
    table.appendChild(tb);
    var scroll = el("div", { class: "table-scroll" }); scroll.appendChild(table);
    panel.body.appendChild(scroll);
    newBtn.addEventListener("click", function () { regexListState.editing = -1; renderRegexLists(host); });
    importBtn.addEventListener("click", function () { importArea.hidden = !importArea.hidden; });
    previewImportBtn.addEventListener("click", async function () {
      var r = await call("apiPost", "regexlists/import_preview", { content: importText.value });
      if (!r.ok) { importStatus.textContent = "预演失败：" + r.message; return; }
      var plans = (r.data && r.data.plans) || [];
      importStatus.textContent = "将处理 " + plans.length + " 个规则组，其中 " +
        plans.reduce(function (n, p) { return n + (p.valid || []).length; }, 0) + " 条有效规则，" +
        plans.reduce(function (n, p) { return n + (p.invalid || []).length; }, 0) + " 条无效规则。";
    });
    applyImportBtn.addEventListener("click", async function () {
      var r = await call("apiPost", "regexlists/import_apply", { content: importText.value });
      if (!r.ok) { importStatus.textContent = "导入失败：" + r.message; return; }
      var d = r.data || {};
      importStatus.textContent = "导入完成，成功 " + Number((d.totals && d.totals.ok) || 0) +
        " 组，失败 " + Number((d.totals && d.totals.failed) || 0) + " 组。";
      renderRegexLists(host);
    });
    function doExport(fmt) {
      call("apiPost", "regexlists/export", { format: fmt }).then(function (r) {
        if (!r.ok) { status.textContent = "导出失败：" + r.message; return; }
        var d = r.data || {};
        if (!d.ready) { status.textContent = d.message || "导出失败"; return; }
        downloadText(d.filename, d.mime, d.text);
        status.textContent = "已导出 " + Number(d.count || 0) + " 个规则组。";
      });
    }
    exportJson.addEventListener("click", function () { doExport("json"); });
    exportCsv.addEventListener("click", function () { doExport("csv"); });
    host.replaceChildren(panel.panel);
  }

  function paintRegexEditor(host, groups, existing, engineData, after) {
    var item = existing || {};
    var panel = uiPanel(existing ? ("编辑正则规则组 · " + item.name) : "新建正则规则组");
    panel.panel.classList.add("ui-editor-panel");
    panel.body.classList.add("ui-form-stack", "ui-form-stack-wide");
    var status = el("div", { class: "hint", role: "status" });
    var nameInput = el("input", { placeholder: "例如，推广引流正则" }); nameInput.value = item.name || "";
    var enabled = el("input", { type: "checkbox" }); enabled.checked = item.enabled !== false;
    var ocr = el("input", { type: "checkbox" }); ocr.checked = !!item.ocr_image_text;
    var scope = el("select");
    [["global", "全部群"], ["targets", "仅选定群"]].forEach(function (p) {
      scope.appendChild(el("option", { value: p[0] }, p[1]));
    });
    scope.value = item.global_scope === false ? "targets" : "global";
    var targetBox = el("div", { class: "checks ui-choice-list" });
    regexGroupPicker(targetBox, groups, item.targets || []);
    var targetField = uiField("选定群", targetBox); targetField.hidden = scope.value !== "targets";
    scope.addEventListener("change", function () { targetField.hidden = scope.value !== "targets"; });
    var effects = el("div", { class: "checks ui-choice-list" });
    var effectMap = regexActionChecks(effects, item);
    var muteInput = el("input", { type: "number", min: "0", step: "1" });
    muteInput.value = String(Number(item.mute_seconds == null ? 600 : item.mute_seconds));
    var severity = el("input", { type: "number", min: "0", max: "10", step: "1" });
    severity.value = String(Number(item.severity == null ? 10 : item.severity));
    var save = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存规则组");
    var cancel = el("button", { class: "btn btn-sm", type: "button" }, "取消");
    cancel.addEventListener("click", function () { regexListState.editing = 0; after(); });
    var basic = uiFieldGroup("基本信息");
    basic.appendChild(uiField("规则组名称", nameInput));
    basic.appendChild(uiField("启用", enabled));
    basic.appendChild(uiField("生效范围", scope));
    basic.appendChild(targetField);
    var handling = uiFieldGroup("命中处理");
    handling.appendChild(uiField("命中动作", effects, "全部留空时只记录违规。命中后跳过普通模型，并遵循审核总开关、时段、豁免和演练设置。"));
    handling.appendChild(uiField("禁言时长（秒）", muteInput));
    handling.appendChild(uiField("严重度（0–10）", severity));
    var detection = uiFieldGroup("识别能力");
    detection.appendChild(uiField("识别图片中的文字", ocr, "开启后，同一套正则同时匹配提取文本和图片 OCR 文本。"));
    panel.body.appendChild(basic); panel.body.appendChild(handling); panel.body.appendChild(detection);
    panel.body.appendChild(status);
    var actions = el("div", { class: "ui-actions ui-panel-footer" }); actions.appendChild(save); actions.appendChild(cancel);
    panel.panel.appendChild(actions);
    save.addEventListener("click", async function () {
      var name = nameInput.value.trim();
      if (!name) { status.textContent = "请填写规则组名称。"; return; }
      var body = {
        list_id: existing ? existing.id : null, name: name, enabled: enabled.checked,
        global_scope: scope.value === "global", targets: scope.value === "targets" ? regexSelectedTargets(targetBox) : [],
        recall: effectMap.recall.checked, warn: effectMap.warn.checked, notify: effectMap.notify.checked,
        mute: effectMap.mute.checked, mute_seconds: Number(muteInput.value || 0),
        severity: Number(severity.value || 0), ocr_image_text: ocr.checked
      };
      var r = await call("apiPost", "regexlists/save", body);
      if (!r.ok) { status.textContent = "保存失败：" + r.message; return; }
      regexListState.editing = 0; after();
    });
    host.replaceChildren(panel.panel);
  }

  async function paintRegexRules(item, rootHost) {
    var panel = uiPanel("正则规则 · " + item.name);
    panel.body.classList.add("ui-stack");
    var status = el("div", { class: "hint", role: "status" });
    var back = el("button", { class: "btn btn-sm", type: "button" }, "返回自定义正则");
    back.addEventListener("click", function () { regexListState.rulesFor = 0; renderRegexLists(rootHost); });
    var area = el("textarea", { rows: "3", placeholder: "一行一条正则，按原样保存。可使用 (?i) 等内联标志。" });
    var addBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "添加规则");
    area.addEventListener("keydown", function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") addBtn.click();
    });
    addBtn.addEventListener("click", async function () {
      var r = await call("apiPost", "regexlists/rule_add", { list_id: item.id, text: area.value });
      if (!r.ok) { status.textContent = "添加失败：" + r.message; return; }
      status.textContent = "新增 " + Number(r.data.added || 0) + " 条，重复 " + Number(r.data.duplicate || 0) + " 条。";
      area.value = ""; renderRegexLists(rootHost);
    });
    panel.body.appendChild(back);
    panel.body.appendChild(uiField("添加规则", area, "Ctrl + Enter 可快速添加。单条最多 512 字符，每组最多 500 条。"));
    var addBar = el("div", { class: "ui-actions" }); addBar.appendChild(addBtn); panel.body.appendChild(addBar);
    panel.body.appendChild(status);
    var sample = el("input", { placeholder: "输入一段测试文本，只做本地匹配，不发送到群" });
    var testBtn = el("button", { class: "btn btn-sm", type: "button" }, "测试");
    var testStatus = el("div", { class: "hint", role: "status" });
    testBtn.addEventListener("click", async function () {
      testStatus.textContent = "测试中…";
      var r = await call("apiPost", "regexlists/test", { list_id: item.id, text: sample.value });
      if (!r.ok) { testStatus.textContent = "测试失败：" + r.message; return; }
      var d = r.data || {};
      testStatus.textContent = d.matched
        ? ("命中 " + Number((d.matched_rule_ids || []).length) + " 条，耗时 " + Number(d.elapsed_ms || 0).toFixed(2) + " ms。")
        : (d.timed_out ? "匹配超时，未命中；该规则存在高回溯风险。" : "未命中，耗时 " + Number(d.elapsed_ms || 0).toFixed(2) + " ms。");
    });
    var testBar = el("div", { class: "ui-form-stack" }); testBar.appendChild(uiField("测试文本", sample));
    panel.body.appendChild(testBar); panel.body.appendChild(testBtn); panel.body.appendChild(testStatus);
    var res = await call("apiGet", "regexlists/rules", { list_id: item.id, offset: regexListState.offset, limit: regexListState.limit, q: regexListState.query });
    if (!res.ok) { panel.body.appendChild(empty(res.message)); return panel.panel; }
    var page = res.data || {};
    var table = el("table");
    table.appendChild(el("thead", null, "<tr><th style=\"width:65px\">#</th><th>正则表达式</th><th style=\"width:90px\">启用</th><th style=\"width:210px\">操作</th></tr>"));
    var tb = el("tbody");
    var rows = page.rules || [];
    if (!rows.length) tb.appendChild(el("tr", null, '<td colspan="4" class="muted">还没有正则规则。</td>'));
    rows.forEach(function (rule, index) {
      var tr = el("tr");
      tr.appendChild(el("td", { class: "muted" }, String(Number(regexListState.offset) + index + 1)));
      var patternCell = el("td"); patternCell.appendChild(el("code", null, esc(rule.pattern)));
      var toggleCell = el("td"); var cb = el("input", { type: "checkbox" }); cb.checked = !!rule.enabled;
      cb.addEventListener("change", async function () {
        var r = await call("apiPost", "regexlists/rule_toggle", { rule_id: rule.id, enabled: cb.checked });
        if (!r.ok) { cb.checked = !cb.checked; status.textContent = "修改失败：" + r.message; }
      });
      cb.setAttribute("aria-label", "启用正则规则");
      toggleCell.appendChild(wrapSwitch(cb));
      var opCell = el("td"); var ops = el("div", { class: "ui-actions" });
      var edit = el("button", { class: "btn btn-sm", type: "button" }, "编辑");
      edit.addEventListener("click", function () {
        if (regexListState.ruleEditing === rule.id) { regexListState.ruleEditing = 0; renderRegexLists(rootHost); return; }
        regexListState.ruleEditing = rule.id; renderRegexLists(rootHost);
      });
      var del = el("button", { class: "btn btn-sm btn-danger", type: "button" }, "删除");
      del.addEventListener("click", async function () {
        var r = await call("apiPost", "regexlists/rule_remove", { rule_id: rule.id });
        if (!r.ok) { status.textContent = "删除失败：" + r.message; return; }
        renderRegexLists(rootHost);
      });
      ops.appendChild(edit); ops.appendChild(del); opCell.appendChild(ops);
      if (regexListState.ruleEditing === rule.id) {
        var input = el("input"); input.value = rule.pattern; input.style.width = "100%";
        patternCell.replaceChildren(input);
        var save = el("button", { class: "btn btn-sm btn-primary", type: "button" }, "保存");
        save.addEventListener("click", async function () {
          var r = await call("apiPost", "regexlists/rule_update", { rule_id: rule.id, pattern: input.value, enabled: cb.checked });
          if (!r.ok) { status.textContent = "保存失败：" + r.message; return; }
          regexListState.ruleEditing = 0; renderRegexLists(rootHost);
        });
        ops.replaceChildren(save);
      }
      tr.appendChild(patternCell); tr.appendChild(toggleCell); tr.appendChild(opCell); tb.appendChild(tr);
    });
    table.appendChild(tb); var scroll = el("div", { class: "table-scroll" }); scroll.appendChild(table); panel.body.appendChild(scroll);
    return panel.panel;
  }

  /* ── 系统内置规则（代码实现，配置独立存放）──────────────────── */
  async function renderBuiltinRules(host) {
    if (activeView && activeView !== "blacklist") return;
    host.classList.add("ui-stack");
    var res = await call("apiGet", "builtinrules/list", {});
    if (res.cancelled) return;
    if (!res.ok) { host.replaceChildren(empty(res.message)); return; }
    var data = res.data || {};
    if (!data.ready) { host.replaceChildren(empty(data.message || "存储未就绪")); return; }
    var rules = data.rules || [];
    var groups = data.groups || [];
    if (builtinRuleState.editing) {
      var active = rules.filter(function (x) { return x.key === builtinRuleState.editing; })[0];
      if (active) { paintBuiltinEditor(host, groups, active, function () { builtinRuleState.editing = ""; renderBuiltinRules(host); }); return; }
      builtinRuleState.editing = "";
    }
    var panel = uiPanel("系统内置规则", helpTip(
      "这些检测逻辑由插件代码提供，随插件版本更新。名称为 18位身份证号防护 的规则由专门代码校验号码并避免输出原始号码。", "查看系统内置规则说明"));
    panel.body.classList.add("ui-stack", "ui-form-stack");
    var status = el("div", { class: "hint", role: "status" });
    panel.body.appendChild(el("div", { class: "callout" },
      "系统内置规则不能在这里新建或删除。你可以配置启用状态、生效范围、严重度和命中动作。"));
    rules.forEach(function (rule) {
      var scope = scopeInfoOf(rule);
      var card = uiPanel(rule.name + " · v" + rule.version, helpTip(rule.description || "", "查看规则说明"));
      card.body.classList.add("ui-stack");
      card.body.appendChild(el("div", null, esc(rule.description || "")));
      card.body.appendChild(el("div", { class: "hint" }, "检测对象：" + esc(rule.input_description || "由插件声明")));
      var meta = el("div", { class: "ui-actions" });
      meta.appendChild(el("span", { class: "tag " + (rule.enabled ? "tag-ok" : "") }, rule.enabled ? "已启用" : "未启用"));
      meta.appendChild(el("span", { class: "tag " + scope.cls }, scope.text));
      meta.appendChild(el("span", { class: "tag" }, effectSummaryOf(rule)));
      card.body.appendChild(meta);
      var ops = el("div", { class: "ui-actions" });
      var edit = el("button", { class: "btn btn-sm btn-primary", type: "button" }, "配置");
      edit.addEventListener("click", function () { builtinRuleState.editing = rule.key; renderBuiltinRules(host); });
      var preview = el("button", { class: "btn btn-sm", type: "button" }, "试算近期历史");
      preview.addEventListener("click", async function () {
        status.textContent = "试算中…";
        var r = await call("apiGet", "builtinrules/preview", { rule_key: rule.key });
        if (!r.ok) { status.textContent = "试算失败：" + r.message; return; }
        var d = r.data || {};
        status.textContent = "扫描 " + Number(d.scanned || 0) + " 条历史，预计命中 " + Number(d.hit_messages || 0) + " 条。";
      });
      ops.appendChild(edit); ops.appendChild(preview); card.body.appendChild(ops);
      panel.body.appendChild(card.panel);
    });
    panel.body.appendChild(status);
    host.replaceChildren(panel.panel);
  }

  function paintBuiltinEditor(host, groups, rule, done) {
    var panel = uiPanel("配置内置规则 · " + rule.name);
    panel.panel.classList.add("ui-editor-panel");
    panel.body.classList.add("ui-form-stack", "ui-form-stack-wide");
    var status = el("div", { class: "hint", role: "status" });
    panel.body.appendChild(el("div", { class: "callout" }, rule.description || ""));
    var enabled = el("input", { type: "checkbox" }); enabled.checked = !!rule.enabled;
    var scope = el("select");
    [["global", "全部群"], ["targets", "仅选定群"]].forEach(function (p) {
      scope.appendChild(el("option", { value: p[0] }, p[1]));
    });
    scope.value = rule.global_scope ? "global" : "targets";
    var targetBox = el("div", { class: "checks ui-choice-list" });
    regexGroupPicker(targetBox, groups, rule.targets || []);
    var targetField = uiField("选定群", targetBox); targetField.hidden = scope.value !== "targets";
    scope.addEventListener("change", function () { targetField.hidden = scope.value !== "targets"; });
    var effectBox = el("div", { class: "checks ui-choice-list" });
    var effects = regexActionChecks(effectBox, rule);
    var severity = el("input", { type: "number", min: "0", max: "10" });
    severity.value = String(Number(rule.severity == null ? 10 : rule.severity));
    var muteInput = el("input", { type: "number", min: "0" });
    muteInput.value = String(Number(rule.mute_seconds == null ? 600 : rule.mute_seconds));
    var basic = uiFieldGroup("生效与范围");
    basic.appendChild(uiField("启用", enabled));
    basic.appendChild(uiField("生效范围", scope));
    basic.appendChild(targetField);
    var handling = uiFieldGroup("命中处理");
    handling.appendChild(uiField("命中动作", effectBox, "全部留空时只记录违规。"));
    handling.appendChild(uiField("严重度（0–10）", severity));
    handling.appendChild(uiField("禁言时长（秒）", muteInput));
    panel.body.appendChild(basic); panel.body.appendChild(handling);
    panel.body.appendChild(el("div", { class: "hint" },
      "检测内容与行为由代码固定。OCR：" + (rule.requires_ocr ? "固定检查正文和图片 OCR 文本" : "由规则声明") + "。"));
    var save = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存配置");
    var cancel = el("button", { class: "btn btn-sm", type: "button" }, "取消");
    cancel.addEventListener("click", done);
    save.addEventListener("click", async function () {
      var r = await call("apiPost", "builtinrules/save", {
        rule_key: rule.key, enabled: enabled.checked, global_scope: scope.value === "global",
        targets: scope.value === "targets" ? regexSelectedTargets(targetBox) : [],
        recall: effects.recall.checked, warn: effects.warn.checked,
        notify: effects.notify.checked, mute: effects.mute.checked,
        mute_seconds: Number(muteInput.value || 0), severity: Number(severity.value || 0)
      });
      if (!r.ok) { status.textContent = "保存失败：" + r.message; return; }
      done();
    });
    panel.body.appendChild(status);
    var bar = el("div", { class: "ui-actions ui-panel-footer" }); bar.appendChild(save); bar.appendChild(cancel);
    panel.panel.appendChild(bar);
    host.replaceChildren(panel.panel);
  }
  /* 单表试算（只读）：生效条数 + 近期历史预计命中。结果写进状态行。 */
  async function previewList(status, list) {
    status.textContent = "试算中…";
    var res = await call("apiGet", "words/list_preview", { list_id: list.id });
    if (!res.ok) { status.textContent = "试算失败：" + res.message; return; }
    var d = res.data || {};
    if (!d.ready) { status.textContent = d.message || "试算失败（存储未就绪？）"; return; }
    if (d.detector_type === "id_card_18") {
      var builtinText = "「" + list.name + "」为内置规则；近 " + Number(d.scanned || 0) +
        " 条历史正文预计命中 " + Number(d.hit_messages || 0) + " 条" +
        (d.capped ? "（**只扫描了前 " + Number(d.scanned || 0) + " 条**）" : "") + "。";
      status.textContent = builtinText;
      return;
    }
    var text = "「" + list.name + "」生效 " + Number(d.effective_count || 0) + " 条" +
      (d.truncated ? "（**已截断**，超出的词不参与匹配）" : "") +
      "；近 " + Number(d.scanned || 0) + " 条历史预计命中 " + Number(d.hit_messages || 0) + " 条" +
      (d.capped ? "（**只扫了前 " + Number(d.scanned || 0) + " 条**）" : "") + "。";
    /* 档位必须写出来：同一条消息在不同档位下命中可以完全不同，
     * 不写清"按哪一档试算的"，用户会以为"配了却不生效"。
     * 三通道条数也带上 —— 它回答"档位明明开了，为什么只有严格通道有词"。 */
    if (d.level_label) {
      var ch = d.channels || {};
      text += "\n档位：" + d.level_label +
        "（严格 " + Number(ch.strict || 0) + " 词 / 去噪 " + Number(ch.cjk || 0) +
        " 词 / 数字 " + Number(ch.numeric || 0) + " 词）";
    }
    status.textContent = text;
  }

  async function deleteList(host, list) {
    var confirmed = await confirmDialog({
      title: "删除词表「" + list.name + "」？",
      lines: ["将**一并删除**该词表的 " + Number(list.entry_count || 0) + " 条词条与生效范围设置，**不可恢复**。"],
      confirmText: "确认删除",
      cancelText: "取消"
    });
    if (!confirmed) return;
    var res = await call("apiPost", "words/list_delete", { list_id: list.id });
    if (!res.ok) { banner("删除失败：" + res.message, "error"); return; }
    var removed = Number((res.data && res.data.removed) || 0);
    banner("已删除「" + list.name + "」（连同 " + removed + " 条词条）。");
    if (wordsState.editing === list.id) wordsState.editing = 0;
    if (wordsState.entriesFor === list.id) wordsState.entriesFor = 0;
    renderWords(host);
  }

  async function doWordlistExport(status, fmt) {
    status.textContent = "导出中…";
    var res = await call("apiGet", "words/export", { format: fmt });
    if (!res.ok) { status.textContent = "导出失败：" + res.message; return; }
    var d = res.data || {};
    if (!d.ready) { status.textContent = d.message || "存储未就绪，无法导出。"; return; }
    var ok = downloadText(d.filename, d.mime, d.text);
    status.textContent = ok
      ? ("已导出 " + Number(d.count || 0) + " 条词到 " + d.filename +
         (d.truncated ? "（**已截断**）" : ""))
      : "下载失败（浏览器不允许下载？）";
  }

  /* ── 动作证据：每一次处置动作的执行结果（撤回 / 禁言 / 警告 / 通知）──
   *
   * 为什么要有这一页：改造前 ``ActionResult(ok / code / detail)`` 只流进
   * trace / 告警邮件 / 自检台，**一个字都不落库** —— 事后无法回答
   * "谁被禁言了、禁了多久""这个动作到底成没成"。新增的 ``action_evidence``
   * 表就是唯一的落点，这一页是它唯一的面板出口。
   *
   * ⚠️ 成功与失败**都显示**（只记成功等于把失败藏起来）。
   */
  var evState = {
    group_ref: "", offset: 0, limit: 50, snapshot_id: null, known_count: null,
    before_id: null, after_id: null, has_older: false, has_newer: false, busy: false
  };
  //: 连点「翻页/切群」时只认最后一次渲染的结果，避免旧请求回来覆盖新页面。
  var evRenderSeq = 0;

  async function renderEvidence(host) {
    if (activeView && activeView !== "evidence") return;
    host.classList.add("ui-stack");
    var seq = ++evRenderSeq;
    invalidateReadRoutes(["evidence/count", "groups"]);
    var generation = navigationGeneration;
    var beforeId = evState.before_id;
    var afterId = evState.after_id;
    host.replaceChildren(empty("正在读取动作证据…"));
    var q = {
      group_ref: evState.group_ref, limit: evState.limit,
      offset: (beforeId || afterId) ? 0 : evState.offset,
      snapshot_id: evState.snapshot_id
    };
    if (isSafeInteger(evState.known_count) && evState.known_count >= 0) q.known_count = evState.known_count;
    if (beforeId) q.before_id = beforeId;
    if (afterId) q.after_id = afterId;
    var r = await call("apiGet", "evidence/list", q);
    if (seq !== evRenderSeq || !currentRender("evidence", generation) || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data || {};
    if (!d.ready) {
      host.replaceChildren(empty(d.message || "存储未就绪，无法读取动作证据。"));
      return;
    }
    evState.snapshot_id = safeSnapshot(d.snapshot_id);
    evState.before_id = null; evState.after_id = null;
    evState.has_older = d.has_older === true || d.has_more === true;
    evState.has_newer = d.has_newer === true;
    evState.busy = false;

    var nodes = [];
    var filterPanel = uiPanel("筛选动作", helpTip(
      "记录每次处置的成功、失败与跳过结果。消息摘要和 ID 可用于对照违规或原始记录。" +
      "禁言秒数是计划时长，实际请求时长与平台限制见结果说明，0 表示非禁言动作。" +
      "记录按时间倒序，每页最多 " + evState.limit + " 条。",
      "查看动作证据说明"));
    var groupBanner = null;

    if (evState.group_ref) {
      // 提示句写**群名**而不是裸 openid；找不到该群时 groupLabelOf 会退回群标识
      //（不会渲染出 undefined）—— 与其它下拉同一套优先级：备注 > 群名 > 标识。
      var curLabel = groupLabelOf({ group_ref: evState.group_ref });
      groupBanner = el("div", { class: "banner" }, "已按群筛选：" + esc(curLabel) + "。");
      nodes.push(groupBanner);
    }

    // 群筛选下拉
    var row = el("div", { class: "ui-filter-grid" });
    var groupSel = el("select");
    groupSel.appendChild(el("option", { value: "" }, "全部群"));
    setGroupOption(groupSel, evState.group_ref, evState.group_ref);
    groupSel.value = evState.group_ref;
    groupSel.addEventListener("change", function () {
      evState.group_ref = groupSel.value || "";
      evState.offset = 0;
      evState.snapshot_id = null; evState.known_count = null;
      evState.before_id = null; evState.after_id = null;
      evState.has_older = false; evState.has_newer = false;
      renderEvidence(host);
    });
    row.appendChild(uiField("群", groupSel));
    filterPanel.body.appendChild(row);
    nodes.push(filterPanel.panel);

    // 空标识显示为破折号；非空用 copiable（全局事件委托负责复制）。
    function refCellHtml(ref) {
      var text = String(ref === null || ref === undefined ? "" : ref).trim();
      if (!text) return '<span class="muted">—</span>';
      return '<code class="copiable" title="点击复制完整标识">' + esc(text) + "</code>";
    }

    var table = el("table");
    table.appendChild(el("thead", null,
      "<tr><th>时间</th><th>群</th><th>成员</th><th>消息</th><th>动作</th>" +
      "<th>结果</th><th>错误码</th><th>说明</th><th>禁言秒数</th></tr>"));
    var tb = el("tbody");
    var rows = validRows(d.rows);
    if (!rows.length) {
      tb.appendChild(el("tr", null,
        '<td colspan="9" class="muted">该筛选下还没有动作记录。</td>'));
    }
    rows.forEach(function (item) {
      var action = String(item.action || "");
      if (item.dry_run) action += "（演练）";
      var status = String(item.status || "").trim().toLowerCase();
      if (status !== "ok" && status !== "skipped" && status !== "failed") {
        status = item.ok ? "ok" : (
          ["skipped", "suppressed_recent", "dry_run", "disabled", "not_enabled"]
            .indexOf(String(item.code || "")) >= 0 ? "skipped" : "failed");
      }
      var statusTag = status === "ok"
        ? '<span class="tag tag-ok">✅ 成功</span>'
        : (status === "skipped"
          ? '<span class="tag tag-warn">⏳ 跳过</span>'
          : '<span class="tag tag-danger">❌ 失败</span>');
      var excerpt = String(item.message_excerpt || "").trim();
      if (excerpt.length > 100) excerpt = excerpt.slice(0, 100) + "…";
      var links = [];
      if (item.violation_id !== null && item.violation_id !== undefined) {
        links.push("违#" + item.violation_id);
      }
      if (item.raw_id !== null && item.raw_id !== undefined) {
        links.push("原#" + item.raw_id);
      }
      var msgCell = excerpt ? esc(excerpt) : '<span class="muted">（无摘要）</span>';
      if (item.message_id) {
        msgCell += '<br><code class="copiable" title="点击复制消息 ID">' +
          esc(String(item.message_id)) + "</code>";
      }
      if (links.length) {
        msgCell += '<br><span class="muted">' + esc(links.join(" / ")) + "</span>";
      }
      tb.appendChild(el("tr", null,
        "<td>" + esc(fmtTime(item.ts)) + "</td>" +
        "<td>" + refCellHtml(item.group_ref) + "</td>" +
        "<td>" + refCellHtml(item.sender_ref) + "</td>" +
        '<td class="excerpt">' + msgCell + "</td>" +
        "<td>" + esc(action || "—") + "</td>" +
        "<td>" + statusTag + "</td>" +
        "<td>" + esc(item.code || "—") + "</td>" +
        '<td class="excerpt">' + esc(item.detail || "") + "</td>" +
        '<td class="sizes">' + esc(Number(item.mute_seconds || 0)) + "</td>"));
    });
    table.appendChild(tb);
    var resultScroll = el("div", { class: "table-scroll" });
    resultScroll.appendChild(table);
    nodes.push(resultScroll);

    var paint = function () { renderEvidence(host); };
    var pager = makeAuditPager(evState, rows, { onNavigate: paint, onRetry: paint });
    pager.update();
    nodes.push(pager.element);

    host.replaceChildren.apply(host, nodes);
    call("apiGet", "evidence/count", {
      group_ref: evState.group_ref, snapshot_id: evState.snapshot_id
    }).then(function (countResult) {
      if (!currentRender("evidence", generation) || seq !== evRenderSeq || countResult.cancelled) return;
      var countData = countResult.data || {};
      if (!countResult.ok || !auditCountIsReady(countData, evState.snapshot_id)) {
        pager.setStatus(countData.message || countResult.message ||
          "总量暂时无法读取，仍可使用上一页和下一页。");
        return;
      }
      pager.setCount(countData.count);
    }).catch(function () {
      if (currentRender("evidence", generation) && seq === evRenderSeq)
        pager.setStatus("总量暂时无法读取，仍可使用上一页和下一页。");
    });
    call("apiGet", "groups").then(function (groupResult) {
      if (!currentRender("evidence", generation) || seq !== evRenderSeq ||
          !groupResult.ok || groupResult.cancelled) return;
      var groupData = groupResult.data || {};
      validRows(groupData.groups).forEach(function (item) {
        if (!item.group_ref) return;
        var label = groupLabelOf(item);
        setGroupOption(groupSel, item.group_ref, label);
        if (groupBanner && String(item.group_ref) === String(evState.group_ref))
          groupBanner.textContent = "已按群筛选：" + label + "。";
      });
      groupSel.value = evState.group_ref;
    }).catch(function () { /* 群清单失败不阻塞记录和分页。 */ });
  }

  /* ── 设置页 ───────────────────────────────────────────────────
   *
   * 用户提了三次：
   *   > 「所有的设置都应该改到 Web 管理面板来，都说了原先那个 AstrBot
   *      自带的设置面板不好用。」
   *   > 「我建议跟每一项有关的管理参数，在这一项的普通设置后面加一个
   *      高级按钮，点了之后直接在旁边展开。」
   *
   * 所以这一页的组织方式是：
   *   **一个主题一块** → 块内先是普通设置 → 紧跟一个「高级（N 项）」按钮
   *   → 点开就在**紧挨着的下方**展开该主题的高级项（**不跳转、不弹窗**）。
   *
   * 字段清单、取值选项、中文标签**全部由后端给**（`settings/page`），
   * 前端不硬编码任何键名 —— 加一个配置项不需要动这个文件。
   */

  async function loadSettingsPage() {
    var res = await call("apiGet", "settings/page");
    if (!res.ok) return { ok: false, message: res.message };
    var d = res.data || {};
    return {
      ok: true,
      themes: validRows(d.themes),
      //: 「邮件通知」标签页的字段 —— 后端**单独**给一份（该主题已从 themes 移走，
      //: 以消除与「设置」页的重复）。读不到时前端要明说，不能渲染空表单。
      notifyFields: d.notify_fields && typeof d.notify_fields === "object" && !Array.isArray(d.notify_fields)
        ? d.notify_fields : null,
      //: 被搬到别的标签页的键 → 去哪儿改（人话）；设置页据此给一句指引。
      elsewhereKeys: d.elsewhere_keys || {},
      restartRequired: d.restart_required || [],
      //: 这些键**按群配置**，后端刻意不在这一页展示（展示了也改不动全局行为）
      groupScoped: Array.isArray(d.group_scoped_keys) ? d.group_scoped_keys : [],
      //: ★ v0.69.0：用户可编辑的「高级文本资产」（如繁简补充表）。后端按数组下发；
      //: 旧后端没有这个字段 ⇒ 空数组（设置页据此**整块不渲染**，不画空壳）。
      userAssets: validRows(d.user_assets),
      //: ★ v0.71.0：OCR 引擎状态（是否安装/被手动卸载）。旧后端没有 ⇒ 空数组。
      ocrStatus: validRows(d.ocr_status),
    };
  }

  /* 一个主题 → 一块卡片（普通设置 + 高级按钮 + 高级项 + 保存按钮）。
   * `options.index` 为真时带标题说明这是第几块（设置页用）。 */
  function buildThemeForm(theme, options) {
    var opts = options || {};
    var themePanel = uiPanel(String(theme.label || theme.id), theme.note
      ? helpTip(theme.note, "查看" + String(theme.label || theme.id) + "主题说明") : null);
    themePanel.panel.classList.add("theme");
    themePanel.header.classList.add("theme-heading");
    if (opts.showTitle === false) {
      themePanel.header.hidden = true;
      if (theme.note) themePanel.body.appendChild(helpTip(theme.note, "查看邮件参数说明"));
    }
    var wrap = themePanel.body;
    wrap.classList.add("ui-stack");
    var basic = uiFieldGroup("");
    wrap.appendChild(basic);

    var controls = [];
    validRows(theme.basic).forEach(function (f) {
      var ctl = renderField(f, "setting");
      controls.push(ctl);
      basic.appendChild(ctl.line);
    });

    var adv = el("div", { class: "advbox ui-stack" });
    adv.hidden = true;
    var grouped = Object.create(null);
    var groupOrder = [];
    validRows(theme.advanced).forEach(function (f) {
      var ctl = renderField(f, "setting");
      controls.push(ctl);
      var g = String(f.group || "其他");
      if (!grouped[g]) {
        var box = uiFieldGroup(g);
        grouped[g] = box;
        groupOrder.push(box);
        adv.appendChild(box);
      }
      grouped[g].appendChild(ctl.line);
    });
    var advCount = validRows(theme.advanced).length;

    var status = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    function markDirty() {
      wrap.setAttribute("data-dirty", "true");
      status.textContent = "有未保存修改。";
    }
    wrap.addEventListener("input", markDirty);
    wrap.addEventListener("change", markDirty);
    /* ★ v0.67.3：「超过建议值」的提醒**单独一块**，不塞进 status 那一行。
     * 塞一起的话，用户看到的仍是一行字，很容易读成"又没保存成功"；
     * 而这件事的性质是"已经存好了，只是提醒你一句"。 */
    var adviceBox = el("div", { class: "fwarn" });
    adviceBox.style.display = "none";
    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存设置");
    var advBtn = el("button", { class: "btn btn-sm", type: "button" }, "高级（" + advCount + " 项）");
    if (!advCount) advBtn.disabled = true;
    advBtn.addEventListener("click", function () {
      adv.hidden = !adv.hidden;
      advBtn.textContent = adv.hidden ? "高级（" + advCount + " 项）" : "收起高级项";
    });

    saveBtn.addEventListener("click", async function () {
      var values = {};
      controls.forEach(function (c) { values[c.name] = c.read(); });
      if (!Object.keys(values).length) { status.textContent = "这一组没有可保存的项。"; return; }
      saveBtn.disabled = true;
      status.textContent = "保存中…";
      var res = await call("apiPost", "settings/save", { values: values });
      saveBtn.disabled = false;
      if (!res.ok) { status.textContent = "保存失败：" + res.message; return; }
      var d = res.data || {};
      var saved = Number(d.saved || 0);
      var failed = d.failed || {};
      var bad = Object.keys(failed);
      var restart = d.needs_restart || [];
      var advised = d.advised || {};
      var advisedCount = Object.keys(advised).length;
      if (bad.length) {
        // 逐项给出原因 —— "没生效"必须说清是哪几项、为什么
        status.textContent = "已保存 " + saved + " 项；未生效 " + bad.length + " 项：" +
          failuresText(failed, d.failed_detail);
        return;
      }
      wrap.removeAttribute("data-dirty");
      status.textContent = "已保存 " + saved + " 项，立即生效。" +
        (restart.length
          ? "其中 " + restart.length + " 项要**重启 AstrBot** 才生效（已在字段上标注）。"
          : "");
      //: 超过建议值 ≠ 失败：已经存好了，这里只是把代价说清楚。
      if (advisedCount) {
        adviceBox.textContent = "已按你填的值保存；其中 " + advisedCount +
          " 项超过建议值（不影响使用）：" + advisoriesText(advised, d.advised_detail);
        adviceBox.style.display = "";
      } else {
        adviceBox.style.display = "none";
      }
    });

    var bar = el("div", { class: "ui-actions ui-panel-footer" });
    bar.appendChild(saveBtn);
    bar.appendChild(advBtn);
    wrap.appendChild(adv);
    wrap.appendChild(status);
    wrap.appendChild(adviceBox);
    if (opts.showTitle === false) {
      bar.classList.remove("ui-panel-footer");
      wrap.appendChild(bar);
      return wrap;
    }
    themePanel.panel.appendChild(bar);
    return themePanel.panel;
  }

  /* 用户可编辑的「高级文本资产」编辑器（v0.69.0）—— 当前只有「繁简补充表」。
   *
   * 契约（后端 ``settings/page`` 的 ``user_assets[]`` 一项）：
   *   ``{ key, title, hint, value, pairs, error }``
   * 保存：``POST settings/user_asset { key, value }``
   *   成功 ``data { saved:true, pairs:N, ignored:M }``
   *   校验失败 ``data.errors [{line,text,reason}]``
   *
   * 纪律：
   *   - 缺失 / 空数组 ⇒ 调用方**整块不渲染**（旧后端兼容）；
   *   - 失败**不弹窗、不清空输入**：逐行错误贴在编辑器下方，改完可直接再存；
   *   - 后端来的文本一律 textContent / esc，不拼 HTML（行内容可能含 < >）。
   */
  function buildUserAssetEditor(asset) {
    var item = (asset && typeof asset === "object") ? asset : {};
    var key = String(item.key || "").trim();
    if (!key) return null;

    //: undefined / "" / NaN 一律 null —— 界面上绝不出现 "NaN"。
    function _numOf(v) {
      if (v === null || v === undefined || v === "" || typeof v === "boolean") return null;
      var n = Number(v);
      return isFinite(n) ? n : null;
    }

    var isZhVariants = key === "zh_variants";
    var assetPanel = uiPanel(isZhVariants ? "繁简补充表"
      : (String(item.title || "").trim() || key));
    assetPanel.panel.classList.add("theme");
    var wrap = assetPanel.body;
    wrap.classList.add("ui-stack");

    // 格式与后端提示共用一个帮助入口，重复内容只保留一份。
    var guide = "这里是补充 / 覆盖表，不是全量 OpenCC：插件内置约 320 组常用繁简字，" +
      "这里只填内置表里没有、或需要覆盖的转换。每行写「繁 简」两个单字（中间用空格分隔）；" +
      "「#」开头的行是注释；保存后立即生效。";
    var hint = String(item.hint || "").trim();
    var hintCoversGuide = hint.indexOf("320") >= 0 && hint.indexOf("OpenCC") >= 0;
    var assetHelp = hintCoversGuide ? hint : guide + (hint ? "\n\n" + hint : "");
    assetPanel.header.appendChild(helpTip(assetHelp, "查看补充表格式说明"));

    var loadError = String(item.error || "").trim();
    if (loadError) {
      wrap.appendChild(el("div", { class: "callout" },
        "<div><strong>读取这张补充表时出错</strong></div>" +
        '<div class="muted" style="font-size:12px;margin-top:6px">' +
        esc(loadError) + "</div>" +
        '<div class="muted" style="font-size:12px;margin-top:6px">' +
        "可以在下面直接修正并保存；保存成功后以保存的内容为准。</div>"));
    }

    var editor = el("textarea", { rows: "8", spellcheck: "false" });
    editor.style.width = "100%";
    editor.style.boxSizing = "border-box";
    editor.style.fontFamily = "ui-monospace, SFMono-Regular, Consolas, 'Courier New', monospace";
    editor.style.fontSize = "12px";
    editor.value = String(item.value || "");
    editor.setAttribute("placeholder",
      "乾 干\n裡 里\n# 以 # 开头的行是注释\n後 后");
    wrap.appendChild(uiField("转换规则", editor));
    wrap.appendChild(el("p", { class: "hint" }, "每行两个单字，以空格分隔。"));

    var currentPairs = _numOf(item.pairs);
    var pairsLine = el("div", { class: "hint" });
    function paintPairs() {
      pairsLine.textContent = "当前：" +
        (currentPairs === null ? "—" : String(currentPairs)) + " 组";
    }
    paintPairs();

    var status = el("div", { class: "hint" });
    var errorsBox = el("div", { class: "asset-errors" });
    errorsBox.hidden = true;

    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" },
      "保存补充表");
    var bar = el("div", { class: "ui-actions ui-panel-footer" });
    bar.appendChild(saveBtn);
    bar.appendChild(pairsLine);
    wrap.appendChild(status);
    wrap.appendChild(errorsBox);
    assetPanel.panel.appendChild(bar);

    function showErrors(errors) {
      errorsBox.replaceChildren();
      errors.forEach(function (raw) {
        var line = "", text = "", reason = "";
        if (typeof raw === "string") {
          reason = raw;
        } else if (raw && typeof raw === "object") {
          line = (raw.line === null || raw.line === undefined) ? "" : String(raw.line);
          text = (raw.text === null || raw.text === undefined) ? "" : String(raw.text);
          reason = (raw.reason === null || raw.reason === undefined) ? "" : String(raw.reason);
        }
        var row = el("div");
        row.style.margin = "2px 0";
        row.style.fontSize = "12px";
        row.textContent = "第 " + (line || "?") + " 行" +
          (text ? "「" + text + "」" : "") + " —— " +
          (reason || "格式不符合「繁 简」两个单字");
        errorsBox.appendChild(row);
      });
      errorsBox.hidden = false;
    }

    saveBtn.addEventListener("click", async function () {
      if (saveBtn.disabled) return;
      saveBtn.disabled = true;
      status.textContent = "保存中…";
      errorsBox.hidden = true;
      errorsBox.replaceChildren();
      var res;
      try {
        res = await call("apiPost", "settings/user_asset", {
          key: key, value: editor.value
        });
      } catch (e) {
        res = { ok: false, message: String(e && e.message ? e.message : e) };
      }
      //: 无论成败都恢复按钮；失败时 textarea 内容**原样保留**，改完可直接重试。
      saveBtn.disabled = false;
      if (!res.ok) {
        status.textContent = "保存失败：" + (res.message || "请求失败") +
          "（输入内容未丢失，可修正后重试）";
        return;
      }
      var data = res.data || {};
      var errors = Array.isArray(data.errors) ? data.errors : [];
      if (errors.length) {
        showErrors(errors);
        //: 后端把错误列表截到前 200 行、真实总数放 error_count；
        //: 不能拿 errors.length 冒充总数（"共 200 行"是谎报）。
        var errTotal = _numOf(data.error_count);
        if (errTotal === null) errTotal = errors.length;
        status.textContent = "保存未生效：共 " + String(errTotal) +
          " 行不符合格式（输入未丢失，修正后再保存）" +
          (errTotal > errors.length ? "；下方只列出前 " + errors.length + " 行" : "");
        return;
      }
      if (data.saved !== true) {
        status.textContent = "保存未生效：后端没有确认已保存（saved≠true），请看日志。";
        return;
      }
      var pairs = _numOf(data.pairs);
      if (pairs !== null) currentPairs = pairs;
      var ignored = _numOf(data.ignored);
      if (ignored === null) ignored = 0;
      paintPairs();
      status.textContent = "已保存：" +
        (pairs === null ? (currentPairs === null ? "—" : String(currentPairs)) : String(pairs)) +
        " 组（忽略 " + String(ignored) + " 行）";
      //: "已保存但热更新失败/不支持"之类的事实必须让用户看到（后端放在 message 里）。
      if (data.message) status.textContent += "；" + String(data.message);
    });

    return assetPanel.panel;
  }

  var settingsUiState = { category: "operation" };

  async function renderSettings(host) {
    if (activeView && activeView !== "settings") return;
    host.classList.add("ui-stack");
    var generation = navigationGeneration;
    // 先拿模型清单：kind=provider 的字段要它才渲染得出下拉
    await loadProviders();
    if (!currentRender("settings", generation)) return;
    var page = await loadSettingsPage();
    if (!currentRender("settings", generation)) return;
    if (!page.ok) { host.replaceChildren(empty(page.message)); return; }
    if (!page.themes.length) {
      host.replaceChildren(empty("设置清单没有返回可用字段。请刷新页面；若问题持续，请检查插件启动日志。"));
      return;
    }
    var categories = [
      { id: "operation", label: "运行与范围", note: "插件总开关、平台实例与豁免范围", themes: ["basic", "scope"] },
      { id: "local", label: "本地规则与 OCR", note: "词表、正则、图片哈希、OCR 与去重", themes: ["keyword", "channels", "wordlist", "vision", "dedup"] },
      { id: "model", label: "模型与上下文", note: "判定模型、上下文与注入防护", themes: ["judge", "context"] },
      { id: "dispatch", label: "处置与通知", note: "普通违规动作、阈值与通知策略", themes: ["enforce", "notify"] },
      { id: "system", label: "系统与维护", note: "运行上限、存储、绑定与入群审批", themes: ["runtime", "storage", "binding", "join"] }
    ];
    var panelsByCategory = Object.create(null);
    categories.forEach(function (category) { panelsByCategory[category.id] = []; });
    function categoryOfTheme(themeId) {
      for (var i = 0; i < categories.length; i += 1) {
        if (categories[i].themes.indexOf(String(themeId)) >= 0) return categories[i].id;
      }
      return "system";
    }
    var nodes = [];
    var settingsLinks = el("div", { class: "ui-actions", style: "margin-bottom:16px" });
    if ((page.groupScoped || []).length) {
      settingsLinks.appendChild(viewButton("群策略", "groups"));
    }
    var elsewhere = page.elsewhereKeys || {};
    var movedTo = Object.keys(elsewhere);
    if (movedTo.length) {
      settingsLinks.appendChild(viewButton("邮件设置", "notify"));
    }
    page.themes.forEach(function (theme) {
      // 没有任何基础项的主题（例如「运行参数与安全上限」全是高级项）也要能打开
      panelsByCategory[categoryOfTheme(theme.id)].push(buildThemeForm(theme, {}));
    });
    //: ★ v0.72.0：OCR 引擎按需安装/卸载；不把三引擎塞进插件 zip。
    if ((page.ocrStatus || []).length) {
      var ocrPanel = uiPanel("图片文字 OCR 引擎", helpTip(
        "OCR 引擎不随插件包下载；请按需选择要安装的引擎（可装多个，也可只装一个）。" +
        "引擎下载到插件的独立数据目录，可能需要几分钟。装完点「刷新状态」。卸载后再次使用需要重新下载。",
        "查看 OCR 引擎安装说明"));
      ocrPanel.panel.classList.add("theme");
      var ocrBox = ocrPanel.body;
      ocrBox.classList.add("ui-stack");
      var ocrRows = el("div", { class: "ui-section-grid" });
      var engineStatus = el("div", { class: "hint", role: "status", "aria-live": "polite" });
      var refreshBtn = el("button", { class: "btn btn-sm", type: "button" }, "刷新状态");
      refreshBtn.addEventListener("click", function () { renderSettings(host); });
      page.ocrStatus.forEach(function (s) {
        var enginePanel = uiPanel(String(s.label || s.engine || ""), s.note
          ? helpTip(String(s.note), "查看引擎说明") : null);
        var row = enginePanel.panel;
        var left = enginePanel.body;
        left.classList.add("ui-stack");
        var statusLabels = {
          not_installed: "未安装", installing: "安装中", installed: "已安装",
          error: "安装失败", interrupted: "安装中断"
        };
        var statusCode = typeof s.status === "string" ? s.status : "";
        var statusLabel = Object.prototype.hasOwnProperty.call(statusLabels, statusCode)
          ? statusLabels[statusCode] : "状态未知";
        left.appendChild(el("div", { class: "muted", style: "font-size:12px" },
          "体积 " + esc(String(s.size_hint || "未知")) +
          "　状态 · " + esc(statusLabel)));
        if (s.error) {
          left.appendChild(el("div", { class: "muted", style: "font-size:12px;color:#b45309" },
            "上次错误：" + esc(String(s.error))));
        }
        var engineDetails = el("details");
        engineDetails.appendChild(el("summary", null, "安装诊断"));
        if (statusCode) engineDetails.appendChild(el("div", { class: "hint" },
          "状态代码 · " + esc(statusCode)));
        if (s.pip_index) {
          engineDetails.appendChild(el("div", { class: "hint" },
            "安装源 · " + esc(String(s.pip_index))));
        }
        if (s.log_path) {
          engineDetails.appendChild(el("div", { class: "muted", style: "font-size:11px;word-break:break-all" },
            "日志：" + esc(String(s.log_path))));
        }
        if (s.log_tail) {
          engineDetails.appendChild(el("pre", { class: "codeblock", style: "font-size:11px;max-height:140px;overflow:auto" },
            esc(String(s.log_tail))));
        }
        if (statusCode || s.pip_index || s.log_path || s.log_tail) left.appendChild(engineDetails);
        var actions = el("div", { class: "ui-actions" });
        if (s.installed) {
          var un = el("button", { class: "btn btn-sm btn-danger", type: "button" }, "卸载");
          un.addEventListener("click", async function () {
            if (un.disabled || !armed(un, "确认卸载？再次使用需下载", "卸载")) return;
            un.disabled = true;
            try {
              var r = await call("apiPost", "ocr/uninstall", { engine: s.engine });
              if (r.ok === true && r.data && r.data.ok === true) {
                await renderSettings(host);
              } else {
                engineStatus.textContent = "卸载失败：" + (r.message || (r.data && r.data.message) || "请查看日志后重试");
              }
            } catch (error) {
              engineStatus.textContent = "卸载失败：" + (error && error.message ? error.message : "请稍后重试");
            } finally {
              un.disabled = false;
            }
          });
          actions.appendChild(un);
        } else {
          var ins = el("button", { class: "btn btn-primary btn-sm", type: "button" },
            s.status === "installing" ? "安装中…" : "下载并安装");
          ins.disabled = s.status === "installing";
          ins.addEventListener("click", async function () {
            ins.disabled = true;
            var r = await call("apiPost", "ocr/install", { engine: s.engine });
            engineStatus.textContent = r.ok
              ? "已开始安装，完成后点「刷新状态」；安装日志见引擎行。"
              : ("安装失败：" + r.message);
          });
          actions.appendChild(ins);
        }
        left.appendChild(actions);
        ocrRows.appendChild(row);
      });
      var ocrBar = el("div", { class: "ui-actions" });
      ocrBar.appendChild(refreshBtn);
      ocrBox.appendChild(ocrRows);
      ocrBox.appendChild(ocrBar);
      ocrBox.appendChild(engineStatus);
      panelsByCategory.local.push(ocrPanel.panel);
    }
    //: ★ v0.69.0：高级文本资产（繁简补充表）—— 缺失 / 空数组时整块不渲染（旧后端兼容）。
    (page.userAssets || []).forEach(function (asset) {
      var assetEditor = buildUserAssetEditor(asset);
      if (assetEditor) panelsByCategory.system.push(assetEditor);
    });

    categories.forEach(function (category) {
      panelsByCategory[category.id] = (panelsByCategory[category.id] || []).filter(Boolean);
    });
    var visibleCategories = categories.filter(function (category) {
      return panelsByCategory[category.id].length > 0;
    });
    var wantedCategory = settingsUiState.category;
    if (!visibleCategories.some(function (category) { return category.id === wantedCategory; })) {
      wantedCategory = visibleCategories.length ? visibleCategories[0].id : "";
    }
    settingsUiState.category = wantedCategory;
    if (!visibleCategories.length) {
      host.replaceChildren(empty("没有可显示的设置分组。"));
      return;
    }
    var layout = el("div", { class: "ui-settings-layout" });
    var localNav = el("nav", { class: "ui-local-nav", "aria-label": "设置分类" });
    var content = el("div", { class: "ui-settings-content ui-stack" });
    var panes = Object.create(null);
    visibleCategories.forEach(function (category) {
      var navBtn = el("button", {
        class: "ui-local-nav-item", type: "button",
        "aria-pressed": String(category.id === wantedCategory)
      });
      navBtn.appendChild(el("strong", null, esc(category.label)));
      navBtn.appendChild(el("span", null, esc(category.note)));
      navBtn.addEventListener("click", function () { selectSettingsCategory(category.id); });
      localNav.appendChild(navBtn);
      var pane = el("section", { class: "ui-settings-pane", "aria-label": category.label });
      pane.hidden = category.id !== wantedCategory;
      (panelsByCategory[category.id] || []).forEach(function (panelNode) { pane.appendChild(panelNode); });
      panes[category.id] = pane;
      content.appendChild(pane);
    });
    function selectSettingsCategory(categoryId) {
      settingsUiState.category = categoryId;
      localNav.querySelectorAll(".ui-local-nav-item").forEach(function (btn, index) {
        btn.setAttribute("aria-pressed", String(visibleCategories[index].id === categoryId));
      });
      Object.keys(panes).forEach(function (id) { panes[id].hidden = id !== categoryId; });
    }
    layout.appendChild(localNav);
    layout.appendChild(content);
    nodes.push(settingsLinks);
    nodes.push(layout);
    host.replaceChildren.apply(host, nodes);
  }

  /* ── 邮件通知标签 ─────────────────────────────────────────
   *
   * 用户问的是"邮件通知怎么做"。这一页要一次回答四件事：
   *   ① **SMTP 参数在哪填**（就在这里填，不用去插件配置页）；
   *   ② 配好了没有（并且**缺哪一项**要说清楚）；
   *   ③ 到底通不通（有「发送测试邮件」按钮，真发一封）；
   *   ④ 每个群的收件人是谁（收件人是**按群配置**的，只看全局那一栏会误判）。
   */
  async function renderNotify(host) {
    if (activeView && activeView !== "notify") return;
    host.classList.add("ui-stack");
    var generation = navigationGeneration;
    var r = await call("apiGet", "notify/status");
    if (!currentRender("notify", generation) || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data || {};
    var smtp = d.smtp || {};

    var missing = [];
    if (!d.enabled) missing.push("开启邮件通知");
    if (!smtp.host) missing.push("填写 SMTP 服务器");
    if (!smtp.user && !smtp.sender) missing.push("填写发件邮箱");
    if (!smtp.password_set) missing.push("填写 SMTP 授权码");

    var status = el("div", { class: "ui-status-strip" },
      "<div><strong>邮件通道：" +
      (d.ready ? '<span class="tag tag-ok">已就绪</span>' : '<span class="tag tag-danger">未就绪</span>') +
      "</strong></div>" +
      (d.ready
        ? ''
        : '<div style="margin-top:6px">待完成<ul style="margin:6px 0 0 18px">' +
          missing.map(function (m) { return "<li>" + esc(m) + "</li>"; }).join("") +
          "</ul></div>"));

    /* 当前状态一览：一眼看出**配到什么程度**。
     *
     * ⚠️ 密码只回报"设过没有"，**绝不回显内容** —— 这一条有专门的测试盯着。
     */
    var infoRows = [
      ["邮件通知开关", d.enabled ? "已打开" : "未打开"],
      ["SMTP 服务器", (smtp.host || "—") + (smtp.host ? ":" + smtp.port : "")],
      ["加密方式", smtp.tls ? "SSL/TLS" : "TLS 关闭（465 端口使用 SSL）"],
      ["账号", smtp.user || "—"],
      ["密码 / 授权码", smtp.password_set ? "已设置（不回显）" : "未设置"],
      ["发件人", smtp.sender || "—"],
    ];
    var info = el("table");
    var itb = el("tbody");
    infoRows.forEach(function (pair) {
      itb.appendChild(el("tr", null,
        '<td class="muted" style="width:180px">' + esc(pair[0]) + "</td><td>" + esc(pair[1]) + "</td>"));
    });
    info.appendChild(itb);

    /* ── SMTP 设置表单 ────────────────────────────────────────
     * 字段来自后端 `settings/page` 的 `notify_fields`（含高级项），前端不硬编码键名。
     * 「邮件通知」是这些设置的**唯一入口** —— 后端已把它们从「设置」页移走，
     * 免得两处重复、用户搞不清到底哪个才生效。密码类字段后端**不回显**，只回报"设过没有"。
     */
    var formHost = el("div");
    var smtpPanel = uiPanel("SMTP 设置", helpTip(
      "服务器示例为 smtp.qq.com:465、smtp.163.com:465、smtp.gmail.com:465。使用邮箱提供的 SMTP 授权码。465 端口使用 SSL，其他端口按 TLS 选项连接。",
      "查看 SMTP 配置说明"));
    smtpPanel.panel.classList.add("ui-editor-panel");
    smtpPanel.body.classList.add("ui-stack");
    smtpPanel.body.appendChild(formHost);
    var currentDetails = el("details");
    currentDetails.appendChild(el("summary", null, "查看已保存配置"));
    currentDetails.appendChild(info);
    smtpPanel.body.appendChild(currentDetails);

    loadSettingsPage().then(function (page) {
      if (!currentRender("notify", generation)) return;
      if (!page.ok) {
        formHost.replaceChildren(empty("读设置失败：" + page.message));
        return;
      }
      // ⚠️ 用后端**单独**给的 notify_fields，不要在 themes 里找 notify 主题 ——
      // 该主题已从「设置」页移走（消除与这一页的重复）。若这里仍去 themes 里找，
      // 会渲染出一个**空表单**，看起来就像"SMTP 设置项没了"。读不到必须**明说**，
      // 不许静默留白（禁止假成功 / 禁止静默失效）。
      var theme = page.notifyFields;
      if (!theme) {
        formHost.replaceChildren(empty(
          "读不到 SMTP 设置项（后端没有返回 notify_fields）—— 请刷新页面重试；" +
          "若依旧如此，请检查插件启动日志。"));
        return;
      }
      formHost.replaceChildren(buildThemeForm(theme, { showTitle: false }));
    });

    /* 测试发信：参数错在哪一项，看配置页是看不出来的，真发一封才知道 */
    var testPanel = uiPanel("测试发信", helpTip(
      "使用已保存的 SMTP 参数发送一封测试邮件，留空时发给发件邮箱。",
      "查看测试发信说明"));
    testPanel.body.classList.add("ui-stack");
    var testRow = el("div", { class: "ui-actions" });
    var toInput = el("input", { type: "email", placeholder: "例如 admin@example.com" });
    var testBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "发送测试邮件");
    var testOut = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    testBtn.addEventListener("click", async function () {
      testBtn.disabled = true;
      testOut.textContent = "发送中…";
      var res = await call("apiPost", "notify/test", { to: toInput.value.trim() });
      testBtn.disabled = false;
      if (!res.ok) { testOut.textContent = "失败：" + res.message; return; }
      var out = res.data || {};
      testOut.textContent = out.ok
        ? "已发送至 " + out.to + "，请查收。"
        : "发送失败：" + (out.detail || out.code || "未知原因") + "（收件人 " + (out.to || "—") + "）";
    });
    testRow.appendChild(testBtn);
    testPanel.body.appendChild(uiField("收件邮箱（可选）", toInput));
    testPanel.body.appendChild(testOut);
    testRow.classList.add("ui-panel-footer");
    testPanel.panel.appendChild(testRow);

    /* ── 模型告警链路（2026-10-06）──────────────────────────────
     *
     * 背景：用户说「我也没有收到过你的邮件」。查证后发现模型健康告警的收件人
     * 只读了一个**根本没配**的插件级键 ⇒ 收件人恒为空 ⇒ 一封都没发出去，
     * 而界面上看不出任何异常。
     *
     * 所以这里做两件事：
     *   ① 把「收件人解析到哪一层」摊开（每一层标 configured / used）；
     *   ② 给一个「发送测试告警」按钮 —— 把"配了但不知道通不通"变成"看得见"。
     */
    var judgePanel = uiPanel("模型告警", helpTip(
      "模型超时和熔断告警按下方顺序选择收件人。测试会使用实际收件人解析规则发送邮件。",
      "查看模型告警收件规则"));
    judgePanel.body.classList.add("ui-stack");
    var judgeHost = el("div");
    var judgeRow = el("div", { class: "ui-actions" });
    var judgeBtn = el("button", { class: "btn btn-sm", type: "button" }, "发送测试告警");
    var judgeOut = el("div", { class: "hint", role: "status", "aria-live": "polite" });
    judgeBtn.addEventListener("click", async function () {
      judgeBtn.disabled = true;
      judgeOut.textContent = "发送中…";
      var res = await call("apiPost", "notify/judge_test", {});
      judgeBtn.disabled = false;
      if (!res.ok) { judgeOut.textContent = "失败：" + res.message; return; }
      var out = res.data || {};
      judgeOut.textContent = out.ok
        ? "已发送至 " + out.to + "（" + (out.source || "—") + "），请查收。"
        : "发送失败：" + (out.detail || out.code || "未知原因");
    });
    judgeRow.appendChild(judgeBtn);
    judgePanel.body.appendChild(judgeHost);
    judgePanel.body.appendChild(judgeOut);
    judgeRow.classList.add("ui-panel-footer");
    judgePanel.panel.appendChild(judgeRow);

    call("apiGet", "notify/judge_alert").then(function (r) {
      if (!currentRender("notify", generation) || r.cancelled) return;
      if (!r.ok) { judgeHost.textContent = "读取模型告警收件人失败：" + r.message; return; }
      judgeHost.replaceChildren(judgeAlertBlock(r.data || {}));
    });

    /* 各群收件人 */
    var groups = validRows(d.groups);
    var gtable = el("table");
    gtable.appendChild(el("thead", null, "<tr><th>群</th><th>群标识</th><th>告警收件人</th></tr>"));
    var gtb = el("tbody");
    if (!groups.length) {
      gtb.appendChild(el("tr", null,
        '<td colspan="3" class="muted">还没有已绑定的群。先绑定一个群，再去它的「配置」里填收件人。</td>'));
    }
    groups.forEach(function (g) {
      gtb.appendChild(el("tr", null,
        "<td><strong>" + esc(g.label) + "</strong></td>" +
        "<td><code class=\"copiable\" title=\"点击复制完整标识\">" +
          esc(g.group_ref) + "</code></td>" +
        "<td>" + (g.configured
          ? esc(g.to)
          : '<span class="tag tag-warn">未配置</span> <span class="muted" style="font-size:11px">' +
            "这个群不会发邮件</span>") + "</td>"));
    });
    gtable.appendChild(gtb);

    var recipientPanel = uiPanel("群告警收件人", helpTip(
      "在群与绑定中为每个群配置收件人。留空时该群告警跳过发信，并保留执行记录。",
      "查看群收件人配置说明"));
    var groupScroll = el("div", { class: "table-scroll" });
    groupScroll.appendChild(gtable);
    recipientPanel.body.appendChild(groupScroll);
    recipientPanel.header.appendChild(viewButton("配置收件人", "groups"));
    var tests = el("div", { class: "ui-section-grid" });
    tests.appendChild(testPanel.panel);
    tests.appendChild(judgePanel.panel);
    host.replaceChildren(status, smtpPanel.panel, tests, recipientPanel.panel);
  }

  /* ── 图片 / 表情包黑名单（**分表**） ─────────────────────────
   *
   * 用户要求（原话）：
   *   图片与文字黑名单均支持分表和分群配置。
   *   >  分表动作、批量导入、导出等等。反正就是照着文字黑名单的功能，
   *   >  把图片黑名单重做一遍。」
   *   > 「你要改成和文字黑名单那套一样的 UI 逻辑。」
   *
   * ⇒ 这一页与 `renderWords` **同构**（2026-10-22 重写）：
   *   说明 → 工具栏（新建表 / 导入…）→ **一张总表**（名字/条目数/生效范围/后果/
   *   开关/操作）→ 就地展开的「编辑」「条目」「导入」三块。
   *   不再是原来那种"先在下拉里选一张、再看一堆常驻卡片"的形态。
   *
   * 与词表**刻意不同的两处**（都是"图片本身决定的"，不是偷懒）：
   *   ① 导出按**表**来（`imagelists/export` 需要 list_id）：词表可以一次导全部，
   *      图片每张表是独立实体，所以导出放在**行内操作**里，点哪行导哪张；
   *   ② 导入的输入是**文件**（用户原话："图片不像文字可以手输"），
   *      所以要一个"导入到哪张表"的下拉；文字靠表名对齐。
   *
   * ⚠️ `MAX_UPLOAD_BYTES` 必须与后端 `features/webui_image_actions.MAX_UPLOAD_BYTES`
   * 一致，`IMAGE_IMPORT_BATCH` 必须与 `features/webui_imagelists_routes.MAX_IMPORT_FILES`
   * 一致。不一致就会出现"前端放过去、后端才拒"或反过来"前端白拦"。测试各有一条盯着。
   */
  var MAX_UPLOAD_BYTES = 8 * 1024 * 1024;
  var IMAGE_IMPORT_BATCH = 20;

  /*: 与 `wordsState` 同构：记住"正在编辑哪张 / 在看哪张的条目"。
   *: 不记的话每次保存都会跳回列表顶部，人正在改的那张就"消失"了。 */
  var imageListState = {
    editing: 0,        // >0 编辑该表；-1 新建；0 不展开
    entriesFor: 0,     // >0 显示该表的条目
    offset: 0,         // 条目分页偏移
    importListId: 0,   // 导入目标表
    previewRows: null, // 预演结果（保留到落库或重新预演）
    groups: []         // 已配置的群（供「选定群」多选；由后端给）
  };

  function mb(bytes) {
    return (Number(bytes) / (1024 * 1024)).toFixed(1);
  }

  function readAsDataUrl(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () { resolve(String(reader.result || "")); };
      reader.onerror = function () { reject(new Error("FileReader 读取失败")); };
      reader.readAsDataURL(file);
    });
  }

  function parseImageTargets(text) {
    return String(text || "")
      .split(/[\s,，;；]+/)
      .map(function (s) { return s.trim(); })
      .filter(function (s) { return s.length > 0; });
  }

  async function renderImages(host) {
    if (activeView && activeView !== "blacklist") return;
    host.classList.add("ui-stack");
    var r = await call("apiGet", "imagelists/list");
    if (r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data || {};
    if (!d.ready) {
      host.replaceChildren(empty(d.message || "存储未就绪，暂时读不到图片黑名单。"));
      return;
    }
    var lists = d.lists || [];
    //: 「选定群」的多选项来自后端（`configured_groups` 一处实现，与词表页同源）——
    //: 前端**不**自己算群清单，更不让用户手填群 ID（用户 2026-10-22 明确要求）。
    imageListState.groups = d.groups || [];
    var canExport = function (list) { return list && list.id; };

    var catalog = uiPanel("图片黑名单", helpTip(
      "每张表分别保存生效范围、命中动作、感知哈希选项和图片指纹。匹配使用图片内容，改文件名仍可匹配。裁剪或重新构图的图片可能需要单独添加。",
      "查看图片黑名单说明"));
    catalog.body.classList.add("ui-stack");
    var taskOpen = imageListState.editing !== 0 || imageListState.entriesFor > 0;
    var nodes = taskOpen ? [] : [catalog.panel];
    if (taskOpen) {
      var backBar = el("div", { class: "ui-actions" });
      var backBtn = el("button", { class: "btn btn-sm", type: "button" }, "返回图片表");
      backBtn.addEventListener("click", function () {
        imageListState.editing = 0; imageListState.entriesFor = 0; renderImages(host);
      });
      backBar.appendChild(backBtn);
      nodes.push(backBar);
    }

    var status = el("div", { class: "hint", role: "status" });
    var toolbar = el("div", { class: "ui-toolbar" });
    var newBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "新建表");
    var importBtn = el("button", { class: "btn btn-sm", type: "button" }, "导入…");
    var toolbarActions = el("div", { class: "ui-actions" });
    toolbarActions.appendChild(newBtn);
    toolbarActions.appendChild(importBtn);
    toolbar.appendChild(toolbarActions);
    toolbar.appendChild(status);
    catalog.body.appendChild(toolbar);

    var editorHost = el("div", { class: "ui-stack" });
    var entriesHost = el("div", { class: "ui-stack" });
    var importHost = el("div", { class: "ui-stack" });
    importHost.hidden = true;

    // ---- 总表：与词表页同构（名字/条目数/生效范围/后果/开关/操作）------
    var table = el("table");
    table.appendChild(el("thead", null,
      "<tr><th>名字</th><th>条目数</th><th>生效范围</th><th>后果</th>" +
      "<th>开关</th><th></th></tr>"));
    var tb = el("tbody");
    if (!lists.length) {
      tb.appendChild(el("tr", null,
        '<td colspan="6" class="muted">还没有图片黑名单表，请新建一张。</td>'));
    }
    lists.forEach(function (list) {
      var scope = scopeInfoOf(list);
      var targetLine = (!list.global_scope && (list.targets || []).length)
        ? '<div class="muted" style="font-size:11px">' +
          esc(list.targets.slice(0, 6).join("、")) +
          (list.targets.length > 6 ? " 等 " + list.targets.length + " 个群" : "") + "</div>"
        : "";
      //: 感知哈希这里要同时给出**两件事**：这张表开没开、阈值是多少。
      //: 早期写的是「阈值：跟随全局」—— 但那个"全局"其实藏在群策略里，
      //: 设置页根本看不到（用户 2026-10-22 当场质疑），现在已取消那种间接层。
      var phashNote = (list.phash_enable === false)
        ? '<div class="muted" style="font-size:11px">感知哈希：关（只比精确哈希）</div>'
        : '<div class="muted" style="font-size:11px">感知哈希：阈值 ' +
          esc(String(list.phash_max_distance)) + "</div>";
      var tr = el("tr", null,
        "<td><strong>" + esc(list.name) + "</strong>" + phashNote + "</td>" +
        "<td>" + esc(list.item_count || 0) + "</td>" +
        '<td><span class="tag ' + scope.cls + '">' + esc(scope.text) + "</span>" + targetLine + "</td>" +
        "<td>" + esc(effectSummaryOf(list)) + "</td>" +
        "<td>" + (list.enabled
          ? '<span class="tag tag-ok">开</span>'
          : '<span class="tag">关</span>') + "</td>" +
        "<td></td>");
      var cell = tr.children[5];
      var actions = el("div", { class: "ui-actions" });
      cell.appendChild(actions);
      var rowBtn = function (text, onClick, cls) {
        var btn = el("button",
          { class: "btn btn-sm" + (cls ? " " + cls : ""), type: "button" }, text);
        btn.addEventListener("click", onClick);
        return btn;
      };
      actions.appendChild(rowBtn("编辑", function () {
        imageListState.editing = list.id; imageListState.entriesFor = 0; renderImages(host);
      }));
      actions.appendChild(rowBtn("条目", function () {
        imageListState.entriesFor = list.id; imageListState.editing = 0;
        imageListState.offset = 0; renderImages(host);
      }));
      if (canExport(list)) {
        actions.appendChild(rowBtn("导出 JSON", function () { doImageExport(status, list, "json"); }));
        actions.appendChild(rowBtn("导出 CSV", function () { doImageExport(status, list, "csv"); }));
      }
      //: 能不能删由**后端**给（`deletable` / `delete_blocked`，判据是
      //: `infra.storage_imagelists.delete_block_reason` 一处实现）——
      //: 前端不自己看 `builtin`，两处判据迟早漂移。
      var isGroupList = String(list.name || "").indexOf("群内拉黑 · ") === 0;
      var deletable = (typeof list.deletable === "boolean")
        ? list.deletable
        : !list.builtin;   // 老后端没有该字段时回落到改造前行为（内置不可删）
      var delBtn = rowBtn(isGroupList ? "清除" : "删除", async function () {
        if (!deletable) { banner(list.delete_blocked || "这张表不能删除。", "error"); return; }
        var ok = await confirmDialog({
          title: isGroupList ? "清除这个群的图片黑名单？" : "删除这张表？",
          lines: isGroupList
            ? [
                "这张表里的 " + (list.item_count || 0) +
                  " 条黑名单会一起消失，且不可恢复。",
                "清除之后，这个群**下次再拉黑图片时会自动重新建一张空表** —— " +
                  "不会出现「以后找不到表」。",
                "如果只是想暂时停用，把「启用这张表」关掉即可 —— 条目会保留。"
              ]
            : [
                "表「" + list.name + "」里的 " + (list.item_count || 0) +
                  " 条黑名单会一起消失，且不可恢复。",
                "如果只是想暂时停用，把「启用这张表」关掉即可 —— 条目会保留。"
              ],
          confirmText: isGroupList ? "清除" : "删除",
          cancelText: "取消"
        });
        if (!ok) { return; }
        var res = await call("apiPost", "imagelists/delete", { list_id: list.id });
        if (!res.ok) { banner(res.message || "删除失败", "error"); return; }
        imageListState.editing = 0;
        if (imageListState.entriesFor === list.id) imageListState.entriesFor = 0;
        if (imageListState.importListId === list.id) imageListState.importListId = 0;
        banner(isGroupList
          ? "已清除这个群的图片黑名单（下次拉黑会自动重建表）。"
          : "已删除。");
        await renderImages(host);
      }, "btn-danger");
      if (!deletable) {
        delBtn.setAttribute("disabled", "disabled");
        delBtn.setAttribute("title", list.delete_blocked || "这张表不能删除");
      }
      actions.appendChild(delBtn);
      tb.appendChild(tr);
    });
    table.appendChild(tb);
    var tableScroll = el("div", { class: "table-scroll" });
    tableScroll.appendChild(table);
    catalog.body.appendChild(tableScroll);

    // ---- 就地展开的三块（与词表页同一个位置关系）-------------------------
    var editingList = null;
    if (imageListState.editing > 0) {
      lists.forEach(function (item) {
        if (item.id === imageListState.editing) editingList = item;
      });
    }
    if (imageListState.editing !== 0) {
      nodes.push(editorHost);
      paintImageEditor(editorHost, editingList, status, host);
    }
    if (imageListState.entriesFor > 0) {
      var entriesList = null;
      lists.forEach(function (item) {
        if (item.id === imageListState.entriesFor) entriesList = item;
      });
      nodes.push(entriesHost);
      paintImageEntries(entriesHost, entriesList, status, host);
    }
    nodes.push(importHost);

    host.replaceChildren.apply(host, nodes);

    newBtn.addEventListener("click", function () {
      imageListState.editing = -1; imageListState.entriesFor = 0; renderImages(host);
    });
    importBtn.addEventListener("click", function () {
      importHost.hidden = !importHost.hidden;
      importBtn.textContent = importHost.hidden ? "导入…" : "收起导入";
      if (!importHost.hidden && !importHost.childNodes.length) {
        paintImageImport(importHost, lists, status, host);
      }
    });
    if (!importHost.hidden && !importHost.childNodes.length) {
      paintImageImport(importHost, lists, status, host);
    }
  }

  /* 导出（按表）。导出内容由后端生成，前端只负责触发下载。 */
  async function doImageExport(status, list, fmt) {
    if (!list || !list.id) { status.textContent = "先选一张表。"; return; }
    status.textContent = "正在导出「" + list.name + "」…";
    var res = await call("apiGet", "imagelists/export",
      { list_id: list.id, format: fmt });
    if (!res.ok) { status.textContent = res.message || "导出失败"; return; }
    var payload = res.data || {};
    //: 复用**既有**的 `downloadText`（签名 (filename, mime, text)）。
    var ok = downloadText(
      String(payload.filename || ("图片黑名单." + fmt)),
      fmt === "csv" ? "text/csv" : "application/json",
      String(payload.content || ""));
    status.textContent = ok
      ? ("已导出 " + Number(payload.count || 0) + " 条（" + fmt.toUpperCase() + "）。")
      : "浏览器不允许下载 —— 导出内容已丢弃，请重试。";
  }

  // 图片表的生效范围与动作编辑方式和文字词表一致。
  function paintImageEditor(host, list, status, rootHost) {
    var isNew = !list;
    var groups = imageListState.groups || [];
    var editor = uiPanel(isNew ? "新建图片黑名单表" : ("编辑图片表 · " + list.name));
    var wrap = editor.panel;
    editor.body.classList.add("ui-form-stack", "ui-form-stack-wide");
    var basic = uiFieldGroup("基本信息与范围");
    var matching = uiFieldGroup("图片匹配");
    var actions = uiFieldGroup("命中处理");
    editor.body.appendChild(basic);
    editor.body.appendChild(matching);
    editor.body.appendChild(actions);

    // ---- 名字 ----------------------------------------------------------
    var nameInput = el("input", { type: "text", placeholder: "例如，广告表情包" });
    nameInput.value = isNew ? "" : String(list.name || "");
    if (!isNew && list.builtin) {
      nameInput.setAttribute("disabled", "disabled");
      nameInput.setAttribute("title", "内置表的名字是「群内命令」的落点，不能改");
    }
    basic.appendChild(uiField("图片表名称", nameInput));

    // ---- 启用（独占一行）-----------------------------------------------
    var enabledCb = el("input", { type: "checkbox" });
    enabledCb.checked = isNew ? true : !!list.enabled;
    basic.appendChild(uiField("启用图片表", enabledCb));

    // ---- 生效范围：三选一 + 勾选群聊（不再手填群 ID）-------------------
    var scopeSel = el("select");
    scopeSel.appendChild(el("option", { value: "global" }, "全局（含以后新增的群）"));
    scopeSel.appendChild(el("option", { value: "targets" }, "选定群（从已配置的群中多选）"));
    scopeSel.appendChild(el("option", { value: "off" }, "不生效"));
    var initialScope = "off";
    if (isNew) {
      initialScope = "off";
    } else if (list.global_scope) {
      initialScope = "global";
    } else if ((list.targets || []).length) {
      initialScope = "targets";
    }
    scopeSel.value = initialScope;
    basic.appendChild(uiField("生效范围", scopeSel, "新表默认不生效。请选择全局或指定群后保存。"));

    var targetBox = el("div", { class: "checks targetBox ui-choice-list" });
    var targetCbs = {};
    var picked = {};
    ((isNew ? [] : (list.targets || []))).forEach(function (t) { picked[t] = true; });
    groups.forEach(function (g) {
      var ref = String(g.group_ref || "");
      if (!ref) return;
      var cb = el("input", { type: "checkbox" });
      cb.setAttribute("data-group-ref", ref);
      cb.checked = !!picked[ref];
      targetCbs[ref] = cb;
      var lab = el("label");
      lab.appendChild(cb);
      //: 群名优先（备注 > 平台群名 > 裸标识）—— 与其它群下拉同一口径。
      lab.appendChild(el("span", null, esc(groupLabelOf(g))));
      targetBox.appendChild(lab);
    });
    if (!groups.length) {
      targetBox.appendChild(el("span", { class: "muted" },
        "（没有已配置的群可选 —— 先去「群与绑定」给群做一次配置）"));
    }
    var targetLine = el("div", { class: "ui-field" });
    targetLine.appendChild(el("div", { class: "ui-field-label" }, "选定群"));
    targetLine.appendChild(targetBox);
    targetLine.hidden = initialScope !== "targets";
    basic.appendChild(targetLine);
    scopeSel.addEventListener("change", function () {
      targetLine.hidden = scopeSel.value !== "targets";
    });


    // ---- 命中后的动作（缩进成小点）-------------------------------------
    var effectBox = el("div", { class: "checks ui-choice-list" });
    var effectCbs = {};
    [
      ["recall", "撤回消息"],
      ["warn", "群内警告"],
      ["notify", "邮件通知管理员"],
      ["mute", "禁言"]
    ].forEach(function (pair) {
      var cb = el("input", { type: "checkbox" });
      cb.checked = isNew ? (pair[0] === "recall") : !!list[pair[0]];
      effectCbs[pair[0]] = cb;
      var lab = el("label");
      lab.appendChild(cb);
      lab.appendChild(el("span", null, " " + pair[1]));
      effectBox.appendChild(lab);
    });
    var effectLine = el("div", { class: "ui-field" });
    var effectHeading = el("div", { class: "ui-field-label" }, "命中动作");
    effectHeading.appendChild(helpTip("命中后跳过模型并按本表动作执行，不受普通违规的阈值和动作限制。仍遵循审核开关、时段、豁免和演练设置。", "查看命中动作说明"));
    effectLine.appendChild(effectHeading);
    effectLine.appendChild(effectBox);
    effectLine.appendChild(el("div", { class: "hint" }, "命中后直接执行勾选的动作，全部留空时只记录。"));
    actions.appendChild(effectLine);

    // ---- 禁言时长 / 严重度 / 感知阈值 ----------------------------------
    var muteSecs = el("input", { type: "number", min: "0", step: "1" });
    muteSecs.value = String(isNew ? 600 : Number(list.mute_seconds || 0));
    actions.appendChild(uiField("禁言时长（秒）", muteSecs, "勾选禁言后使用本表的固定时长，填 0 秒跳过禁言。"));

    var severity = el("input", { type: "number", min: "0", max: "10", step: "1" });
    severity.value = String(isNew ? 10 : Number(list.severity || 0));
    actions.appendChild(uiField("严重度（0–10）", severity));

    //: ★ 「这张表比不比感知哈希」独占一行（用户 2026-10-22：没有这个开关，
    //: 而阈值那个「-1 = 跟随全局」又跟不到任何东西）。阈值在下面单独一行，
    //: 关掉时置灰 —— 置灰比隐藏好：能看见"它还在、只是不生效"。
    var phashCb = el("input", { type: "checkbox" });
    phashCb.checked = isNew ? true : (list.phash_enable !== false);
    matching.appendChild(uiField("感知哈希匹配", phashCb,
      "用于匹配平台重新编码后内容相同的图片。此项同时受设置页的全局图片感知哈希开关约束。"));

    var phash = el("input", { type: "number", min: "0", max: "128", step: "1" });
    //: 新表默认 16（实测值），**不再有 -1**：老库里的 -1 已由迁移落成 16。
    phash.value = String(isNew ? 16 : Number(list.phash_max_distance));
    matching.appendChild(uiField("相似阈值（0–128）", phash,
      "两张图片的 256 位指纹允许的差异位数。默认 16，数值越小匹配越严格。"));
    phash.disabled = !phashCb.checked;
    phashCb.addEventListener("change", function () {
      phash.disabled = !phashCb.checked;
    });

    // ---- 保存 / 取消 ---------------------------------------------------
    var btnRow = el("div", { class: "ui-panel-footer ui-actions" });
    var saveBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" },
      isNew ? "建表" : "保存");
    var cancelBtn = el("button", { class: "btn btn-sm", type: "button" }, "取消");
    btnRow.appendChild(saveBtn);
    btnRow.appendChild(cancelBtn);
    wrap.appendChild(btnRow);

    saveBtn.addEventListener("click", async function () {
      var scopeMode = scopeSel.value;
      var chosen = [];
      Object.keys(targetCbs).forEach(function (ref) {
        if (targetCbs[ref].checked) chosen.push(ref);
      });
      //: 阈值必须是**具体数字**（0-128）。空/非法值一律按默认 16 ——
      //: 早期这里是 `"" → -1`，而 -1 在存储层表示"跟随全局"，跟的却是
      //: 一个面板上不存在的值。这个间接层已经取消。
      var phashRaw = (phash.value === "") ? 16 : Number(phash.value);
      if (!isFinite(phashRaw)) phashRaw = 16;
      var payload = {
        global_scope: scopeMode === "global",
        targets: scopeMode === "targets" ? chosen : [],
        mute_seconds: Number(muteSecs.value || 0),
        severity: Number(severity.value || 0),
        phash_enable: !!phashCb.checked,
        phash_max_distance: Math.max(0, Math.min(128, Math.round(phashRaw))),
        enabled: !!enabledCb.checked
      };
      Object.keys(effectCbs).forEach(function (key) {
        payload[key] = !!effectCbs[key].checked;
      });
      if (!isNew) payload.list_id = list.id;
      if (isNew) {
        payload.name = nameInput.value.trim();
        if (!payload.name) { status.textContent = "先给新表起个名字。"; return; }
      }
      if (scopeMode === "targets" && !chosen.length) {
        status.textContent = "「选定群」至少要勾一个群，否则这张表不会生效。";
        return;
      }
      var res = await call("apiPost", "imagelists/save", payload);
      if (!res.ok) { status.textContent = res.message || "保存失败"; return; }
      imageListState.editing = 0;
      status.textContent = isNew ? "已建表。" : "已保存。";
      await renderImages(rootHost);
    });
    cancelBtn.addEventListener("click", function () {
      imageListState.editing = 0;
      renderImages(rootHost);
    });

    host.replaceChildren(wrap);
  }

  /* ── 条目区（分页 + 添加一张图 + 移除）────────────────────────────── */
  function paintImageEntries(host, list, status, rootHost) {
    if (!list) { host.replaceChildren(); return; }
    var entriesPanel = uiPanel("图片条目 · " + list.name);
    entriesPanel.body.classList.add("ui-stack");
    var box = entriesPanel.panel;

    // 添加：选图 + 备注（走后端的两步：预演拿哈希 → 落库）
    var addRow = el("div", { class: "ui-form-row" });
    var fileInput = el("input", { type: "file", accept: "image/*" });
    var noteInput = el("input", { placeholder: "例如，刷屏表情包" });
    var addBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "添加图片");
    var addOut = el("div", { class: "hint", role: "status" });
    addRow.appendChild(uiField("图片文件", fileInput));
    addRow.appendChild(uiField("备注（必填）", noteInput));
    var addActions = el("div", { class: "ui-toolbar" });
    addActions.appendChild(addBtn);
    addActions.appendChild(addOut);
    entriesPanel.body.appendChild(addRow);
    entriesPanel.body.appendChild(addActions);

    addBtn.addEventListener("click", async function () {
      var file = fileInput.files && fileInput.files[0];
      if (!file) { addOut.textContent = "先选一张图片。"; return; }
      if (!noteInput.value.trim()) {
        addOut.textContent = "请先填备注（用来认出这条是谁加的）。";
        return;
      }
      if (Number(file.size) > MAX_UPLOAD_BYTES) {
        addOut.textContent = "这张图 " + mb(file.size) + " MB，超过上限 " +
          mb(MAX_UPLOAD_BYTES) + " MB —— 请先压缩再上传。";
        return;
      }
      addBtn.disabled = true;
      addOut.textContent = "读取中…";
      var dataUrl;
      try {
        dataUrl = await readAsDataUrl(file);
      } catch (e) {
        addBtn.disabled = false;
        addOut.textContent = "读取文件失败：" + (e && e.message ? e.message : e);
        return;
      }
      addOut.textContent = "计算哈希中…";
      var prev = await call("apiPost", "imagelists/import_preview",
        { list_id: list.id, images: [{ name: file.name, image: dataUrl }] });
      if (!prev.ok) {
        addBtn.disabled = false;
        addOut.textContent = prev.message || "预演失败";
        return;
      }
      var row = (((prev.data || {}).items) || [])[0] || {};
      if (row.status === "duplicate") {
        addBtn.disabled = false;
        addOut.textContent = "这张图已经在这张表里了（没有重复写入）。";
        return;
      }
      if (row.status !== "new") {
        addBtn.disabled = false;
        addOut.textContent = "没能加入：" + (row.message || row.status || "未知原因");
        return;
      }
      var res = await call("apiPost", "imagelists/import_apply", {
        list_id: list.id,
        items: [{ hash: row.hash, phash: row.phash || "" }],
        note: noteInput.value.trim()
      });
      addBtn.disabled = false;
      if (!res.ok) { addOut.textContent = res.message || "写入失败"; return; }
      var applied = res.data || {};
      addOut.textContent = Number(applied.added || 0) > 0
        ? ("已加入（" + String(row.hash || "").slice(0, 12) + "…）。")
        : "没有写入成功，请检查插件日志。";
      await renderImages(rootHost);
    });

    // 移除单个：递 `hash_prefix`（纯十六进制），**不是**带 `…` 的 `hash_short`
    var cell = function (text) { return el("td", null, text); };
    var table = el("table");
    table.appendChild(el("thead", null,
      "<tr><th>哈希</th><th>感知指纹</th><th>备注</th><th>来源群</th>" +
      "<th>加入时间</th><th></th></tr>"));
    var tb = el("tbody");
    var loadingRow = el("tr");
    var loadingCell = cell("读取中…");
    loadingCell.setAttribute("colspan", "6");
    loadingRow.appendChild(loadingCell);
    tb.appendChild(loadingRow);
    table.appendChild(tb);
    var tableScroll = el("div", { class: "table-scroll" });
    tableScroll.appendChild(table);
    entriesPanel.body.appendChild(tableScroll);
    var pager = el("div", { class: "ui-panel-footer ui-actions" });
    box.appendChild(pager);

    host.replaceChildren(box);

    call("apiGet", "imagelists/items", {
      list_id: list.id, offset: imageListState.offset, limit: 100
    }).then(function (res) {
      tb.replaceChildren();
      if (!res.ok) {
        var tr = el("tr");
        var td = cell(esc(res.message || "读取条目失败"));
        td.setAttribute("colspan", "6");
        tr.appendChild(td);
        tb.appendChild(tr);
        return;
      }
      var page = res.data || {};
      var entries = page.entries || [];
      if (!entries.length) {
        var tr0 = el("tr");
        var td0 = cell("这张表还没有条目。");
        td0.setAttribute("colspan", "6");
        tr0.appendChild(td0);
        tb.appendChild(tr0);
      }
      entries.forEach(function (entry) {
        var tr = el("tr");
        tr.appendChild(cell("<code>" + esc(entry.hash_short) + "</code>"));
        tr.appendChild(cell(entry.phash_len ? "有" : "无（仅精确匹配）"));
        tr.appendChild(cell(esc(entry.note || "—")));
        //: 来源群显示**可读名**（后端已把标识翻成备注/平台群名）；
        //: 翻不出来才退回落标识 —— 绝不显示 "undefined"。
        //: 单独一行算出来：既好读，也给反向证伪一个**稳定的注入锚点**
        //: （跨行的表达式会让锚点失配 ⇒ 那组证伪静默变成"未执行"）。
        var srcLabel = entry.source_label || entry.source_ref || "来源群未记录（旧数据）";
        tr.appendChild(cell(esc(srcLabel)));
        tr.appendChild(cell(esc(fmtTime(entry.created_at))));
        var opCell = el("td");
        var del = el("button", { class: "btn btn-sm", type: "button" }, "移除");
        del.addEventListener("click", async function () {
          var out = await call("apiPost", "imagelists/item_remove",
            { list_id: list.id, hash_prefix: entry.hash_prefix });
          if (!out.ok) { banner(out.message || "移除失败", "error"); return; }
          banner(Number((out.data || {}).removed || 0) ? "已移除。" : "没有可移除的条目。");
          await renderImages(rootHost);
        });
        opCell.appendChild(del);
        tr.appendChild(opCell);
        tb.appendChild(tr);
      });
      pager.replaceChildren();
      if (imageListState.offset > 0) {
        var prevBtn = el("button", { class: "btn btn-sm", type: "button" }, "上一页");
        prevBtn.addEventListener("click", function () {
          imageListState.offset = Math.max(0, imageListState.offset - 100);
          renderImages(rootHost);
        });
        pager.appendChild(prevBtn);
      }
      if (page.has_more) {
        var nextBtn = el("button", { class: "btn btn-sm", type: "button" }, "下一页");
        nextBtn.addEventListener("click", function () {
          imageListState.offset += 100;
          renderImages(rootHost);
        });
        pager.appendChild(nextBtn);
      }
      pager.appendChild(el("span", { class: "hint" },
        "共 " + Number(page.total || 0) + " 条"));
    });
  }

  /* ── 导入区（与词表一样两步：预演 → 确认落库；差别只在"喂文件"）────── */
  function paintImageImport(host, lists, status, rootHost) {
    var importer = uiPanel("批量导入图片", helpTip(
      "选择目标表和图片后预演，检查结果后确认导入。每批最多 " + IMAGE_IMPORT_BATCH + " 张，更多文件会自动分批处理。",
      "查看图片导入说明"));
    var box = importer.panel;

    var row = el("div", { class: "ui-form-stack" });
    var select = el("select", { title: "导入到哪张表" });
    //: ⚠️ 默认落到第一张（= 「全局拉黑」）是危险的：一次回车就把图拉进**所有群**。
    //: 破坏面大的选择必须有明确的一次点击 —— 不替用户猜。
    //: 从「刚才正在看条目 / 编辑的那张表」起手；都没有就插一个「请选择」占位。
    if (!imageListState.importListId) {
      imageListState.importListId =
        Number(imageListState.entriesFor || imageListState.editing || 0) || 0;
    }
    var needPlaceholder = !Number(imageListState.importListId);
    if (needPlaceholder) {
      select.appendChild(el("option", { value: "0" }, "请选择要导入的表…"));
    }
    lists.forEach(function (item) {
      select.appendChild(el("option", { value: String(item.id) },
        esc(item.name) + " · " + (item.item_count || 0) + " 条"));
    });
    select.value = String(imageListState.importListId);
    select.addEventListener("change", function () {
      imageListState.importListId = Number(select.value) || 0;
      imageListState.previewRows = null;
      previewRevision += 1;
      pending = [];
      pendingListId = 0;
      resultHost.replaceChildren();
      out.textContent = "";
      previewBtn.removeAttribute("disabled");
      applyBtn.setAttribute("disabled", "disabled");
    });
    var multi = el("input", { type: "file", accept: "image/*" });
    multi.setAttribute("multiple", "multiple");
    var noteInput = el("input", { placeholder: "批量导入" });
    var previewBtn = el("button", { class: "btn btn-sm", type: "button" }, "预演导入");
    var applyBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" },
      "确认导入");
    applyBtn.setAttribute("disabled", "disabled");
    row.appendChild(uiField("目标图片表", select));
    row.appendChild(uiField("图片文件", multi));
    row.appendChild(uiField("本批备注", noteInput));
    importer.body.appendChild(row);
    var actions = el("div", { class: "ui-panel-footer ui-actions" });
    actions.appendChild(previewBtn);
    actions.appendChild(applyBtn);
    box.appendChild(actions);

    var out = el("div", { class: "hint", role: "status" });
    actions.appendChild(out);
    var resultHost = el("div");
    importer.body.appendChild(resultHost);
    host.replaceChildren(box);

    var pending = [];
    var pendingListId = 0;
    var previewRevision = 0;

    function paintPreview(rows, listId) {
      resultHost.replaceChildren();
      if (!rows || !rows.length) { return; }
      pendingListId = listId;
      pending = rows.filter(function (it) { return it.status === "new"; })
        .map(function (it) { return { hash: it.hash, phash: it.phash || "" }; });
      var counts = { "new": 0, duplicate: 0, invalid: 0, full: 0 };
      var t = el("table");
      t.appendChild(el("thead", null,
        "<tr><th>文件</th><th>结果</th><th>短哈希</th><th>感知指纹</th></tr>"));
      var body = el("tbody");
      rows.forEach(function (item) {
        counts[item.status] = (counts[item.status] || 0) + 1;
        var tr = el("tr");
        tr.appendChild(el("td", null, esc(item.name || "（无名）")));
        tr.appendChild(el("td", null,
          item.status === "new" ? "会新增"
            : item.status === "duplicate" ? "已在表里"
              : item.status === "full" ? "表已满（单表上限见「设置 → 运行参数与安全上限」）"
                : ("无效：" + esc(item.message || ""))));
        tr.appendChild(el("td", null, esc(item.hash_short || "—")));
        tr.appendChild(el("td", null,
          item.phash ? "有" : ("无（" + esc(item.phash_note || "不可用") + "）")));
        body.appendChild(tr);
      });
      t.appendChild(body);
      var tableScroll = el("div", { class: "table-scroll" });
      tableScroll.appendChild(t);
      resultHost.appendChild(tableScroll);
      out.textContent =
        "共 " + rows.length + " 张：会新增 " + (counts["new"] || 0) +
        " / 已在表里 " + (counts.duplicate || 0) +
        " / 无效 " + (counts.invalid || 0) + " / 表已满 " + (counts.full || 0);
      if (pending.length) applyBtn.removeAttribute("disabled");
      else applyBtn.setAttribute("disabled", "disabled");
    }

    //: 预演结果存在 state 里 ⇒ 页面重渲染后仍能看见（否则点一下别处就白预演了）
    if (imageListState.previewRows && imageListState.previewRows.length) {
      paintPreview(imageListState.previewRows, imageListState.importListId);
    }

    previewBtn.addEventListener("click", async function () {
      if (!Number(imageListState.importListId)) {
        out.textContent = "先选「导入到哪张表」—— 批量导入不会替你猜。";
        return;
      }
      var files = Array.prototype.slice.call((multi.files || []));
      if (!files.length) { out.textContent = "先选图片（可以多选）。"; return; }
      var targetListId = Number(imageListState.importListId);
      var revision = ++previewRevision;
      previewBtn.setAttribute("disabled", "disabled");
      out.textContent = "读取 " + files.length + " 个文件…";
      var images = [];
      for (var i = 0; i < files.length; i++) {
        var f = files[i];
        if (Number(f.size) > MAX_UPLOAD_BYTES) {
          images.push({ name: f.name, image: "" });   // 让后端如实判 invalid
          continue;
        }
        try {
          images.push({ name: f.name, image: await readAsDataUrl(f) });
        } catch (e) {
          images.push({ name: f.name, image: "" });
        }
      }
      //: **自动分批**，不静默丢：每批单独预演，结果累加。
      var all = [];
      for (var start = 0; start < images.length; start += IMAGE_IMPORT_BATCH) {
        if (revision !== previewRevision) return;
        var chunk = images.slice(start, start + IMAGE_IMPORT_BATCH);
        var res = await call("apiPost", "imagelists/import_preview",
          { list_id: targetListId, images: chunk });
        if (revision !== previewRevision) return;
        if (!res.ok) {
          previewBtn.removeAttribute("disabled");
          out.textContent = res.message || "预演失败";
          return;
        }
        all = all.concat((res.data || {}).items || []);
      }
      previewBtn.removeAttribute("disabled");
      imageListState.previewRows = all;
      paintPreview(all, targetListId);
    });

    applyBtn.addEventListener("click", async function () {
      if (!pending.length || pendingListId !== Number(imageListState.importListId)) { return; }
      var targetListId = pendingListId;
      var itemsToApply = pending.slice();
      var importNote = noteInput.value.trim() || "批量导入";
      applyBtn.setAttribute("disabled", "disabled");
      var total = { added: 0, duplicate: 0, invalid: 0, failed: 0 };
      for (var start = 0; start < itemsToApply.length; start += IMAGE_IMPORT_BATCH) {
        var chunk = itemsToApply.slice(start, start + IMAGE_IMPORT_BATCH);
        var res = await call("apiPost", "imagelists/import_apply", {
          list_id: targetListId, items: chunk,
          note: importNote
        });
        if (!res.ok) {
          applyBtn.removeAttribute("disabled");
          out.textContent = res.message || "落库失败";
          return;
        }
        var got = res.data || {};
        total.added += Number(got.added || 0);
        total.duplicate += Number(got.duplicate || 0);
        total.invalid += Number(got.invalid || 0);
        total.failed += Number(got.failed || 0);
      }
      imageListState.previewRows = null;
      banner("已写入 " + total.added + " 条（重复 " + total.duplicate +
        " / 无效 " + total.invalid + " / 失败 " + total.failed + "）。");
      await renderImages(rootHost);
    });
  }

  /* ── 「群内命令」标签 ───────────────────────────────────────
   *
   * 用户问的：「插件也没有页面介绍群内应用怎么用？群内应用对哪些人生效？」
   * 这一页回答三件事：
   *   ① 怎么触发（不必 @机器人，也不必加 /）；
   *   ② 有哪些命令、谁能用、说明是什么 —— 三项**全部来自后端**
   *      （`commands/list` 由命令注册表产出），前端不硬编码命令名、更不判断权限；
   *   ③ 怎么把表情包 / 图片拉进黑名单，以及两种姿势各自的限制。
   *
   * 管理员输入「群守卫帮助」时会收到短提示。完整用法、权限和示例
   * 都在这里从同一份后端目录读取。
   */
  async function renderCommands(host) {
    if (activeView && activeView !== "commands") return;
    var r = await call("apiGet", "commands/list");
    if (r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data && typeof r.data === "object" && !Array.isArray(r.data) ? r.data : {};
    var rows = Array.isArray(d.commands) ? d.commands.slice(0, 200).filter(function (row) {
      return row && typeof row === "object" && typeof row.name === "string" && row.name.length > 0;
    }) : [];
    var triggerLines = Array.isArray(d.how_to_trigger) ? d.how_to_trigger.slice(0, 20).filter(function (line) {
      return typeof line === "string";
    }).map(function (line) { return line.slice(0, 2000); }) : [];
    if (typeof d.permission_rule === "string") triggerLines.push(d.permission_rule.slice(0, 4000));
    var catalog = uiPanel("命令目录", helpTip(triggerLines.join("\n"), "查看命令触发方式与权限"));
    var filters = el("div", { class: "ui-filter-grid command-filters" });
    var search = el("input", { type: "search", placeholder: "搜索命令、用途或别名", maxlength: "256" });
    var permission = el("select");
    [["all", "全部"], ["public", "所有成员"], ["admin", "管理员"]].forEach(function (pair) {
      permission.appendChild(el("option", { value: pair[0] }, pair[1]));
    });
    permission.value = "all";
    filters.appendChild(uiField("查找命令", search));
    filters.appendChild(uiField("使用权限", permission));
    catalog.body.appendChild(filters);
    var count = el("p", { class: "ui-muted", role: "status", "aria-live": "polite" });
    catalog.body.appendChild(count);
    var list = el("div", { class: "command-groups" });
    var groupMap = Object.create(null);
    var groups = [];
    function commandGroup(name) {
      var label = typeof name === "string" && name.trim() ? name.trim().slice(0, 80) : "其他";
      if (groupMap[label]) return groupMap[label];
      var section = el("section", { class: "command-group" });
      section.appendChild(el("h3", { class: "command-group-title" }, esc(label)));
      var cards = el("div", { class: "command-list" });
      section.appendChild(cards);
      list.appendChild(section);
      var result = { node: section, cards: cards, index: groups.length };
      groupMap[label] = result;
      groups.push(result);
      return result;
    }
    var items = rows.map(function (row) {
      var name = row.name.slice(0, 256);
      var help = typeof row.help === "string" ? row.help.slice(0, 4000) : "";
      var summary = typeof row.summary === "string" ? row.summary.slice(0, 1000) : help;
      var permissionLabel = typeof row.permission_label === "string" ? row.permission_label.slice(0, 80) :
        (row.super_admin_only === true ? "超级管理员" : (row.admin_only === true ? "管理员" : "所有成员"));
      var detail = typeof row.detail === "string" ? row.detail.slice(0, 16000) : "";
      var lookupUnstable = row.lookup_may_be_unstable === true;
      var lookupWarning = typeof row.lookup_warning === "string" ? row.lookup_warning.trim().slice(0, 4000) : "";
      if (lookupUnstable && !lookupWarning) {
        lookupWarning = "该命令依赖平台引用信息与本地记录反查，无法保证每次都能定位到目标消息。";
      }
      var aliases = Array.isArray(row.aliases) ? row.aliases.slice(0, 20).filter(function (a) {
        return typeof a === "string";
      }).map(function (a) { return a.slice(0, 256); }) : [];
      var examples = Array.isArray(row.examples) ? row.examples.slice(0, 20).filter(function (ex) {
        return typeof ex === "string";
      }).map(function (ex) { return ex.slice(0, 4000); }) : [];
      var card = el("article", { class: "command-item" });
      var group = commandGroup(row.group);
      var heading = el("div", { class: "ui-toolbar command-heading" });
      heading.appendChild(el("h4", null, "<code>" + esc(name) + "</code>"));
      heading.appendChild(el("span", { class: row.admin_only === true ? "tag tag-warn" : "tag" },
        esc(permissionLabel)));
      if (lookupUnstable) {
        heading.appendChild(el("span", {
          class: "tag tag-warn",
          title: "引用反查可能不稳定，原因见本命令说明"
        }, "可能不稳定"));
      }
      card.appendChild(heading);
      if (lookupUnstable) {
        var lookupNotice = el("aside", {
          class: "command-lookup-warning",
          role: "note",
          "aria-label": "引用反查稳定性说明"
        });
        lookupNotice.appendChild(el("strong", null, "引用反查可能不稳定"));
        lookupNotice.appendChild(el("p", null, esc(lookupWarning)));
        card.appendChild(lookupNotice);
      }
      card.appendChild(el("p", { class: "command-description" }, esc(summary)));
      if (help || detail || examples.length || aliases.length) {
        var usage = el("details", { class: "ui-disclosure command-usage" });
        usage.appendChild(el("summary", null, "用法与示例"));
        var content = el("div", { class: "ui-disclosure-body" });
        if (help && help !== summary) content.appendChild(el("p", { class: "command-detail" }, esc(help)));
        if (typeof row.who === "string") content.appendChild(el("p", { class: "ui-muted" }, esc(row.who.slice(0, 1000))));
        if (aliases.length) content.appendChild(el("p", { class: "ui-muted" }, "别名 " + esc(aliases.join("、"))));
        if (detail) content.appendChild(el("p", { class: "command-detail" }, esc(detail)));
        examples.forEach(function (example) {
          var exampleLine = el("div", { class: "command-example" });
          exampleLine.appendChild(el("code", null, esc(example)));
          var copy = el("button", { class: "btn btn-sm", type: "button", "aria-label": "复制示例 " + example }, "复制");
          copy.addEventListener("click", function () { copyText(example, copy); });
          exampleLine.appendChild(copy);
          content.appendChild(exampleLine);
        });
        usage.appendChild(content);
        card.appendChild(usage);
      }
      group.cards.appendChild(card);
      return { node: card, admin: row.admin_only === true,
        group: group,
        terms: [name, summary, detail, lookupWarning].concat(aliases).join(" ").toLocaleLowerCase() };
    });
    catalog.body.appendChild(list);
    var noResults = empty(rows.length ? "没有匹配的命令。" : "命令清单暂不可用，请检查命令注册表。");
    catalog.body.appendChild(noResults);
    function filterCommands() {
      var query = search.value.trim().toLocaleLowerCase().slice(0, 256);
      var visible = 0;
      var groupCounts = groups.map(function () { return 0; });
      items.forEach(function (item) {
        var matches = item.terms.indexOf(query) !== -1 &&
          (permission.value === "all" || (permission.value === "admin" ? item.admin : !item.admin));
        item.node.hidden = !matches;
        if (matches) {
          visible += 1;
          groupCounts[item.group.index] += 1;
        }
      });
      groups.forEach(function (group, index) { group.node.hidden = groupCounts[index] === 0; });
      count.textContent = "共 " + rows.length + " 条命令 · 显示 " + visible + " 条";
      noResults.hidden = visible > 0;
    }
    search.addEventListener("input", filterCommands);
    permission.addEventListener("change", filterCommands);
    var imageGuide = el("details", { class: "ui-disclosure" });
    imageGuide.appendChild(el("summary", null, "图片拉黑用法"));
    var imageHelp = el("div", { class: "ui-disclosure-body" });
    imageHelp.appendChild(el("p", null, "管理员将图片与“群守卫拉黑图片”放在同一条群消息中发送，加入本群图片黑名单。"));
    imageHelp.appendChild(el("p", { class: "ui-muted" }, "引用图片时会尝试从最近带图消息缓存查找。无法取图时，按提示直接发送图片与命令。全局范围可在图片黑名单中管理。"));
    imageHelp.appendChild(viewButton("管理图片黑名单", "blacklist"));
    imageGuide.appendChild(imageHelp);
    host.replaceChildren(catalog.panel, imageGuide);
    filterCommands();
  }

  /* ── 测试面板：拿一条消息跑完整判定 ────────────────────────────
   *
   * 用户要求：「再加一个测试面板，方便我测试某条消息会不会被审核。
   *   测试面板要完整显示传给大模型的所有字段和收到的回复。」
   *
   * 模式语义统一定义在 SELFTEST_MODES，在上下文帮助与本次结果中可查。
   * judge 聚焦内容判定，policy 按指定群演算完整策略。
   * 结果显示本次实际模式、模拟状态与被跳过的环节。
   */
  /* ── 测试页：模式语义与 policy 结果的**纯显示函数** ─────────────
   *
   * 全部是纯函数（输入对象、输出字符串/数组），两个理由：
   *   1. 枚举/口径只解释一次，页面各处复用；
   *   2. 可以在 node 里**直接调用**做运行时验证（像 groupLabelOf 那样），
   *      不必为了一句文案去造整套假 DOM。
   */
  //: 分发计划 → 中文含义。值域来自 ``core.dispatch_types.DispatchPlan``。
  //: ⚠️ 只做**显示**：未知值**原样回显**，不猜 —— 猜错比不显示更糟。
  var DISPATCH_PLAN_LABELS = {
    ignore: "与本插件无关（计数后结束，不进审核）",
    command: "群内命令（走命令通道）",
    review: "内容审核（进阶段流水线）",
    observe: "只记录、不处置（保留值，当前没有分发器会产出）",
    disabled: "插件总开关关闭",
    unauthorized_command: "普通成员发了无权限命令（不响应）"
  };

  function dispatchPlanLabel(plan) {
    var key = String(plan || "");
    return DISPATCH_PLAN_LABELS[key] || (key || "（未给出）");
  }

  /* 「判定出的动作集」——**刻意不叫"会执行的动作"**。
   * 实测：真实执行时动作还会因阈值 / 生效范围 / 冷却防抖被跳过
   * （例如 mute 未达禁言阈值），说成"会执行"是夸大；后端另给
   * `planned_actions_note` 说明这个口径。 */
  //: 动作值 → 中文含义。值域来自 ``core.models.ActionKind``（**全 4 个值都列**，
  //: 与 ``DISPATCH_PLAN_LABELS`` 同一口径）。中文名**逐个对过动作自己的 docstring**
  //: （``core/actions/warn.py``「在群内发送警告提醒」、``recall``「撤回」、
  //: ``mute``「禁言」、``notify.py``「向管理员发送邮件通知」）—— **不靠名字猜**。
  //: ⚠️ 未知值**原样回显**，不猜（猜错比显示英文更糟）。
  var ACTION_LABELS = {
    warn: "群内警告",
    recall: "撤回消息",
    mute: "禁言",
    notify: "邮件通知管理员"
  };

  function actionLabel(value) {
    var key = String(value || "");
    return ACTION_LABELS[key] || key;
  }

  function plannedActionsText(actions) {
    var list = (actions || []).map(function (a) { return String(a || ""); })
      .filter(function (a) { return !!a; });
    return list.length ? list.map(actionLabel).join(" · ")
      : "（这条内容不会触发任何处置动作）";
  }

  /* ``skipped`` 诊断的前缀 → 人话。
   *
   * 形状**只有一种**：``<kind>[:<sub>]:skipped:<原因>`` —— ``sub`` 可有可无，
   * 实测**只有 ``gate`` 带**（``gate:event_dedup:skipped:simulate``）。
   *
   * ``kind`` 清单来自**全仓实测**的产出点（不是猜的）：
   *   core/dispatch.py（gate）、core/pipeline.py（command / unauthorized_recall）、
   *   core/preempt.py（preempt）、core/stages_builtin.py（act / record）、
   *   features/image_feature.py（image）、features/raw_feature.py（raw_archive）。
   * ⚠️ 新增产出点时要回来补一行 —— 否则界面会回显英文标识（**不静默**，但不好读）。 */
  var SKIP_KIND_LABELS = {
    act: "处置动作",
    record: "违规记录落库",
    raw_archive: "原始消息留痕",
    command: "命令通道",
    gate: "分发门",
    image: "图片处理",
    preempt: "抢先处置",
    unauthorized_recall: "无权限命令的撤回"
  };

  /* 一条 ``skipped`` 诊断 → 人话 + **原因**。
   * 为什么必须带原因：用户看到"某个门没参与判定"时第一个问题就是"为什么"，
   * 只甩一个标识码等于没说。
   *
   * ★ 原因值也中文化，但**原始 token 留在括号里**。两个理由都不可省：
   *   ① 用户把界面文字贴回来排查时，原始 token 能被搜到、能对上诊断串；
   *   ② 既有断言（``tests/test_panel_readable.py``）是 `"simulate" in label`，
   *      保留 token 让它继续成立 —— 中文化**不靠放宽断言**来通过。
   * 值域来自**实测**（2026-10-16：本页只由 ``run_selftest`` 产出，policy 模式下
   * 实测恒为 ``simulate``；``selftest`` 是本轮同类产出点，一并列出）。
   * 未收录的值**原样回显**，不猜。 */
  var SKIP_REASON_LABELS = {
    group_review_schedule_inactive: "当前不在本群审核时段内",
    group_review_disabled: "本群审核已关闭",
    group_not_configured: "本群尚未配置审核",
    simulate: "模拟",
    selftest: "自检"
  };

  function skippedReasonText(why) {
    var key = String(why || "");
    var cn = SKIP_REASON_LABELS[key];
    //: 认得 ⇒ 「中文（原文）」；不认得 ⇒ 原样回显（绝不编一个中文名给它）
    return cn ? cn + "（" + key + "）" : key;
  }

  function skippedLabelOf(entry) {
    var raw = String(entry || "");
    var parts = raw.split(":");
    var at = parts.indexOf("skipped");
    if (at <= 0) return raw || "（空）";
    var kind = String(parts[0] || "");
    var what = parts.slice(1, at).join(":");
    var why = parts.slice(at + 1).join(":") || "（未给原因）";
    return (SKIP_KIND_LABELS[kind] || kind) + (what ? "（" + what + "）" : "") +
      " —— 原因：" + skippedReasonText(why);
  }

  /* 两种测试模式 —— **单一来源**：单选按钮、说明列表、模式提示全部由它生成，
   * 免得出现"按钮换了、说明没换"（那正是让人读错结论的根源）。
   * ``need_group``：该模式**必须选群**，否则结论没有归属。 */
  var SELFTEST_MODES = [
    {
      value: "judge",
      label: "只测判定",
      // ⚠️ `note` / `hint` 渲染时**走 `esc()`**（见下面 "…" + esc(mode.note) 与
      //    `groupHint.innerHTML = esc(...)`）⇒ **这里不能写 HTML 标签**
      //    （会被转义成字面量 `<strong>`）**也不能写 markdown 的 `**`**
      //    （本仓没有 markdown 渲染器，`**` 会原样显示成星号）。
      //    所以这两项一律**纯文本**，需要强调就靠措辞与顺序。
      note: "绕过范围门 / 豁免门 / 未配置门 —— 它只回答" +
        "「这条内容会不会被判违规」。",
      need_group: false,
      hint: "「只测判定」不必选群：它绕过范围 / 豁免 / 未配置门，只按内容判定。"
    },
    {
      value: "policy",
      label: "完整策略模拟",
      note: "照跑这些门 —— 它回答「这条消息从这个群进来会被怎么处理」。" +
        "必须选一个群。",
      need_group: true,
      hint: "「完整策略模拟」必须选一个群 —— 范围门 / 豁免门 / 命令门都按这个群的" +
        "配置跑。不选群时后端只能用占位群标识，那个结论不代表任何真实群。"
    }
  ];

  /* 取值 → 模式定义。未知值回落到**缺省模式**（与后端的 ``MODE_JUDGE`` 一致），
   * 不抛错、不猜第三个模式。 */
  function selftestModeOf(value) {
    var key = String(value || "");
    for (var i = 0; i < SELFTEST_MODES.length; i += 1) {
      if (SELFTEST_MODES[i].value === key) return SELFTEST_MODES[i];
    }
    return SELFTEST_MODES[0];
  }

  /* 把用户选的模式**记进状态**（重渲染后据此恢复）。
   * 单独成函数是为了能被**直接调用**做运行时验证 —— 模式记忆是"用户看不见、
   * 但结论会相反"的地方，必须钉住（见 selftestState 的说明）。
   * 取值先过 selftestModeOf：未知值**不会**落进状态（回落缺省 judge）。 */
  function selftestRememberMode(mode) {
    selftestState.mode = selftestModeOf(mode).value;
    return selftestState.mode;
  }

  /* 结果区顶部的「本次模式」—— **始终显示**。
   * ⚠️ 传的是**响应里的** ``mode``（判定的响应没有这个字段 ⇒ 就是 judge，与后端一致），
   *    而不是界面当前的选择：要回答的是"**刚才那一次**实际按哪种模式跑的"。
   *    它是防"静默语义漂移"的第二道保险 —— 见 ``selftestState`` 的说明。 */
  function selftestModeBannerOf(mode) {
    return "本次模式：" + selftestModeOf(mode).label;
  }

  async function renderSelftest(host) {
    if (activeView && activeView !== "selftest") return;
    var nodes = [];
    var context = uiPanel("测试上下文", helpTip(
      "判定模型沿用所选群的配置，未指定群时使用全局默认。测试结果包含完整提示词、待审内容、模型回复与诊断。",
      "查看测试范围与模型来源"));
    context.body.classList.add("ui-stack");
    var contextGrid = el("div", { class: "ui-form-stack" });

    // ★ 模式选择。**模式说明是本页最容易让人读错结论的地方** ——
    //   两种模式给出的结论含义不同，先把差别写清，后面的数字才有意义。
    var modeRow = el("div", { class: "ui-actions", role: "radiogroup", "aria-label": "测试模式" });
    var radios = {};
    //: ★ 恢复**上次选的模式**（`selftestState`）—— 见那里的说明：这不是体验优化，
    //: 不记住会让人拿"绕过三道门"的结论去理解"进群会怎样"（结论相反）。
    var initialMode = selftestModeOf(selftestState.mode).value;
    SELFTEST_MODES.forEach(function (mode) {
      var radio = el("input", { type: "radio" });
      radio.setAttribute("name", "selftestMode");
      radio.classList.add("stMode");
      radio.value = mode.value;
      radio.checked = mode.value === initialMode;
      var wrap = el("label", { class: "ui-check" });
      wrap.appendChild(radio);
      wrap.appendChild(el("span", null, " " + mode.label));
      modeRow.appendChild(wrap);
      radios[mode.value] = radio;
    });
    contextGrid.appendChild(uiField("测试模式", modeRow,
      SELFTEST_MODES.map(function (mode) { return mode.label + "\n" + mode.note; }).join("\n\n")));
    var judgeRadio = radios[SELFTEST_MODES[0].value];
    var policyRadio = radios[SELFTEST_MODES[1].value];

    var inputPanel = uiPanel("消息内容", helpTip(
      "支持文字、上传图片和图片地址。最多 12 张图片，单张不超过 10MB，总量不超过 20MB。纯图测试可留空正文。",
      "查看图片与输入限制"));
    var box = el("div", { class: "ui-form-stack" });
    var textArea = el("textarea", { rows: "6" });
    textArea.setAttribute("placeholder", "粘贴一条群消息内容…");
    var textField = uiField("待测内容", textArea);
    textField.classList.add("ui-field-wide");
    box.appendChild(textField);

    //: 「重新送审」卡下线后并入本页 —— 它的 `sender_name` 入参**不能丢**。
    var senderInput = el("input", { type: "text" });
    senderInput.setAttribute("placeholder", "例如 小明");
    box.appendChild(uiField("发送者昵称", senderInput, "可留空。昵称会进入提示词并参与 @ 判定。"));

    //: ★ 图片（2026-10-18）：**上传 + 粘贴地址**两条路都给。
    //: 上传走 base64（沿用 apiPost 的 JSON 通道），后端落 `data/temp` 后走**生产的真实链路**
    //: （取字节 → 哈希 → 归一化 → 视觉模型），不是绕过链路直接喂模型。
    var IMG_MAX = 12;
    var fileInput = el("input", { type: "file" });
    fileInput.setAttribute("accept", "image/png,image/jpeg,image/webp,image/gif");
    fileInput.setAttribute("multiple", "multiple");
    var fileField = uiField("上传图片", fileInput,
      "最多 " + IMG_MAX + " 张，单张 ≤ 10MB、总量 ≤ 20MB。纯图测试可以不填正文。");
    var fileHint = el("div", { class: "hint fdesc" }, "未选择文件");
    fileField.appendChild(fileHint);
    box.appendChild(fileField);
    var urlArea = el("textarea", { rows: "2" });
    urlArea.setAttribute("placeholder", "https://example.com/image.png");
    var urlField = uiField("图片地址", urlArea, "每行一个 http(s) 图片链接，可留空。上传文件和图片地址共同计入图片数量限制。");
    urlField.classList.add("ui-field-wide");
    box.appendChild(urlField);

    fileInput.addEventListener("change", function () {
      var fs = Array.prototype.slice.call(fileInput.files || []);
      if (!fs.length) { fileHint.textContent = "未选择文件"; return; }
      var total = fs.reduce(function (n, f) { return n + (f.size || 0); }, 0);
      fileHint.textContent = "已选 " + fs.length + " 张，共 " +
        (total / 1048576).toFixed(1) + " MB" +
        (fs.length > IMG_MAX ? "（超过 " + IMG_MAX + " 张，提交时会被拒绝）" : "");
    });

    var groupSel = el("select");
    groupSel.appendChild(el("option", { value: "" }, "全局默认"));
    contextGrid.appendChild(uiField("群配置", groupSel, "判定模式可使用全局默认。完整策略模拟需要指定群，范围、豁免和命令配置均按该群生效。"));
    var groupHint = el("div", { class: "ui-status-strip" });
    context.body.appendChild(contextGrid);
    context.body.appendChild(groupHint);
    nodes.push(context.panel);

    function currentMode() {
      return selftestModeOf(policyRadio.checked ? "policy" : "judge");
    }
    function syncModeHint() {
      //: 记住选择（重渲染后由 selftestState 恢复）。**这一行是这次的修复点** ——
      //: 少了它，用户"选模拟 → 看结果 → 再点一次"时模式会悄悄变回"只测判定"。
      selftestRememberMode(currentMode().value);
      groupHint.textContent = currentMode().need_group
        ? "完整策略模拟需要选择群，处置与记录均以模拟方式运行。"
        : "只测内容判定，可使用全局默认配置。";
    }
    judgeRadio.addEventListener("change", syncModeHint);
    policyRadio.addEventListener("change", syncModeHint);
    syncModeHint();

    var runBtn = el("button", { class: "btn btn-primary", type: "button" }, "运行测试");
    var status = el("span", { class: "hint", role: "status", "aria-live": "polite" });
    var bar = el("div", { class: "ui-panel-footer ui-actions" });
    bar.appendChild(runBtn);
    bar.appendChild(status);
    inputPanel.body.appendChild(box);
    inputPanel.panel.appendChild(bar);
    nodes.push(inputPanel.panel);

    var out = el("div", { class: "ui-stack selftest-results", "aria-live": "polite" });
    out.appendChild(el("div", { class: "ui-empty" }, "运行后将在这里显示判定与诊断。"));
    nodes.push(out);
    host.replaceChildren.apply(host, nodes);

    // 群列表复用**已有的** groups 接口（不新造读接口）
    call("apiGet", "groups", {}).then(function (r) {
      var rows = r && r.ok && r.data && Array.isArray(r.data.groups)
        ? r.data.groups.slice(0, 2000) : [];
      rows.forEach(function (g) {
        if (!g || typeof g !== "object" || Array.isArray(g) ||
            typeof g.group_ref !== "string" || !g.group_ref || g.group_ref.length > 256) return;
        //: 群名优先备注、其次平台群名（groupLabelOf），末位才是裸标识。
        var label = groupLabelOf(g) + (g.group_ref ? " · " + String(g.group_ref) : "");
        groupSel.appendChild(el("option", { value: String(g.group_ref || "") }, esc(label)));
      });
    }).catch(function () { /* 拿不到就手填 —— 不阻断 */ });

    function readFileB64(file) {
      return new Promise(function (resolve, reject) {
        var fr = new FileReader();
        fr.onload = function () { resolve(String(fr.result || "")); };
        fr.onerror = function () { reject(new Error("读取失败")); };
        fr.readAsDataURL(file);
      });
    }

    runBtn.addEventListener("click", async function () {
      if (runBtn.disabled) return;
      var text = String(textArea.value || "").trim();
      var files = Array.prototype.slice.call(fileInput.files || []);
      var urls = String(urlArea.value || "").split("\n")
        .map(function (s) { return s.trim(); })
        .filter(function (s) { return !!s; });
      if (!text && !files.length && !urls.length) {
        status.textContent = "先输入点内容，或选一张图 / 粘贴图片地址";
        return;
      }
      if (files.length > IMG_MAX) {
        status.textContent = "最多 " + IMG_MAX + " 张图（已选 " + files.length + " 张）";
        return;
      }
      var totalBytes = 0;
      for (var fileIndex = 0; fileIndex < files.length; fileIndex++) {
        var file = files[fileIndex];
        if (!file || typeof file !== "object" || Array.isArray(file) ||
            typeof file.size !== "number" || !isFinite(file.size) || file.size < 0) {
          status.textContent = "第 " + (fileIndex + 1) + " 张图片的文件大小无效，请重新选择。";
          return;
        }
        if (file.size > 10 * 1048576) {
          status.textContent = "第 " + (fileIndex + 1) + " 张图片超过单张 10MB 上限。";
          return;
        }
        totalBytes += file.size;
      }
      if (totalBytes > 20 * 1048576) {
        status.textContent = "图片总量超过 20MB 上限。";
        return;
      }
      var modeDef = currentMode();
      var group = String(groupSel.value || "");
      if (modeDef.need_group && !group) {
        //: ⚠️ 拦住它：不让用户把"未指定群"的结论当成某个真实群的结论。
        status.textContent = "「" + modeDef.label + "」需要先选择群配置。";
        return;
      }
      var senderName = String(senderInput.value || "").trim();
      var contextControls = [groupSel, judgeRadio, policyRadio];
      var previousDisabled = contextControls.map(function (control) { return control.disabled; });
      runBtn.disabled = true;
      contextControls.forEach(function (control) { control.disabled = true; });
      status.textContent = modeDef.need_group
        ? "模拟中…（门照跑，但不会下发任何操作）"
        : "判定中…（要等模型回复，可能需要几秒）";
      out.replaceChildren();
      try {
        var images = [];
        try {
          for (var i = 0; i < files.length; i++) {
            images.push({
              filename: files[i].name,
              content_type: files[i].type || "",
              data_base64: await readFileB64(files[i])
            });
          }
        } catch (e) {
          status.textContent = "";
          out.replaceChildren(el("div", { class: "empty" }, esc("读图片失败：" + (e && e.message))));
          return;
        }
        var res = await call("apiPost", "selftest", {
          text: text, group_ref: group,
          sender_name: senderName,
          mode: modeDef.value,
          images: images,
          image_urls: urls
        });
        if (!res.ok) {
          status.textContent = "";
          out.replaceChildren(el("div", { class: "empty" }, esc("失败：" + res.message)));
          return;
        }
        status.textContent = "";
        paintSelftestResult(out, res.data || {});
        var imgs = (res.data && res.data.images) || null;
        if (imgs && typeof imgs === "object" && !Array.isArray(imgs)) {
          var box2 = el("div", { class: "hint" });
          box2.innerHTML = "图片：随附 <b>" + esc(String(imgs.attached || 0)) +
            "</b> 张，实际送进模型 <b>" + esc(String(imgs.sent || 0)) + "</b> 张";
          out.appendChild(box2);
          (Array.isArray(imgs.errors) ? imgs.errors.slice(0, 50) : []).forEach(function (e2) {
            out.appendChild(el("div", { class: "empty" }, "图片未采用：" + esc(String(e2))));
          });
          (Array.isArray(imgs.notes) ? imgs.notes.slice(0, 50) : []).forEach(function (n2) {
            out.appendChild(el("div", { class: "hint fdesc" }, esc(String(n2))));
          });
          if (Number(imgs.attached || 0) && !Number(imgs.sent || 0)) {
            out.appendChild(el("div", { class: "empty" },
              "图片一张都没送到模型 —— 看上面的原因（超限 / 下载失败 / 解码失败）。"));
          }
        }
      } finally {
        runBtn.disabled = false;
        contextControls.forEach(function (control, index) { control.disabled = previousDisabled[index]; });
      }
    });
  }

  function mountSelftestResults(host, nodes) {
    var sections = [];
    var status = el("div", { class: "ui-stack" });
    var body = status;
    sections.push(status);
    nodes.forEach(function (node) {
      if (node.tagName === "H3") {
        var section = uiPanel(node.textContent);
        section.body.classList.add("ui-stack");
        sections.push(section.panel);
        body = section.body;
      } else {
        body.appendChild(node);
      }
    });
    host.replaceChildren.apply(host, sections);
  }

  function paintSelftestResult(host, data) {
    data = data && typeof data === "object" && !Array.isArray(data) ? data : {};
    var nodes = [];
    var v = data.verdict;
    // ⚠️ judged=false 表示**没有真的判过**（没配模型 / 调用失败）。
    // 这时绝不能显示"判为合规"—— 那会让人得出完全相反的结论（本项目最忌的假成功）。
    var judged = data.judged !== false;
    var isPolicy = String(data.mode || "") === "policy";

    // 后端"跑都没跑成"（HTTP 200 + ok:false：文本超长 / 群标识非法 / 流水线未装配…）
    // **必须单独说**。否则会落进下面"没有产生判定（可能被短路）"那一支 ——
    // 把"压根没跑"说成"判过了但没结论"，是本项目最忌的假成功。
    // 这一支用**界面当前选的模式**（响应里没有 mode），因为要回答"你刚点的是哪一种"。
    if (data.ok === false) {
      nodes.push(el("div", { class: "callout stmodebanner" },
        esc(selftestModeBannerOf(selftestState.mode))));
      nodes.push(el("p", { class: "hint fdesc", style: "color:var(--danger)" },
        "本次<strong>没有跑成</strong>：" + esc(String(data.error || "原因未给出"))));
      mountSelftestResults(host, nodes);
      return;
    }

    // ② 「本次模式」横幅 —— **永远显示**。用响应里的 mode（权威），不是界面选择：
    //    它要回答的是"刚才那一次实际按哪种模式跑的"。这是防"静默语义漂移"的第二道保险。
    nodes.push(el("div", { class: "callout stmodebanner" },
      esc(selftestModeBannerOf(data.mode))));

    if (isPolicy) {
      //: ★ 最醒目的一行，必须**先于**任何结论出现 —— 否则用户会把下面
      //: 「判定出的动作集」读成"已经执行的动作"。
      nodes.push(el("div", { class: "callout stsimulate" },
        "🧪 <strong>本次是模拟：一个操作都不会真的下发</strong> —— " +
        "不撤回、不禁言、不发通知、不落记录，只把「会怎么处理」演算出来。"));
    }

    // ① 结论 —— 最先给的就是它
    if (v && !judged) {
      nodes.push(el("h3", null, "判定结论"));
      nodes.push(el("p", { class: "hint fdesc", style: "color:var(--danger)" },
        "⚠️ 这**不是**判定结论：本次没有真的调用大模型，" +
        "所以不能据此认为这条内容合规。"));
      if (data.llm_note) {
        nodes.push(el("p", { class: "hint" }, esc(String(data.llm_note))));
      }
    } else if (v) {
      var tone = v.violation ? "color:var(--danger)" : "";
      nodes.push(el("h3", null, "判定结论"));
      nodes.push(el("p", { class: "hint fdesc", style: tone },
        v.violation
          ? ("⚠️ 判为违规 · 严重度 " + esc(v.severity) + " · 类别「" + esc(v.category || "—") + "」")
          : "✅ 判为合规（不会处置）"));
      if (v.reason) {
        nodes.push(el("p", { class: "hint" }, "理由：" + esc(v.reason)));
      }
    } else {
      nodes.push(el("h3", null, "判定结论"));
      nodes.push(el("p", { class: "hint fdesc" },
        "没有产生判定（可能被关键词/正则/黑名单先行短路，或判定开关关闭）。" +
        "下面「诊断」一节会说明每一步。"));
    }

    // ①b 「完整策略模拟」专有的三块 —— 只在 mode=policy 时出现
    if (isPolicy) {
      var dp = data.dispatch || {};
      nodes.push(el("h3", null, "分发结论（这条消息会走哪条路）"));
      var dispatchLabel = SKIP_REASON_LABELS[dp.reason] || dispatchPlanLabel(dp.plan);
      nodes.push(el("p", { class: "hint" }, "去向：" + esc(dispatchLabel)));
      if (dp.reason) {
        nodes.push(el("p", { class: "hint" }, "依据：" + esc(String(dp.reason))));
      }
      if (dp.handler) {
        nodes.push(el("p", { class: "hint" }, "处理器：" + esc(String(dp.handler))));
      }

      //: ★ 措辞是「**判定出的动作集**」，不是"会执行的动作" —— 真实执行时
      //:   动作还会因阈值 / 生效范围 / 冷却被跳过（后端另给口径说明）。
      nodes.push(el("h3", null, "判定出的动作集"));
      nodes.push(el("p", { class: "hint" }, esc(plannedActionsText(Array.isArray(data.planned_actions) ? data.planned_actions : []))));
      if (String(data.planned_actions_note || "")) {
        nodes.push(el("p", { class: "hint fdesc" }, esc(String(data.planned_actions_note))));
      }

      var skipped = Array.isArray(data.skipped) ? data.skipped : [];
      //: ★ 标题**不许写"门"**：这个列表里既有**门**（`gate:` 前缀：实例范围门、
      //:   事件去重门），也有**阶段**（`act` / `record` / `raw_archive`）。
      //:   2026-10-16 独立验证者实测指出"标题说门、列表混进阶段" —— 会让人以为
      //:   漏了什么门没显示。改成中性的"环节"，两种都能装。
      nodes.push(el("h3", null, "本次被跳过的环节"));
      if (skipped.length) {
        var sul = el("ul");
        skipped.forEach(function (s) {
          sul.appendChild(el("li", null, esc(skippedLabelOf(s))));
        });
        nodes.push(sul);
        //: ★ 归因**必须分两类说**。原来只写了一类（"模拟探针没有真实的平台消息 /
        //:   实例标识"），把两种**不同**的原因说成一种 —— 而真实情况是：
        //:     ① 与**探针身份**有关：实例标识是我们自己编的占位、消息标识固定不变
        //:        ⇒ 两道 **gate** 不参与（拿占位身份判"这个实例启用了没有"必然误导）；
        //:     ② 与**模拟的定义**有关：模拟刻意不产生任何副作用（不处置 / 不落记录 /
        //:        不留痕）⇒ 相关**阶段**不参与。
        //:   这里**刻意不逐行指名**哪条属于哪类：逐行指名需要按 `kind` 反推
        //:   "这算门还是阶段"，那是本项目明令禁止的**形状推断**（新加一项就静默错）。
        //:   两类并列列出，读者自己对照 —— 对每一行都成立，不产生新的过度声称。
        nodes.push(helpTip(
          "模拟使用占位实例标识和消息标识，涉及实例范围与事件去重的门会跳过。模拟也会跳过处置、写库与留痕阶段。真实群消息继续按实际配置执行这些环节。",
          "查看模拟中跳过环节的原因"));
      } else {
        nodes.push(el("p", { class: "hint" }, "没有环节被跳过（或后端未给出该字段）。"));
      }
    }

    // ② 送给大模型的一切（用户明确要求"完整显示"）
    nodes.push(el("h3", null, "送给大模型的内容"));
    var calls = Array.isArray(data.llm_calls) ? data.llm_calls : [];
    if (data.llm_note) {
      // 有 calls 也要显示 —— "送了什么"与"有没有真的送到"是两件事
      nodes.push(el("p", { class: "hint" }, esc(String(data.llm_note))));
    }
    calls.forEach(function (c, i) {
      if (!c || typeof c !== "object" || Array.isArray(c)) return;
      // ⚠️ `provider_id` 是**配置里的首选**，`used_provider_id` 才是**实际调通的** ——
      // 降级生效时两者不同。只显示首选会把"降级模型判的"记成"首选判的"
      // （2026-10-15 真机：Deepseek 挂了、实际用降级 GLM，测试台却显示 Deepseek）。
      var chosen = String(c.provider_id || "（默认）");
      var used = String(c.used_provider_id || "");
      var modelText = "模型 " + esc(chosen);
      if (used && used !== chosen) {
        modelText += " → <strong>实际由 " + esc(used) + " 判定（降级）</strong>";
      }
      var call = el("details", { class: "selftest-call" });
      call.appendChild(el("summary", null,
        "第 " + (i + 1) + " 次调用 · " + modelText +
        " · 附带图片 " + esc(String(c.image_count || 0)) + " 张"));
      var callBody = el("div", { class: "ui-stack" });
      callBody.appendChild(el("div", { class: "hint" }, "system 提示词（完整）"));
      callBody.appendChild(el("pre", { class: "codeblock" }, esc(String(c.system_prompt || ""))));
      callBody.appendChild(el("div", { class: "hint" }, "待审内容（user 消息，完整）"));
      callBody.appendChild(el("pre", { class: "codeblock" }, esc(String(c.prompt || ""))));
      callBody.appendChild(el("div", { class: "hint" }, "模型原始回复（未经解析）"));
      callBody.appendChild(el("pre", { class: "codeblock" },
        c.reply === null || c.reply === undefined ? "（没有收到回复）" : esc(String(c.reply))));
      call.appendChild(callBody);
      nodes.push(call);
    });

    // ③ 规则命中
    var rules = Array.isArray(data.rules) ? data.rules : [];
    if (rules.length) {
      nodes.push(el("h3", null, "规则逐条结果"));
      var table = el("table");
      table.appendChild(el("thead", null,
        "<tr><th>规则</th><th>结论</th><th>严重度</th><th>类别</th><th>耗时</th></tr>"));
      var tb = el("tbody");
      rules.forEach(function (r) {
        if (!r || typeof r !== "object" || Array.isArray(r)) return;
        tb.appendChild(el("tr", null,
          "<td>" + esc(String(r.rule || "")) + "</td>" +
          "<td>" + esc(String(r.verdict || "")) + "</td>" +
          "<td>" + esc(String(r.severity == null ? "" : r.severity)) + "</td>" +
          "<td>" + esc(String(r.category || "")) + "</td>" +
          "<td>" + esc(String(r.elapsed_ms == null ? "" : r.elapsed_ms)) + " ms</td>"));
      });
      table.appendChild(tb);
      var ruleTable = el("div", { class: "table-scroll" });
      ruleTable.appendChild(table);
      nodes.push(ruleTable);
    }

    // ④ 诊断 —— "为什么被这样处理"的唯一答案来源
    var diag = Array.isArray(data.diagnostics) ? data.diagnostics : [];
    nodes.push(el("h3", null, "诊断（每一步做了什么）"));
    if (diag.length) {
      nodes.push(el("pre", { class: "codeblock" }, esc(diag.join("\n"))));
    } else {
      nodes.push(el("p", { class: "hint" }, "没有留下诊断。"));
    }

    nodes.push(helpTip(
      isPolicy
        ? "本次完整策略模拟会显示被跳过的处置与记录阶段，诊断中的原因标记为 simulate。"
        : "本次试算会跳过处置与记录阶段，诊断中的原因标记为 selftest。",
      "查看测试诊断标记"));

    mountSelftestResults(host, nodes);
  }


  /* ── 原始记录：按群 / 时间翻看与导出 ─────────────────────────
   *
   * 用户 2026-10-05 要求：「加一个面板入口，能直接按群/时间翻看和导出这些原始记录」。
   *
   * 三条设计约束（都不是随手写的）：
   *   1. **列表不拉正文**：一拍几十行、每行几万字会把响应撑到几十兆。
   *      正文只在点「查看」时按 id 单独取（后端 `raw/detail` 也是分开的接口）。
   *   2. **时间筛选用 `datetime-local`**：手输时间戳没人记得住，
   *      而它给出的正好是 `YYYY-MM-DDTHH:MM` —— 这里转成秒级时间戳再传。
   *   3. **导出必须说清口径**：后端返回体带 `truncated` 与 `filters`，
   *      被截断时必须**显式提示**（否则用户会以为导全了 —— 那是禁止的静默失效）。
   *
   * ⚠️ 下载用 Blob + `<a download>`：AstrBot 的沙箱 iframe 已允许
   * `allow-downloads`，这条路可用；但**不能用 `confirm()`**（沙箱缺 `allow-modals`，
   * 它会恒返回 false）—— 所以本页不做弹窗确认。
   */

  var rawState = {
    group_ref: "", since: "", until: "", q: "", offset: 0, limit: 50,
    snapshot_id: null, known_count: null, before_id: null, after_id: null,
    has_older: false, has_newer: false, busy: false
  };

  function rawFilterRow(onQuery) {
    var filterPanel = uiPanel("筛选记录");
    var row = el("div", { class: "ui-filter-grid" });

    var groupSel = el("select");
    groupSel.appendChild(el("option", { value: "" }, "全部群"));
    setGroupOption(groupSel, rawState.group_ref, rawState.group_ref);
    row.appendChild(uiField("群", groupSel));

    var sinceInput = el("input", { type: "datetime-local", title: "起始时间（含）" });
    var untilInput = el("input", { type: "datetime-local", title: "结束时间（含）" });

    var qInput = el("input", { placeholder: "搜索内容（正文或原始结构）" });
    row.appendChild(uiField("关键词", qInput));
    row.appendChild(uiField("起始时间（含）", sinceInput));
    row.appendChild(uiField("结束时间（含）", untilInput));
    filterPanel.body.appendChild(row);

    var goBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "查询");
    var resetBtn = el("button", { class: "btn btn-sm", type: "button" }, "重置");
    var actions = el("div", { class: "ui-actions ui-panel-footer" });
    actions.appendChild(goBtn);
    actions.appendChild(resetBtn);
    filterPanel.panel.appendChild(actions);

    function localToTs(v) {
      // datetime-local 给的是**本地时间**且没有时区；`new Date(...)` 按本地解析，
      // 正是我们想要的（用户看到的是本地时间，筛的也该是本地时间）。
      if (!v) return "";
      var d = new Date(v);
      return isNaN(d.getTime()) ? "" : String(Math.floor(d.getTime() / 1000));
    }

    goBtn.addEventListener("click", function () {
      rawState.group_ref = groupSel.value || "";
      rawState.since = localToTs(sinceInput.value);
      rawState.until = localToTs(untilInput.value);
      rawState.q = qInput.value.trim();
      rawState.offset = 0;
      rawState.snapshot_id = null; rawState.known_count = null;
      rawState.before_id = null; rawState.after_id = null;
      rawState.has_older = false; rawState.has_newer = false;
      onQuery();
    });
    resetBtn.addEventListener("click", function () {
      groupSel.value = "";
      sinceInput.value = "";
      untilInput.value = "";
      qInput.value = "";
      rawState = {
        group_ref: "", since: "", until: "", q: "", offset: 0, limit: 50,
        snapshot_id: null, known_count: null, before_id: null, after_id: null,
        has_older: false, has_newer: false, busy: false
      };
      onQuery();
    });

    return { row: filterPanel.panel, groupSel: groupSel, sinceInput: sinceInput,
             untilInput: untilInput, qInput: qInput };
  }

  function rawQuery(extra) {
    var q = {
      group_ref: rawState.group_ref, since: rawState.since, until: rawState.until,
      q: rawState.q, offset: rawState.offset, limit: rawState.limit
    };
    if (extra) Object.keys(extra).forEach(function (k) { q[k] = extra[k]; });
    return q;
  }

  /* 下载文本：Blob + <a download>（沙箱允许下载，但不允许弹窗） */
  function downloadText(filename, mime, text) {
    try {
      var blob = new Blob([text], { type: (mime || "text/plain") + ";charset=utf-8" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = filename || "export.txt";
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      // 延后回收：立刻 revoke 在老浏览器上可能让下载取不到内容
      setTimeout(function () { URL.revokeObjectURL(url); }, 4000);
      return true;
    } catch (e) {
      return false;
    }
  }

  /**
   * 摘要单元格（2026-10-09）。
   *
   * 列表原先只有「原始结构 N 字 / 送审全文 N 字」，要看内容必须逐条点开 ——
   * 用户原话：「那这样我还得每个都得点开看，太麻烦了」。
   * 现在直接显示送审全文的**前 N 字**（后端截好 120 字），截断时补省略号。
   *
   * ⚠️ 必须 `esc()` 后再放进单元格：群聊原文可能含 `<` `&`，不转义就是注入面。
   * 换行是内容的一部分（群里就是那么发的），所以保留 —— 由 CSS 的
   * `white-space: pre-wrap` 负责，不在这里压成一团。
   */
  function excerptCell(row) {
    var text = String(row.excerpt == null ? "" : row.excerpt);
    if (!text) {
      return '<td class="excerpt"><span class="noline">（没有文本内容）</span></td>';
    }
    return '<td class="excerpt">' + esc(text) +
      (row.excerpt_clipped ? '<span class="noline">…</span>' : "") + "</td>";
  }

  var rawRenderSeq = 0;
  var rawLoadingTimer = null;

  function clearRawLoadingTimer() {
    if (rawLoadingTimer !== null) {
      clearInterval(rawLoadingTimer);
      rawLoadingTimer = null;
    }
  }

  async function renderRaw(host) {
    if (activeView && activeView !== "raw") return;
    host.classList.add("ui-stack");
    var seq = ++rawRenderSeq;
    invalidateReadRoutes(["raw/count", "raw/groups"]);
    var generation = navigationGeneration;
    var beforeId = rawState.before_id;
    var afterId = rawState.after_id;
    clearRawLoadingTimer();
    var nodes = [];
    //: 当前页先显示，群汇总和精确总数不再作为首屏依赖。
    var loading = el("div", { class: "empty" }, "正在读取原始记录…（先显示当前页）");
    host.replaceChildren(loading);
    var startedAt = Date.now();
    var ticker = setInterval(function () {
      if (!currentRender("raw", generation) || seq !== rawRenderSeq) return;
      var sec = Math.floor((Date.now() - startedAt) / 1000);
      if (sec >= 3) {
        loading.textContent = "正在读取原始记录…（已等待 " + sec + " 秒）";
      }
    }, 1000);
    rawLoadingTimer = ticker;
    var r;
    var listQuery = rawQuery({
      offset: (beforeId || afterId) ? 0 : rawState.offset,
      snapshot_id: rawState.snapshot_id
    });
    if (isSafeInteger(rawState.known_count) && rawState.known_count >= 0)
      listQuery.known_count = rawState.known_count;
    if (beforeId) listQuery.before_id = beforeId;
    if (afterId) listQuery.after_id = afterId;
    try {
      r = await call("apiGet", "raw/list", listQuery);
    } finally {
      //: **必须清掉**：不清就是一个永远在走的计时器（离开页面后还在跑）。
      clearInterval(ticker);
      if (rawLoadingTimer === ticker) rawLoadingTimer = null;
    }
    if (seq !== rawRenderSeq || !currentRender("raw", generation) || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data || {};

    // ① 敏感数据横幅 —— 这一页摊开的是群聊原文，必须一眼看到
    if (d.notice) nodes.push(el("div", { class: "privacybar" }, esc(d.notice)));

    if (!d.ready) {
      nodes.push(empty("存储未就绪，无法读取原始记录。"));
      host.replaceChildren.apply(host, nodes);
      return;
    }
    rawState.snapshot_id = safeSnapshot(d.snapshot_id);
    rawState.before_id = null; rawState.after_id = null;
    rawState.has_older = d.has_older === true || d.has_more === true;
    rawState.has_newer = d.has_newer === true;
    rawState.busy = false;

    // ② 筛选区
    var paint = function () { renderRaw(host); };
    var filters = rawFilterRow(paint);
    // 回显当前筛选（切页/刷新后不能把条件丢了）
    filters.groupSel.value = rawState.group_ref;
    validRows(d.groups).forEach(function (g) {
      // 群名优先（备注 > 平台群名 > 裸标识），与违规记录页同一口径；
      // 后端 raw/list 已把 label/name 并好（build_raw_page）。
      var label = groupLabelOf(g) + "（" + g.count + " 条）";
      setGroupOption(filters.groupSel, g.group_ref, label);
    });
    filters.groupSel.value = rawState.group_ref;
    filters.qInput.value = rawState.q;
    function localDateTime(ts) {
      var n = Number(ts);
      if (!isFinite(n) || n <= 0) return "";
      var d = new Date(n * 1000);
      function pad(v) { return String(v).padStart(2, "0"); }
      return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
        "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
    }
    filters.sinceInput.value = localDateTime(rawState.since);
    filters.untilInput.value = localDateTime(rawState.until);
    nodes.push(filters.row);

    // ③ 导出区
    var expRow = el("div", { class: "ui-actions" });
    expRow.appendChild(el("span", { class: "hint" }, "导出当前筛选结果："));
    ["json", "jsonl", "txt"].forEach(function (fmt) {
      var btn = el("button", { class: "btn btn-sm", type: "button" }, fmt.toUpperCase());
      btn.addEventListener("click", async function () {
        btn.disabled = true;
        var original = btn.textContent;
        btn.textContent = "导出中…";
        var res = await call("apiGet", "raw/export", rawQuery({ format: fmt, offset: 0 }));
        btn.disabled = false;
        btn.textContent = original;
        if (!res.ok) { banner("导出失败：" + res.message, "error"); return; }
        var x = res.data || {};
        if (x.empty) { banner("当前筛选条件下没有记录，未生成文件。"); return; }
        if (x.error) { banner("导出失败：" + x.error, "error"); return; }
        var okDl = downloadText(x.filename, x.mime, x.text);
        if (!okDl) { banner("浏览器阻止了下载，请检查页面权限。", "error"); return; }
        // ⚠️ 被上限截断必须说出来，否则用户会以为导全了
        banner(x.truncated
          ? "已导出 " + x.count + " 条（**被上限截断**）。" + (x.truncated_hint || "")
          : "已导出 " + x.count + " 条。");
      });
      expRow.appendChild(btn);
    });
    nodes.push(expRow);

    // ④ 列表
    var rows = validRows(d.rows);
    if (!rows.length) {
      nodes.push(empty(rawState.offset === 0
        ? "没有原始记录。可能原因：①「原始消息留痕」未开启（设置 → 存储与运维）；②刚开启、还没有新消息进来；③本条被保留期清理。"
        : "这一页没有记录。"));
    } else {
      var table = el("table");
      // 列：时间 / 群 / 发送者 / 类型 / **摘要** / 长度 / 消息 ID / 操作
      // 2026-10-09 改版：加「摘要」列（用户："还得每个都得点开看，太麻烦了"），
      // 并把原来的「原始结构 N 字 / 送审全文 N 字」两列**并成一列**腾地方 ——
      // 它们本来就是一对对照值（截断与否一眼可辨），分开占两列不值。
      table.appendChild(el("thead", null,
        "<tr><th>时间</th><th>群</th><th>发送者</th><th>类型</th>" +
        "<th>摘要</th><th>长度</th><th>消息 ID</th><th></th></tr>"));
      var tb = el("tbody");
      rows.forEach(function (row) {
        var detailRow = el("tr");
        var detailCell = el("td", { colspan: "8" });
        detailRow.appendChild(detailCell);
        detailRow.hidden = true;

        var viewBtn = el("button", { class: "btn btn-sm", type: "button" }, "查看");
        viewBtn.addEventListener("click", async function () {
          if (!detailRow.hidden) { detailRow.hidden = true; viewBtn.textContent = "查看"; return; }
          viewBtn.disabled = true;
          var res = await call("apiGet", "raw/detail", { id: row.id });
          viewBtn.disabled = false;
          if (!res.ok) { detailCell.replaceChildren(empty("读取失败：" + res.message)); }
          else if (!res.data || !res.data.found) {
            detailCell.replaceChildren(empty("这条记录已不存在（可能被保留期清理了）。"));
          } else {
            detailCell.replaceChildren.apply(detailCell, buildRawDetail(res.data));
          }
          detailRow.hidden = false;
          viewBtn.textContent = "收起";
        });
        var tr = el("tr", null,
          "<td>" + esc(fmtTime(row.when || row.message_ts || row.ts)) + "</td>" +
          "<td><code class=\"copiable\" title=\"点击复制完整标识\">" +
            esc(row.group_ref) + "</code></td>" +
          "<td>" + esc(row.sender_name) +
            (row.direction === "out"
              ? ' <span class="tag" title="这是机器人自己发出的消息（不是收到的），落盘是为了能引用撤回它">机器人发的</span>'
              : "") + "</td>" +
          // 类型：**内容类别**（文本 / 图片 / 文本+图片 / 表情 / …）。
          // 此前用的是平台的 message_type，而带图消息的平台类型同样是 0
          // ⇒ 整页带图消息都显示"文本"（用户 2026-10-09 报的 bug）。
          "<td class=\"kind\">" + esc(row.kind_label || row.type_label || "") +
            (row.platform_tag
              ? ' <span class="tag" title="平台消息种类（与内容类别是两个维度）">' +
                esc(row.platform_tag) + "</span>"
              : "") + "</td>" +
          // 摘要：送审全文的前 N 字 —— 不必点开就能看出这条说了什么。
          // 被截断时给一个可见的省略号（本项目纪律：凡截断必须有信号）。
          excerptCell(row) +
          "<td class=\"sizes\">" + esc(row.rendered_len) + " 字" +
            (row.payload_len ? " / 原始 " + esc(row.payload_len) + " 字" : "") +
            (row.truncated ? ' <span class="tag tag-warn">已截断</span>' : "") +
            "</td>");
        tb.appendChild(tr);

        // 消息 ID 列：**可复制**（撤回要用它）。
        // 2026-10-05 用户问"Message ID 到底在哪里复制" —— 此前后端一直在返回
        // 这个字段，但**表格从没渲染过**，而操作台那里还写着"可从原始记录复制"，
        // 指了一个不显示它的页面。现在直接列出来。
        tr.appendChild(refCell(row.message_id, "（无）"));

        // 撤回按钮：**不必让用户复制粘贴** —— 看到消息就能直接处理。
        // 仍然两步确认（撤回不可撤销），且把"已存在多少秒"一并送上去（只作参考/记日志，
        // 后端不会据它本地拦截 —— 能否撤回由平台回答，见 core/ports.py 的 recall 契约）。
        var actCell = el("td");
        actCell.appendChild(quoteReplyBtn(row));
        var recallBtn = el("button", { class: "btn btn-sm", type: "button" }, "撤回");
        if (!row.message_id) {
          recallBtn.disabled = true;
          recallBtn.title = "这条记录没有消息 ID（可能是留痕早期写入的）";
        } else {
          recallBtn.addEventListener("click", async function () {
            if (!armed(recallBtn, "确认撤回？再点一次", "撤回")) return;
            recallBtn.disabled = true;
            var age = "";
            var when = Number(row.message_ts || row.ts || 0);
            if (when > 0) age = String(Math.max(0, Math.floor(Date.now() / 1000 - when)));
            var res = await call("apiPost", "ops/run", {
              op_id: "recall_message", group_ref: row.group_ref, confirm: "yes",
              params: { message_id: row.message_id, age_seconds: age }
            });
            recallBtn.disabled = false;
            showRowResult(actCell, recallBtn, res);
          });
        }
        actCell.appendChild(recallBtn);
        tr.appendChild(actCell);

        // ⚠️ ``viewBtn`` **在上面就建好并挂过监听器了**（见 detailRow 那段），
        //    这里**只能 append，绝不能再 var 一次**。
        //    2026-10-05 我在这里多写了一个 ``var viewBtn = el(...)`` ——
        //    同一个函数作用域内重复 var ⇒ **后建的覆盖先建的** ⇒
        //    挂进 DOM 的是**没有监听器的那个空壳** ⇒ 用户点「查看」没反应，
        //    而带监听器那个元素从未进过 DOM。
        //    这与本项目此前踩过的"JS 顶层同名函数覆盖"是**同一类缺陷**
        //    （后定义者赢），只是发生在函数作用域内。已加静态检查 E 防复发。
        actCell.appendChild(viewBtn);
        tb.appendChild(detailRow);
      });
      table.appendChild(tb);
      var resultScroll = el("div", { class: "table-scroll" });
      resultScroll.appendChild(table);
      nodes.push(resultScroll);
    }

    // ⑤ 当前页先显示，精确计数独立更新分页控件。
    var pager = makeAuditPager(rawState, rows, { onNavigate: paint, onRetry: paint });
    pager.update();
    nodes.push(pager.element);

    host.replaceChildren.apply(host, nodes);
    call("apiGet", "raw/count", rawQuery({
      offset: 0, snapshot_id: rawState.snapshot_id
    })).then(function (countResult) {
      if (!currentRender("raw", generation) || seq !== rawRenderSeq || countResult.cancelled) return;
      var countData = countResult.data || {};
      if (!countResult.ok || !auditCountIsReady(countData, rawState.snapshot_id)) {
        pager.setStatus(countData.message || countResult.message ||
          "总量暂时无法读取，仍可使用上一页和下一页。");
        return;
      }
      pager.setCount(countData.count);
    }).catch(function () {
      if (currentRender("raw", generation) && seq === rawRenderSeq)
        pager.setStatus("总量暂时无法读取，仍可使用上一页和下一页。");
    });
    // 群汇总会扫描全表，放在当前页绘制完成后加载，慢查询也不会挡住记录列表。
    call("apiGet", "raw/groups", {}).then(function (gr) {
      if (!currentRender("raw", generation) || seq !== rawRenderSeq ||
          !gr.ok || gr.cancelled || !gr.data || !gr.data.ready) return;
      validRows(gr.data.groups).forEach(function (g) {
        if (!g || !g.group_ref) return;
        var count = Number(g.count);
        var countLabel = g.count === null || g.count === undefined || !isSafeInteger(count) || count < 0
          ? "" : "（" + count + " 条）";
        var label = groupLabelOf(g) + countLabel;
        setGroupOption(filters.groupSel, g.group_ref, label);
      });
      filters.groupSel.value = rawState.group_ref;
    }).catch(function () { /* 群名清单失败不影响当前页记录。 */ });
  }

  /* 单条详情：把「送审全文」与「平台原始结构」分开摊开
   *
   * 为什么分两块而不是混在一起：它们回答的是**两个不同的问题** ——
   * 前者是"我们当时看见了什么"，后者是"平台到底发了什么"。
   * 两者不一致时正是最需要查的（说明采集环节丢了东西），混在一起就看不出差异了。
   */
  function buildRawDetail(x) {
    var out = [];
    var info = el("div", { class: "hint" },
      "消息时间 <b>" + esc(fmtTime(x.when || x.message_ts || x.ts)) + "</b>　" +
      "落盘时间 " + esc(fmtTime(x.ts)) + "　" +
      "群 <code>" + esc(x.group_ref) + "</code>　发送者 <code>" + esc(x.sender_ref) + "</code>　" +
      "消息 id <code>" + esc(x.message_id) + "</code>　类型 " + esc(x.type_label) +
      (x.truncated ? '　<span class="tag tag-warn">该条原始结构已被单条体积上限截断</span>' : ""));
    out.push(info);

    function block(title, text, clipped) {
      out.push(el("h4", { class: "hint" }, esc(title) +
        (clipped ? "（**显示已截断**，完整内容请用上面的导出）" : "")));
      var pre = el("pre", { class: "codeblock tall" }, esc(text || "（空）"));
      var bar = el("div", { class: "row" });
      var copyBtn = el("button", { class: "btn btn-sm", type: "button" }, "复制原文");
      copyBtn.addEventListener("click", function () { copyText(text || "", copyBtn); });
      bar.appendChild(copyBtn);
      out.push(bar);
      out.push(pre);
    }

    block("送审全文（未截断合成的那一份）", x.rendered, x.rendered_clipped);
    block("平台原始结构（平台发来的原始 JSON，未经清洗）", x.payload, x.payload_clipped);

    if (x.extra && Object.keys(x.extra).length) {
      out.push(el("h4", { class: "hint" }, "附加信息（附件元数据等）"));
      out.push(el("pre", { class: "codeblock" },
        esc(JSON.stringify(x.extra, null, 2))));
    }

    // ── 图片文字 OCR（v0.71.0）──────────────────────────────────
    // 用户 2026-11-04：OCR 文本入库供盘查，但绝不送大模型。
    var ocr = x.ocr || {};
    var ocrRows = ocr.results || [];
    out.push(el("h4", { class: "hint" },
      "图片文字 OCR（" + (ocrRows.length ? ocrRows.length + " 张" : "无记录") + "）"));
    if (!ocrRows.length) {
      out.push(el("div", { class: "empty" }, esc(ocr.note || "没有 OCR 结果。")));
    } else {
      ocrRows.forEach(function (o, i) {
        var head = "图 #" + (Number(o.image_index || 0) + 1) + "　" +
          (o.engine || "未知引擎") + (o.engine_version ? " " + o.engine_version : "") +
          "　状态 " + (o.status || "?") +
          (o.confidence != null ? "　平均置信度 " + Number(o.confidence).toFixed(3) : "") +
          "　" + Number(o.elapsed_ms || 0) + "ms" +
          (o.truncated ? "　<span class=\"tag tag-warn\">已截断</span>" : "");
        out.push(el("div", { class: "hint" }, head));
        if ((o.matched_list_ids || []).length) {
          out.push(el("div", { class: "hint" },
            "命中文字词表 id：" + esc((o.matched_list_ids || []).join(", "))));
        }
        if (o.detail) {
          out.push(el("div", { class: "hint" }, esc(String(o.detail))));
        }
        if (o.text) {
          out.push(el("pre", { class: "codeblock tall" }, esc(o.text)));
        } else {
          out.push(el("div", { class: "empty" }, "（没有识别出文字）"));
        }
      });
    }

    // ── 大模型判定（2026-10-18）──────────────────────────────────
    // 用户要的是「点开就能看到模型返回了什么、为什么这么判」。
    // 三件事必须做到：① 合规也要有；② 没判要说清为什么；③ 截断必须可见。
    var judge = x.judge || {};
    var calls = judge.calls || [];
    out.push(el("h4", { class: "hint" },
      "大模型判定（" + (calls.length ? calls.length + " 次调用" : "无调用记录") + "）"));
    if (!calls.length) {
      out.push(el("div", { class: "empty" },
        esc(judge.note || "这条消息没有判定留痕。")));
    } else {
      calls.forEach(function (c, i) {
        var ok = !!c.ok;
        var head = "#" + (i + 1) + " " +
          (c.used_provider_id || c.provider_id || "（未知模型）") + "　" +
          (ok ? "✅ 有返回" : "⚠️ 没拿到内容（" + (c.reason || "未知") + "）") +
          "　" + (Number(c.latency_ms || 0)) + "ms" +
          (c.image_count ? "　图 " + c.image_count + " 张" : "") +
          (c.source === "backfill" ? "　（补判）" : "");
        out.push(el("div", { class: "hint" }, esc(head)));

        if (c.parsed_ok) {
          out.push(el("div", { class: "hint" },
            "解析：" + (c.violation ? "**违规**" : "合规") +
            "　严重度 " + Number(c.severity || 0) +
            (c.category ? "　类别 " + esc(c.category) : "") +
            (c.judge_reason ? "　依据：" + esc(c.judge_reason) : "")));
        } else if (ok) {
          out.push(el("div", { class: "hint" },
            "解析：**没能解析出判定**（模型输出非法）—— 看下面的原文。"));
        }

        if (c.reply) {
          var tail = c.reply_truncated
            ? "　<span class=\"tag tag-warn\">已截断（原文共 " +
              Number(c.reply_chars || 0) + " 字）</span>"
            : "";
          var title = el("div", { class: "hint" },
            "模型返回原文" + tail);
          out.push(title);
          out.push(el("pre", { class: "codeblock tall" }, esc(c.reply)));
        } else if (ok && Number(c.reply_chars || 0) > 0) {
          out.push(el("div", { class: "hint" },
            "模型返回原文：按设置未保存（共 " + Number(c.reply_chars || 0) + " 字）。" +
            "想留存原文请在「设置 → 语义判定 → 高级」里打开「留存模型原文」。"));
        }
      });
    }
    if (judge.note && calls.length) {
      out.push(el("div", { class: "hint" }, esc(judge.note)));
    }
    return out;
  }


  /* ── 数据清理 ────────────────────────────────────────────────
   *
   * 用户 2026-10-05 问：「我该怎么清除软件里的这些历史数据？」
   *
   * 在此之前只有两条路：等保留期到了由后台维护自动清（不可控），
   * 或者手工去改数据库文件（不该让用户做）。这一页就是把可控的那条补上。
   *
   * 三条设计约束：
   *   1. **先看清再动手** —— 每类都显示"现在有多少条"，以及"按保留期清会删多少"；
   *   2. **危险分级可见** —— 内存缓存（低）/ 违规记录（中）/ 原始消息（高，不可恢复）
   *      用不同的说明与颜色，别让人把"清缓存"和"删聊天原文"当同一件事；
   *   3. **两道确认** —— 按钮两步确认（沙箱没有 allow-modals，不能用 confirm()），
   *      且「清除全部」必须输入确认词 DELETE；**后端也校验同一个词**，
   *      因为前端只是少误点，不是安全边界（谁都能直接 curl）。
   */
  var purgeConfirm = "";
  var purgeRenderSequence = 0;

  function purgeRiskTag(risk) {
    var cls = risk === "高" ? "tag tag-danger" : (risk === "中" ? "tag tag-warn" : "tag tag-ok");
    return '<span class="' + cls + '">风险 ' + esc(risk) + "</span>";
  }

  function purgeInteger(v) {
    var parsed;
    if (typeof v === "number") parsed = v;
    else if (typeof v === "string" && /^\d{1,16}$/.test(v)) parsed = Number(v);
    else return null;
    return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
  }

  function fmtCount(v) {
    // null 与 0 **必须分开显示**：0 是"真没有"，null 是"我没看到"
    var count = purgeInteger(v);
    if (count === null) return "—（读取不到）";
    return count + " 条";
  }

  async function renderPurge(host) {
    if (activeView && activeView !== "purge") return;
    host.classList.add("ui-stack");
    var generation = navigationGeneration;
    var sequence = ++purgeRenderSequence;
    host.replaceChildren(empty("正在读取清理统计…"));
    var r = await call("apiGet", "purge/page", { details: 0 });
    if (!currentRender("purge", generation) || sequence !== purgeRenderSequence || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message || "读取清理统计失败")); return; }
    var d = r.data || {};
    var shouldLoadDetails = d.ready === true && d.details_ready !== true;
    var nodes = [];
    var countNodes = Object.create(null);
    var dryRunNodes = Object.create(null);
    var detailStatus = el("div", { class: "ui-muted", role: "status", "aria-live": "polite" });
    if (shouldLoadDetails) detailStatus.textContent = "正在补充保留期统计…";

    if (d.notice) nodes.push(el("div", { class: "privacybar" }, esc(d.notice)));

    var scopePanel = uiPanel("清理范围", helpTip(
      "各类数据支持的清理范围由后端决定。清除全部历史数据需要确认词，缓存清理会让内容重新接受审核。使用审计有独立保留期。词表、图片黑名单、群策略与绑定请到对应页面管理。",
      "查看数据清理说明"));
    scopePanel.body.classList.add("ui-stack");
    var cbox = el("div", { class: "ui-form-stack" });
    var cinput = el("input", { type: "text", placeholder: String(d.confirm_word || "DELETE") });
    cinput.value = purgeConfirm;
    cinput.addEventListener("input", function () { purgeConfirm = cinput.value; });
    var confirmField = uiField("确认词（清除全部历史数据时）", cinput);
    confirmField.appendChild(el("div", { class: "hint" },
      "输入 " + esc(d.confirm_word || "DELETE") + " 后可执行全部清理。"));
    cbox.appendChild(confirmField);
    scopePanel.body.appendChild(cbox);
    scopePanel.body.appendChild(el("div", { class: "ui-status-strip" },
      "消息记录保留期 · " + esc(d.retention_days) + " 天；使用审计按独立保留期清理"));
    scopePanel.header.appendChild(viewButton("保留期设置", "settings"));
    nodes.push(scopePanel.panel);

    // 删除审计（2026-11-02）：只显示最近 20 条——它的用途是“数据怎么没的”，
    // 不是第二个原始记录页，所以不在这里放分页/筛选。
    //: `_arr` 是 renderOverview 的局部函数，renderPurge 用不到；这里直接判数组。
    var recentDeletions = Array.isArray(d.recent_deletions) ? validRows(d.recent_deletions) : [];
    var auditPanel = uiPanel("最近删除审计", helpTip(
      "记录批量和自动清理，展示最近 20 条。单条词表、图片、群配置的编辑记录由对应功能管理。",
      "查看删除审计范围"));
    if (d.ready && recentDeletions.length) {
      var auditLabels = {
        maintenance: "维护任务", raw_trim: "条数裁剪", panel: "面板清理",
        backfill: "补判任务", startup: "启动清理", join_refresh: "入群刷新"
      };
      var targetLabels = {
        raw_messages: "原始记录", violations: "违规记录", judge_calls: "判定留痕",
        group_members: "群成员", dedup_cache: "去重缓存", judge_backfill: "补判队列",
        admin_audit: "管理操作审计"
      };
      auditPanel.header.appendChild(el("span", { class: "tag" },
        esc(d.deletion_audit_total || 0) + " 条"));
      var at = el("table");
      at.appendChild(el("thead", null,
        "<tr><th>时间</th><th>来源</th><th>对象</th><th>范围</th><th>删除</th><th>说明</th></tr>"));
      var ab = el("tbody");
      recentDeletions.forEach(function (x) {
        var src = auditLabels[x.source] || x.source || "—";
        var tgt = targetLabels[x.target] || x.target || "—";
        var detail = String(x.detail || "");
        if (detail.length > 140) detail = detail.slice(0, 140) + "…";
        var counts = "";
        if (x.before_count !== null && x.before_count !== undefined
            || x.after_count !== null && x.after_count !== undefined) {
          counts = "（删除前 " + (x.before_count === null || x.before_count === undefined ? "—" : x.before_count)
            + " / 删除后 " + (x.after_count === null || x.after_count === undefined ? "—" : x.after_count) + "）";
          detail = counts + (detail ? "；" + detail : "");
        }
        ab.appendChild(el("tr", null,
          "<td>" + esc(fmtTime(x.ts)) + "</td>" +
          "<td>" + esc(src) + "</td>" +
          "<td>" + esc(tgt) + "</td>" +
          "<td>" + esc(x.scope || "—") + "</td>" +
          '<td class="sizes">' + esc(Number(x.removed || 0)) + " 条</td>" +
          '<td class="excerpt">' + esc(detail || "—") + "</td>"));
      });
      at.appendChild(ab);
      var auditScroll = el("div", { class: "table-scroll" });
      auditScroll.appendChild(at);
      auditPanel.body.appendChild(auditScroll);
    } else if (d.ready) {
      auditPanel.body.appendChild(empty("暂无删除审计。"));
    } else {
      auditPanel.body.appendChild(empty("存储未就绪，无法读取删除审计。"));
    }

    if (!d.ready) {
      nodes.push(empty("存储未就绪：下面只能看到内存缓存的条数。"));
    }

    var groups = validRows(d.groups);
    var groupSel = el("select");
    groupSel.appendChild(el("option", { value: "" }, "（选择要清除的群）"));
    groups.forEach(function (g) {
      // 群名优先（备注 > 平台群名 > 裸标识）—— 与违规/原始记录页同一口径。
      groupSel.appendChild(el("option", { value: g.group_ref },
        esc(groupLabelOf(g) + "（" + g.count + " 条）")));
    });
    cbox.appendChild(uiField("目标群（按群清理时）", groupSel));
    var targets = el("div", { class: "ui-section-grid" });
    targets.classList.add("purge-target-grid");
    nodes.push(targets);

    validRows(d.items).forEach(function (it) {
      var targetPanel = uiPanel(String(it.label || it.target), helpTip(String(it.desc || ""), "查看清理对象说明"));
      targetPanel.panel.classList.add("dangerbox");
      var box = targetPanel.body;
      box.classList.add("ui-stack");
      var titleMeta = el("div", { class: "dtitle" });
      titleMeta.appendChild(el("span", null, purgeRiskTag(it.risk)));
      titleMeta.appendChild(el("span", null, '<span class="tag">' + esc(it.where) + "</span>"));
      var dryRunTag = el("span", { class: "tag tag-warn", hidden: true });
      titleMeta.appendChild(dryRunTag);
      targetPanel.header.appendChild(titleMeta);

      var cnt = "现有 " + fmtCount(it.total);
      var olderCount = purgeInteger(it.older);
      var retentionLabel = it.target === "admin_audit" ? "审计保留期"
        : (it.target === "relay_metrics" ? "统计保留期" : "");
      var targetRetention = retentionLabel && purgeInteger(it.retention_days) !== null
        ? "（" + retentionLabel + " " + purgeInteger(it.retention_days) + " 天）" : "";
      if (olderCount !== null) cnt += "　|　保留期外 " + olderCount + " 条" + targetRetention;
      else if (shouldLoadDetails) cnt += "　|　保留期外统计中";
      var countNode = el("div", { class: "dcount" }, esc(cnt));
      box.appendChild(countNode);
      if (typeof it.target === "string" && it.target.length <= 128) {
        countNodes[it.target] = countNode;
        dryRunNodes[it.target] = dryRunTag;
      }
      if (it.need_confirm_for_all) box.appendChild(el("div", { class: "hint fwarn" }, "清理后无法恢复。"));

      var btns = el("div", { class: "ui-actions" });

      function purgeBtn(text, scope, cls) {
        var btn = el("button", { class: "btn btn-sm " + (cls || "btn-danger"), type: "button" }, text);
        var isAll = scope === "all";
        btn.addEventListener("click", async function () {
          // 两步确认（不用 confirm —— 沙箱缺 allow-modals，它恒为 false）
          if (!armed(btn, "确认" + text + "？", text)) return;
          // 是否需要确认词**由后端决定**（need_confirm_for_all）——
          // 两边各判一次必然漂移，漂移的表现是"前端放行、后端拒绝"（莫名失败）。
          // 判据是「**删了会不会真的丢数据**」：缓存类删掉只是"重新送审"，
          // 而改完提示词后清缓存是日常动作 ⇒ 不要确认词（避免被绕过）。
          // ⚠️ 2026-10-09：缓存开始落盘后，若还按"存在数据库就要确认"来判，
          //    清缓存会突然要确认词 —— 而它删的仍然只是缓存。
          if (isAll && it.need_confirm_for_all
              && purgeConfirm.trim() !== (d.confirm_word || "DELETE")) {
            banner("「" + it.label + "」的「清除全部」需要先在输入框里输入 "
              + (d.confirm_word || "DELETE") + "。", "error");
            return;
          }
          if (scope === "group" && !groupSel.value) {
            banner("请先在上方选择要清除的群。", "error");
            return;
          }
          btn.disabled = true;
          var res = await call("apiPost", "purge/run", {
            target: it.target, scope: scope,
            group_ref: scope === "group" ? groupSel.value : "",
            confirm: isAll ? purgeConfirm.trim() : ""
          });
          btn.disabled = false;
          if (!res.ok) { banner("清除失败：" + res.message, "error"); return; }
          var x = res.data || {};
          banner("「" + it.label + "」已清除 " + x.removed + " 条"
            + (x.before !== null && x.before !== undefined ? "（清除前 " + x.before + " 条）" : "")
            + "。" + (x.hint || ""));
          renderPurge(host);
        });
        return btn;
      }

      // 按钮**按后端声明的 scopes 渲染**（2026-10-09 修）。
      // 原先三个按钮是**写死**的：缓存类也会看到「清除保留期外的」，
      // 点了才被后端拒绝 —— 那正是本文件自己警告的"前端放行、后端拒绝"
      // （用户看到的是莫名失败，还得自己猜为什么这一类不行）。
      // 现在：声明在哪就渲染到哪；顺序仍按"先安全后危险"。
      var SCOPE_BTN = {
        older: "清理过期",
        group: "清理选中群",
        all: "清除全部"
      };
      var offered = Array.isArray(it.scopes) ? it.scopes : ["all"];
      ["older", "group", "all"].forEach(function (s) {
        if (offered.indexOf(s) >= 0) btns.appendChild(purgeBtn(SCOPE_BTN[s], s));
      });
      btns.classList.add("ui-panel-footer");
      targetPanel.panel.appendChild(btns);
      targets.appendChild(targetPanel.panel);
    });

    if (shouldLoadDetails) nodes.push(detailStatus);

    nodes.push(auditPanel.panel);

    host.replaceChildren.apply(host, nodes);

    if (shouldLoadDetails) {
      call("apiGet", "purge/page", { details: 1 }).then(function (details) {
        if (!currentRender("purge", generation) || sequence !== purgeRenderSequence || details.cancelled) return;
        var payload = details.data && typeof details.data === "object" && !Array.isArray(details.data)
          ? details.data : {};
        var rows = Array.isArray(payload.items) ? payload.items.slice(0, 100) : [];
        if (!details.ok || payload.details_ready !== true) {
          detailStatus.textContent = details.message || "保留期统计暂时无法完成。";
          return;
        }
        rows.forEach(function (item) {
          if (!item || typeof item !== "object" || Array.isArray(item) ||
              typeof item.target !== "string" || item.target.length > 128) return;
          var countNode = countNodes[item.target];
          if (!countNode) return;
          var countText = "现有 " + fmtCount(item.total);
          var olderCount = purgeInteger(item.older);
          var retentionLabel = item.target === "admin_audit" ? "审计保留期"
            : (item.target === "relay_metrics" ? "统计保留期" : "");
          var targetRetention = retentionLabel && purgeInteger(item.retention_days) !== null
            ? "（" + retentionLabel + " " + purgeInteger(item.retention_days) + " 天）" : "";
          if (olderCount !== null) countText += "　|　保留期外 " + olderCount + " 条" + targetRetention;
          else countText += "　|　保留期外 —";
          countNode.textContent = countText;
          var dryRunTag = dryRunNodes[item.target];
          var dryRunCount = purgeInteger(item.dry_run);
          if (dryRunTag && dryRunCount !== null && dryRunCount > 0) {
            dryRunTag.textContent = "含演练 " + dryRunCount + " 条";
            dryRunTag.hidden = false;
          }
        });
        detailStatus.textContent = "保留期统计已更新。";
        setTimeout(function () {
          if (detailStatus.parentNode && currentRender("purge", generation) && sequence === purgeRenderSequence)
            detailStatus.parentNode.removeChild(detailStatus);
        }, 1800);
      }).catch(function () {
        if (currentRender("purge", generation) && sequence === purgeRenderSequence)
          detailStatus.textContent = "保留期统计暂时无法完成。";
      });
    }
  }


  /* ── 群成员：按群勾选，批量设置免审 ──────────────────────────
   *
   * 用户 2026-10-05：「QQ机器人能直接获取群内所有群成员的信息吗。我现在想批量
   * 设置群成员免审，挨个艾特人太麻烦。能不能给一个页面，给我单个群的批量群成员
   * 信息？然后你直接从中点击选择，就可以设置这个人在该群的免审。」
   *
   * ⚠️ **这个页面最重要的一件事是把边界说清楚**：平台不给成员列表
   * （`GET /v2/groups/{openid}/members` 内邀中，仅白名单），
   * 所以这里列的是**发过言的成员**。把"见过的"说成"全部"，
   * 用户会按错误的名单做决策 —— 那比不提供这个页面更糟。
   * `notice` 收在筛选面板帮助中，空状态给出获得成员记录的方式。
   */
  var memState = { group_ref: "", q: "", role: "", offset: 0, limit: 200 };
  var memSelected = Object.create(null);   // sender_ref -> true（跨翻页保留）
  var memRenderSequence = 0;

  async function renderMembers(host) {
    if (activeView && activeView !== "members") return;
    var renderSequence = ++memRenderSequence;
    var generation = navigationGeneration;
    var r = await call("apiGet", "members/list", {
      group_ref: memState.group_ref, q: memState.q,
      role: memState.role, offset: memState.offset, limit: memState.limit
    });
    if (r.cancelled || renderSequence !== memRenderSequence || !currentRender("members", generation)) return;
    if (!r.ok) { host.replaceChildren(empty(r.message)); return; }
    var d = r.data && typeof r.data === "object" && !Array.isArray(r.data) ? r.data : {};
    var exemptUnavailable = typeof d.exempt_warning === "string" && d.exempt_warning.length > 0;
    if (exemptUnavailable) memSelected = Object.create(null);
    var nodes = [];

    if (d.ready !== true) {
      nodes.push(empty(d.error || "群成员名录服务未装配。"));
      host.replaceChildren.apply(host, nodes);
      return;
    }
    if (d.enabled === false) {
      nodes.push(empty("群成员名录已关闭（设置 →「生效范围与豁免」→ 群成员名录）。"
        + "打开后才会开始积累。"));
      host.replaceChildren.apply(host, nodes);
      return;
    }
    if (d.degraded === true) {
      // 存储不可用 = 只活在内存里、重启即丢。必须说出来，否则用户以为"列表在长就是好的"。
      nodes.push(el("div", { class: "banner" },
        "⚠️ 存储未就绪：名录只在内存里，**重启即丢**，也不会出现在下面的列表里。"
        + "请检查数据库，或先不用这个页面的数据做决策。"));
    }

    var paint = function () {
      var pending = renderMembers(host);
      if (addBtn) updateSelection();
      return pending;
    };

    /* ── 选群 ── */
    var groups = Array.isArray(d.groups)
      ? d.groups.slice(0, 2000).filter(function (group) {
        return group && typeof group === "object" && !Array.isArray(group) &&
          typeof group.group_ref === "string" && group.group_ref.length > 0 &&
          group.group_ref.length <= 256;
      }) : [];
    if (!groups.length) {
      nodes.push(empty("还没有任何成员记录。名录是从**收到的消息**里积累的 —— "
        + "等群里有人说话，这里就会开始有数据。"));
      host.replaceChildren.apply(host, nodes);
      return;
    }
    var memberHelp = typeof d.notice === "string" && d.notice.length <= 2000
      ? helpTip(d.notice, "查看成员名录来源与覆盖范围") : null;
    var filters = uiPanel("查找成员", memberHelp);
    filters.panel.classList.add("member-filters");
    var grow = el("div", { class: "ui-filter-grid member-filter-grid" });
    var gsel = el("select");
    gsel.appendChild(el("option", { value: "" }, "选择一个群"));
    groups.forEach(function (g) {
      gsel.appendChild(el("option", { value: g.group_ref },
        esc(groupLabelOf(g))));
    });
    if (typeof d.group_ref === "string" && groups.some(function (g) { return g.group_ref === d.group_ref; }))
      memState.group_ref = d.group_ref;
    gsel.value = memState.group_ref;
    gsel.addEventListener("change", function () {
      memState.group_ref = gsel.value || "";
      memState.offset = 0;
      memSelected = Object.create(null);   // 换群就清空选择（不同群的标识体系不同，混着会设错人）
      paint();
    });
    grow.appendChild(uiField("群", gsel));
    filters.body.appendChild(grow);
    nodes.push(filters.panel);

    if (typeof d.group_ref !== "string" || !d.group_ref || d.group_ref.length > 256) {
      nodes.push(empty("选择群后查看成员与免审状态。"));
      host.replaceChildren.apply(host, nodes);
      return;
    }
    var renderedGroup = d.group_ref;
    function currentMemberForm() {
      return currentRender("members", generation) && renderSequence === memRenderSequence &&
        memState.group_ref === renderedGroup;
    }

    /* ── 筛选 ── */
    var qin = el("input", { placeholder: "搜索昵称或标识" });
    qin.value = memState.q;
    var rsel = el("select");
    [["", "全部成员"], ["exempt", "免审成员"], ["owner", "群主"], ["admin", "管理员"], ["member", "成员"], ["unknown", "未知"]]
      .forEach(function (pair) {
        rsel.appendChild(el("option", { value: pair[0] }, pair[1]));
      });
    rsel.value = memState.role;
    var go = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "查询");
    var reset = el("button", { class: "btn btn-sm", type: "button" }, "重置");
    go.addEventListener("click", function () {
      memState.q = qin.value.trim();
      memState.role = rsel.value || "";
      memState.offset = 0;
      paint();
    });
    reset.addEventListener("click", function () {
      memState = { group_ref: memState.group_ref, q: "", role: "", offset: 0, limit: 200 };
      memSelected = Object.create(null);
      paint();
    });
    qin.addEventListener("keydown", function (event) {
      if (event.key === "Enter") go.click();
    });
    grow.appendChild(uiField("搜索成员", qin));
    grow.appendChild(uiField("成员筛选", rsel,
      "免审成员来自本群免审名单，包含尚无发言记录的成员。可继续按昵称或标识搜索。"));
    var filterActions = el("div", { class: "ui-actions ui-panel-footer" });
    filterActions.appendChild(go); filterActions.appendChild(reset);
    filters.panel.appendChild(filterActions);

    /* ── 操作区 ── */
    var rows = Array.isArray(d.rows)
      ? d.rows.slice(0, 500).filter(function (row) {
        return row && typeof row === "object" && !Array.isArray(row) &&
          typeof row.sender_ref === "string" && row.sender_ref.length > 0 &&
          row.sender_ref.length <= 256;
      }) : [];
    function boundedCount(value) {
      var parsed;
      if (typeof value === "number") parsed = value;
      else if (typeof value === "string" && /^\d{1,16}$/.test(value)) parsed = Number(value);
      else return null;
      return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
    }
    var total = boundedCount(d.count);
    var exemptCount = boundedCount(d.exempt_count);
    var exemptChars = boundedCount(d.exempt_chars);
    var directory = uiPanel("成员列表");
    directory.panel.classList.add("member-directory");
    if (typeof d.exempt_warning === "string" && d.exempt_warning.length <= 500) {
      directory.body.appendChild(el("div", { class: "banner", role: "status" }, esc(d.exempt_warning)));
    }
    var summary = el("div", { class: "ui-status-strip member-summary" });
    summary.appendChild(el("span", null, "成员 <strong>" + (total === null ? "—" : total) + "</strong>"));
    summary.appendChild(el("span", null, "已免审 <strong>" + (exemptCount === null ? "—" : exemptCount) + "</strong>"));
    summary.appendChild(helpTip("免审名单使用 " + (exemptChars === null ? "未知" : exemptChars) + "/" + String(d.exempt_max_chars || 4000)
      + " 字。跨页保留勾选，切换群后清空选择。", "查看名单容量与勾选规则"));
    directory.header.appendChild(summary);
    var ops = el("div", { class: "ui-toolbar member-bulk-toolbar" });
    var selection = el("div", { class: "ui-actions" });
    var rowCheckboxes = [];
    var allBox = el("input", { type: "checkbox", "aria-label": "全选本页成员" });
    allBox.addEventListener("change", function () {
      if (!currentMemberForm()) return;
      rows.forEach(function (row) {
        if (allBox.checked) memSelected[row.sender_ref] = true;
        else delete memSelected[row.sender_ref];
      });
      rowCheckboxes.forEach(function (item) { item.control.checked = !!memSelected[item.ref]; });
      updateSelection();
    });
    var allLabel = el("label", { class: "ui-check" });
    allLabel.appendChild(allBox);
    allLabel.appendChild(el("span", null, "全选本页"));
    selection.appendChild(allLabel);

    function selCount() { return Object.keys(memSelected).length; }
    var addBtn = el("button", { class: "btn btn-primary btn-sm", type: "button" }, "设为免审");
    var rmBtn = el("button", { class: "btn btn-sm", type: "button" }, "取消免审");
    var setBtn = el("button", { class: "btn btn-danger btn-sm", type: "button" }, "替换免审名单");
    var info = el("span", { class: "ui-muted", role: "status", "aria-live": "polite" }, "已选 0 人");
    var sending = false;
    function updateSelection() {
      var count = selCount();
      info.textContent = "已选 " + count + " 人";
      var stale = !currentMemberForm();
      addBtn.disabled = rmBtn.disabled = setBtn.disabled =
        sending || stale || exemptUnavailable || count === 0;
      allBox.disabled = stale || exemptUnavailable;
      rowCheckboxes.forEach(function (item) {
        item.control.disabled = stale || exemptUnavailable;
      });
      allBox.checked = rows.length > 0 && rows.every(function (row) { return !!memSelected[row.sender_ref]; });
    }

    async function send(action) {
      if (sending || exemptUnavailable || !currentMemberForm()) return;
      var refs = Object.keys(memSelected);
      if (!refs.length) { banner("请先勾选成员。", "error"); return; }
      if (action === "set") {
        if (!armed(setBtn, "确认替换", "替换免审名单")) return;
      }
      var targetGroup = renderedGroup;
      var requestGeneration = navigationGeneration;
      sending = true;
      updateSelection();
      var res = await call("apiPost", "members/exempt", {
        group_ref: targetGroup, refs: refs, action: action
      });
      sending = false;
      if (!currentRender("members", requestGeneration) || !currentMemberForm()) return;
      updateSelection();
      if (!res.ok) { banner("设置失败：" + res.message, "error"); return; }
      var x = res.data || {};
      // 如实回报：added / removed / skipped 三个数都要说，
      // 只说"成功"会让人以为新加了 len(refs) 个
      var parts = [];
      if ((x.added || []).length) parts.push("新增 " + x.added.length + " 人");
      if ((x.removed || []).length) parts.push("移出 " + x.removed.length + " 人");
      if ((x.skipped || []).length) parts.push("本就已是免审 " + x.skipped.length + " 人（未改动）");
      banner("免审名单已更新：" + (parts.length ? parts.join("；") : "无变化")
        + "。现在共 " + x.after_count + " 人。");
      memSelected = Object.create(null);
      paint();
    }
    addBtn.addEventListener("click", function () { send("add"); });
    rmBtn.addEventListener("click", function () { send("remove"); });
    setBtn.addEventListener("click", function () { send("set"); });

    selection.appendChild(info);
    var batchActions = el("div", { class: "ui-actions" });
    batchActions.appendChild(addBtn);
    batchActions.appendChild(rmBtn);
    var more = el("details", { class: "ui-more" });
    more.appendChild(el("summary", { class: "btn btn-sm" }, "更多操作"));
    var moreBody = el("div", { class: "ui-more-body" });
    moreBody.appendChild(el("p", { class: "ui-muted" }, "替换后，未选成员会从本群免审名单移出。"));
    moreBody.appendChild(setBtn);
    more.appendChild(moreBody);
    batchActions.appendChild(more);
    ops.appendChild(selection);
    ops.appendChild(batchActions);
    directory.body.appendChild(ops);
    nodes.push(directory.panel);

    /* ── 成员表 ── */
    if (!rows.length) {
      directory.body.appendChild(empty(memState.q || memState.role
        ? "当前筛选条件下没有成员。"
        : "这个群还没有成员记录。等群里有人说话就会开始出现。"));
    } else {
      var table = el("table");
      table.appendChild(el("thead", null,
        "<tr><th></th><th>成员</th><th>标识</th><th>角色与最近观测</th>"
        + "<th>发言数</th><th>最近出现</th><th>免审</th></tr>"));
      var tb = el("tbody");
      rows.forEach(function (row) {
        var cb = el("input", { type: "checkbox" });
        cb.setAttribute("aria-label", "选择成员 " + row.sender_ref);
        rowCheckboxes.push({ control: cb, ref: row.sender_ref });
        cb.checked = !!memSelected[row.sender_ref];
        cb.addEventListener("change", function () {
          if (!currentMemberForm()) return;
          if (cb.checked) memSelected[row.sender_ref] = true;
          else delete memSelected[row.sender_ref];
          updateSelection();
        });
        var cbCell = el("td");
        cbCell.appendChild(cb);

        var tr = el("tr", { class: "memberrow" });
        tr.appendChild(cbCell);
        var memberCell = el("td", { class: "member-profile-cell" });
        var memberName = el("div", { class: "member-profile-name" });
        var displayName = typeof row.member_nickname === "string" && row.member_nickname
          ? row.member_nickname.slice(0, 64)
          : (typeof row.sender_name === "string" && row.sender_name ? row.sender_name.slice(0, 64) : "（无昵称）");
        var avatarFallback = el("span", { class: "member-avatar-placeholder", "aria-hidden": "true" });
        avatarFallback.textContent = Array.from(displayName)[0];
        memberName.appendChild(avatarFallback);
        var avatarUrl = typeof row.sender_avatar === "string" ? row.sender_avatar : "";
        if (avatarUrl.length <= 2048 && /^https:\/\/(?:[a-z0-9-]+\.)*(?:qlogo|qpic)\.cn\/[^<>"'\s\\]*$/i.test(avatarUrl)) {
          var avatar = el("img", {
            class: "member-avatar", alt: "", loading: "lazy",
            referrerpolicy: "no-referrer"
          });
          avatar.src = avatarUrl;
          avatar.addEventListener("load", function () {
            avatarFallback.hidden = true;
          }, { once: true });
          avatar.addEventListener("error", function () {
            avatar.hidden = true;
            avatarFallback.hidden = false;
          }, { once: true });
          memberName.appendChild(avatar);
        }
        memberName.appendChild(el("span", null, esc(displayName)));
        memberCell.appendChild(memberName);
        memberCell.appendChild(el("span", { class: "muted member-profile-meta" },
          row.observation_status === "unobserved" ? "尚无发言记录" :
            "资料观测 " + esc(row.profile_observed_at ? fmtTime(row.profile_observed_at) : "历史数据，时间未知")));
        memberName.setAttribute("title", row.profile_source_label || "来源未记录");
        tr.appendChild(memberCell);
        tr.appendChild(refCell(row.sender_ref, "（无标识）"));
        var roleCell = el("td", { class: "member-role-cell" });
        roleCell.setAttribute("title", row.role_source_label || "来源未记录");
        roleCell.appendChild(el("div", null, esc(row.role_label || "未知")));
        roleCell.appendChild(el("span", { class: "muted member-profile-meta" },
          "角色观测 " + esc(row.role_observed_at ? fmtTime(row.role_observed_at) : "历史数据，时间未知")));
        tr.appendChild(roleCell);
        tr.appendChild(el("td", null, esc(row.messages)));
        tr.appendChild(el("td", null, esc(fmtTime(row.last_seen))));
        var exemptStatus = row.exempt === true
          ? '<span class="savedot">✓ 已免审</span>'
          : (row.exempt === false ? '<span class="muted">—</span>' : '<span class="muted">未知</span>');
        tr.appendChild(el("td", null, exemptStatus));
        tb.appendChild(tr);
      });
      table.appendChild(tb);
      var memberTable = el("div", { class: "table-scroll" });
      memberTable.appendChild(table);
      directory.body.appendChild(memberTable);

      /* ── 分页 ── */
      var from = memState.offset + 1;
      var to = total === null ? memState.offset + rows.length : Math.min(memState.offset + rows.length, total);
      var page = el("div", { class: "ui-toolbar ui-panel-footer" });
      page.appendChild(el("span", { class: "ui-muted" },
        "共 " + (total === null ? "未知" : total) + " 人 · 第 " + from + "–" + to + " 人"));
      var prev = el("button", { class: "btn btn-sm", type: "button" }, "上一页");
      var next = el("button", { class: "btn btn-sm", type: "button" }, "下一页");
      prev.disabled = memState.offset <= 0;
      next.disabled = total === null || memState.offset + rows.length >= total;
      prev.addEventListener("click", function () {
        memState.offset = Math.max(0, memState.offset - memState.limit); paint();
      });
      next.addEventListener("click", function () {
        memState.offset += memState.limit; paint();
      });
      var paging = el("div", { class: "ui-actions" });
      paging.appendChild(prev); paging.appendChild(next);
      page.appendChild(paging);
      directory.panel.appendChild(page);
    }

    // 「一键把群主/管理员设为免审」：他们通常正是要免审的人
    var quick = el("div", { class: "ui-actions member-quick-filters" });
    quick.appendChild(el("span", { class: "ui-muted" }, "快捷筛选"));
    [["owner", "群主"], ["admin", "管理员"]].forEach(function (pair) {
      var b = el("button", { class: "btn btn-sm", type: "button" }, pair[1]);
      b.addEventListener("click", function () {
        memState.role = pair[0];
        memState.offset = 0;
        paint();
      });
      quick.appendChild(b);
    });
    filters.body.appendChild(quick);

    host.replaceChildren.apply(host, nodes);
    updateSelection();
  }

  /* ── 标签切换 ─────────────────────────────────────────────── */

  /* ══════════════════════════════════════════════════════════════════
     操作台（2026-10-05）

     面板上**唯一**会真正驱动机器人的地方：发消息 / 撤回 / 禁言 / 移除成员 / 查状态。
     之前这些能力只能靠群内命令或自动处置触发，面板 13 个页签全是"配置 + 查看"。

     三条纪律直接体现在界面上：
       ① **平台连接状态摆在最上面** —— 平台客户端只来自消息事件，AstrBot 重启后
          没收到过群消息时，一切写操作都会失败。这必须提前说，而不是让人去猜；
       ② **平台限制写在按钮旁边** —— 主动消息能被群主关掉、引用要 5 分钟内的凭据……
          它们是每一条都会真的挡住人的限制；
          ⚠️ 但"撤回只限 2 分钟"**不再是**其中一条：2026-10-06 实测证明平台
          并没有执行那个时限（150 秒、1.58 小时的消息都撤成功了）。
       ③ **高风险操作两步确认**（`armed`）—— 发到群里的消息收不回、禁言影响他人。
          ⚠️ 后端也校验同一个确认值，前端这一步只是"少误点"，不是安全边界。
     ══════════════════════════════════════════════════════════════════ */

  var opsState = { group_ref: "", batchOf: {}, prefill: null };
  var opsRenderSequence = 0;

  function opsContextCurrent(context) {
    return !!context && currentRender("ops", context.generation) &&
      opsRenderSequence === context.sequence && opsState.group_ref === context.group_ref;
  }

  /* ── 入群申请（v0.67.0）───────────────────────────────────────
   *
   * 位置在「操作卡片」**之上**：这是"今天真的要你动手"的事，比一堆操作按钮更该先看到。
   *
   * 三条纪律：
   *   1. **失败 ≠ 没有申请**：后端把 code/detail 原样带出来，这里照印 ——
   *      把平台失败渲染成"暂无申请"是这一块最容易犯的错。
   *   2. **不连发两次**：按钮 disabled + finally 恢复（抄「执行」按钮）；
   *      真正的"只批一次"在后端 claim，前端这一步只是少误点。
   *   3. 自动刷新只在**页面可见**时跑，切走/离开必须清掉（见 activate）。
   */
  var joinPoll = {
    timer: null, seconds: 0, group_ref: "", host: null, platform: null,
    inflight: false, generation: 0, sequence: 0
  };
  //: 一次性提示（刷新结果）。重渲染会换掉整块 DOM，所以提示必须**跨渲染**带过去，
  //: 否则用户点完刷新只看到一句瞬间消失的"正在拉取…"。
  var joinFlash = "";

  function stopJoinPoll() {
    if (joinPoll.timer !== null) { clearInterval(joinPoll.timer); joinPoll.timer = null; }
    joinPoll.host = null;
    joinPoll.group_ref = "";
    joinPoll.platform = null;
    joinPoll.inflight = false;
    joinPoll.sequence += 1;
  }
  function pauseJoinPoll() {
    if (joinPoll.timer !== null) { clearInterval(joinPoll.timer); joinPoll.timer = null; }
  }
  function resumeJoinPoll() {
    if (joinPoll.timer !== null || !joinPoll.host || !(joinPoll.seconds > 0)) return;
    if (!currentRender("ops", joinPoll.generation)) return;
    if (document.visibilityState === "hidden") return;
    var host = joinPoll.host;
    var groupRef = joinPoll.group_ref;
    var platform = joinPoll.platform;
    //: 刷的是**库**（join/list），不自动打平台 —— 自动拉取会把平台限频吃光。
    joinPoll.timer = setInterval(function () {
      if (document.visibilityState === "hidden") { pauseJoinPoll(); return; }
      if (!currentRender("ops", joinPoll.generation)) { stopJoinPoll(); return; }
      if (joinPoll.inflight) return;
      renderJoinBlock(host, groupRef, platform);
    }, Math.max(5, Number(joinPoll.seconds) || 0) * 1000);
  }

  function joinPanel(groupRef, platform) {
    var box = el("div", { class: "card joinpanel" });
    renderJoinBlock(box, groupRef, platform);
    return box;
  }

  async function renderJoinBlock(host, groupRef, platform) {
    if (activeView && activeView !== "ops") return;
    if (joinPoll.inflight && joinPoll.host === host && joinPoll.group_ref === groupRef) return;
    var generation = navigationGeneration;
    var sequence = ++joinPoll.sequence;
    joinPoll.inflight = true;
    joinPoll.host = host;
    joinPoll.group_ref = groupRef;
    joinPoll.generation = generation;
    var r;
    try {
      r = await call("apiGet", "join/list", { group_ref: groupRef });
    } finally {
      if (joinPoll.sequence === sequence) joinPoll.inflight = false;
    }
    if (!currentRender("ops", generation) || joinPoll.sequence !== sequence || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty("读取入群申请失败：" + (r.message || ""))); return; }
    var d = r.data || {};
    var counts = d.counts || {};
    var pending = Number(counts.pending || 0);
    var platformOk = !platform || !!platform.ready;
    var nodes = [];
    var head = el("div", { class: "row" });
    head.appendChild(el("strong", null, "入群申请"));
    var stateText;
    if (!d.enabled) stateText = "未启用（设置里关着）";
    else if (!platformOk) stateText = "平台未连接";
    else stateText = "共 " + pending + " 条待处理";
    head.appendChild(el("span", {
      class: "tag" + (d.enabled && platformOk ? "" : " tag-warn")
    }, esc(stateText)));

    var refreshBtn = el("button", { class: "btn btn-sm", type: "button" }, "从平台刷新");
    if (!d.enabled || !platformOk) {
      refreshBtn.disabled = true;
      refreshBtn.setAttribute("title", !d.enabled
        ? "入群审批已在设置里关闭（advanced.join_request_enable）"
        : "平台连接尚未建立：先在任意群里发一条消息再回来");
    }
    var refreshOut = el("div", { class: "hint" });
    refreshBtn.addEventListener("click", async function () {
      refreshBtn.disabled = true;   // ★ 防连发；后端 claim 才是"只批一次"的保证
      refreshOut.textContent = "正在从平台拉取…";
      try {
        var res = await call("apiPost", "join/refresh", { group_ref: groupRef });
        var data = (res && res.data) || {};
        if (!res.ok) { refreshOut.textContent = "刷新失败：" + (res.message || "请求失败"); return; }
        if (!data.ok) {
          //: ★ 平台失败与"没有申请"是**两件事**，code/detail 必须原样给人看。
          refreshOut.textContent = "刷新失败（" + (data.code || "未知原因") + "）：" +
            (data.detail || "平台没有给出原因");
          return;
        }
        refreshOut.textContent = "已从平台拉到 " + Number(data.pulled || 0) + " 条。";
        joinFlash = refreshOut.textContent;
        if (currentRender("ops", generation)) await renderJoinBlock(host, groupRef, platform);
      } finally { refreshBtn.disabled = false; }
    });
    head.appendChild(refreshBtn);

    /* 「清理记录」（v0.67.1）—— 用户问"我怎么清掉历史审批数据"。
     *
     * 两个范围都要**说清后果**：
     *   handled 只删已处理，待处理/处理中一条不动（安全默认）；
     *   all 连待处理一起删 —— 但平台下次刷新会**重新写回来**，必须写在弹窗里，
     *   否则用户会以为"清掉了就不会再来"。
     * 后端要 `confirm=purge` 才动手（前端这两步只是少误点，不是安全边界）。
     */
    var purgeBtn = el("button", { class: "btn btn-sm", type: "button" }, "清理记录");
    if (!d.enabled) purgeBtn.disabled = true;
    purgeBtn.addEventListener("click", async function () {
      var sel = el("select");
      sel.appendChild(el("option", { value: "handled" },
        "只删已处理（同意 / 拒绝 / 未生效）—— 待处理的不动"));
      sel.appendChild(el("option", { value: "all" },
        "全部删除（含待处理）"));
      var extra = el("div");
      extra.appendChild(el("p", { class: "modal-line" }, "清理范围（只清本群）："));
      extra.appendChild(sel);
      var go = await confirmDialog({
        title: "清理本群的入群申请记录？",
        lines: [
          "删除后**不能恢复**。",
          "「全部删除」之后，平台下次「从平台刷新」会把仍然有效的申请重新写回来 —— " +
          "想让它彻底不再出现，只能在平台上同意/拒绝，或去平台设置里处理。"
        ],
        extra: extra, confirmText: "清理", cancelText: "取消"
      });
      if (!go) return;
      purgeBtn.disabled = true;
      try {
        var res = await call("apiPost", "join/purge", {
          group_ref: groupRef, scope: String(sel.value || "handled"), confirm: "purge"
        });
        if (!res.ok) { refreshOut.textContent = "清理失败：" + (res.message || "请求失败"); return; }
        var pd = res.data || {};
        joinFlash = pd.ok
          ? (pd.detail || ("已删除 " + Number(pd.deleted || 0) + " 条。"))
          : ("清理失败（" + (pd.code || "未知原因") + "）：" + (pd.detail || ""));
        if (currentRender("ops", generation)) await renderJoinBlock(host, groupRef, platform);
      } finally { purgeBtn.disabled = false; }
    });
    head.appendChild(purgeBtn);
    var flash = joinFlash;
    joinFlash = "";
    nodes.push(head);
    if (flash) nodes.push(el("div", { class: "hint" }, esc(flash)));
    if (refreshOut.textContent) nodes.push(refreshOut);

    if (d.notice) nodes.push(el("div", { class: "callout" }, esc(d.notice)));

    var rows = d.rows || [];
    if (!rows.length) {
      nodes.push(empty(d.enabled
        ? "库里还没有这个群的申请。点「从平台刷新」去拉一次。"
        : "入群审批未启用，所以也没有申请可批。"));
    } else {
      var table = el("table");
      table.appendChild(el("thead", null,
        "<tr><th>申请人</th><th>申请时间</th><th>来源</th><th>风控提示</th>" +
        "<th>验证问答</th><th>状态</th><th>操作</th></tr>"));
      var tb = el("tbody");
      rows.forEach(function (row) { tb.appendChild(joinRow(groupRef, row)); });
      table.appendChild(tb);
      nodes.push(table);
      nodes.push(el("p", { class: "hint" },
        "已同意 " + Number(counts.approved || 0) + " · 已拒绝 " +
        Number(counts.declined || 0) + " · 未生效 " + Number(counts.failed || 0) +
        "（已处理记录保留 " + Number(d.keep_days || 0) + " 天；每次「从平台刷新」时顺带清理）"));
    }
    host.replaceChildren.apply(host, nodes);

    // 自动刷新：开关打开 + 间隔>0 才起步（0 = 只手动点，默认）
    joinPoll.seconds = Number(d.poll_seconds || 0);
    joinPoll.group_ref = groupRef;
    joinPoll.host = host;
    joinPoll.platform = platform || null;
    joinPoll.generation = generation;
    pauseJoinPoll();
    if (d.enabled && joinPoll.seconds > 0) resumeJoinPoll();
  }

  function joinRow(groupRef, row) {
    var tr = el("tr");
    var who = el("td");
    who.appendChild(el("strong", null, esc(row.username || "（平台未给昵称）")));
    var refLine = el("div", { class: "hint" });
    refLine.textContent = row.member_ref || "（平台未给成员标识）";
    who.appendChild(refLine);
    tr.appendChild(who);
    tr.appendChild(el("td", null, esc(fmtTime(row.apply_at))));
    tr.appendChild(el("td", null, esc(row.source_label || row.apply_source || "—")));
    tr.appendChild(el("td", null, row.risk_tips
      ? esc(row.risk_tips) : '<span class="muted">—</span>'));
    tr.appendChild(el("td", null, row.verify_text
      ? esc(row.verify_text) : '<span class="muted">—</span>'));
    var st = el("td", null, '<span class="tag">' +
      esc(row.status_label || row.status || "未知") + "</span>");
    tr.appendChild(st);

    var cell = el("td");
    if (!row.can_decide) {
      cell.innerHTML = '<span class="muted">—</span>';
      tr.appendChild(cell);
      return tr;
    }
    var okBtn = el("button", { class: "btn btn-sm btn-primary", type: "button" }, "同意");
    okBtn.addEventListener("click", function () {
      sendJoinDecision(groupRef, row, "approve", "", false, okBtn, cell, st);
    });
    var noBtn = el("button", { class: "btn btn-sm btn-danger", type: "button" }, "拒绝");
    noBtn.addEventListener("click", async function () {
      //: ⚠️ 不用 window.confirm：沙箱 iframe 缺 allow-modals，它**恒返回 false**。
      var reasonInput = el("input", { placeholder: "拒绝原因（可选；超过 64 字会被截断）" });
      var blackBox = el("input", { type: "checkbox" });
      var extra = el("div");
      extra.appendChild(el("p", { class: "modal-line" }, "拒绝原因（随平台请求提交，可留空；最多 64 字，超出会被截断）："));
      extra.appendChild(reasonInput);
      var blackLine = el("label", { class: "ui-check-card" });
      blackLine.appendChild(blackBox);
      blackLine.appendChild(el("span", null, "同时拉黑这个人（默认关闭）"));
      extra.appendChild(blackLine);
      var go = await confirmDialog({
        title: "拒绝「" + (row.username || row.member_ref || "这条申请") + "」的入群申请？",
        lines: ["拒绝后这条申请不能再批。要拉黑必须显式勾选。"],
        extra: extra, confirmText: "拒绝", cancelText: "取消"
      });
      if (!go) return;
      sendJoinDecision(groupRef, row, "decline", String(reasonInput.value || ""),
        !!blackBox.checked, noBtn, cell, st);
    });
    cell.appendChild(okBtn);
    cell.appendChild(noBtn);
    tr.appendChild(cell);
    return tr;
  }

  async function sendJoinDecision(groupRef, row, op, reason, blacklist, btn, cell, statusCell) {
    btn.disabled = true;
    try {
      var res = await call("apiPost", "join/decide", {
        group_ref: groupRef, row_id: Number(row.row_id || 0),
        op: op, reason: reason || "", blacklist: !!blacklist
      });
      if (!res.ok) {
        showRowResult(cell, btn, {
          ok: false, code: "request_failed", detail: res.message || "请求失败"
        });
        return;
      }
      var data = res.data || {};
      showRowResult(cell, btn, {
        ok: !!data.ok, code: data.code || "", detail: data.detail || "",
        hint: data.hint || ""
      });
      if (!data.ok) return;
      // 成功：状态就地改，按钮拿掉 —— 但**保留刚贴出来的结果**（.opresult 不删）。
      if (statusCell) {
        statusCell.innerHTML = '<span class="tag">' +
          esc(data.status_label || data.status || "已处理") + "</span>";
      }
      Array.prototype.forEach.call(cell.querySelectorAll("button"), function (b) {
        if (b.parentNode) b.parentNode.removeChild(b);
      });
    } finally { btn.disabled = false; }
  }

  async function renderOps(host) {
    if (activeView && activeView !== "ops") return;
    host.classList.add("ui-stack");
    var generation = navigationGeneration;
    var sequence = ++opsRenderSequence;
    stopJoinPoll();
    Array.prototype.forEach.call(host.querySelectorAll("button"), function (button) {
      button.disabled = true;
    });
    var want = opsState.group_ref;
    // 预填**提前读**（但**渲染成功后才置空**）—— 见本函数末尾的说明。
    var prefill = opsState.prefill;
    // 一键入口带来的群是**确定有效**的（它就来自那个群的一条真实记录），
    // 所以"回显为空"时不能因为"该群不在列表里"就把它清掉。
    var pinned = String((prefill && prefill.group_ref) || "") || "";
    var r = await call("apiGet", "ops/page", { group_ref: want });
    if (!currentRender("ops", generation) || sequence !== opsRenderSequence || r.cancelled) return;
    if (!r.ok) { host.replaceChildren(empty(r.message || "读取操作台失败")); return; }
    var d = r.data && typeof r.data === "object" && !Array.isArray(r.data) ? r.data : {};
    d.groups = Array.isArray(d.groups) ? d.groups.slice(0, 2000).filter(function (group) {
      return group && typeof group === "object" && !Array.isArray(group) &&
        typeof group.group_ref === "string" && group.group_ref.length > 0 && group.group_ref.length <= 256;
    }) : [];
    d.operations = Array.isArray(d.operations) ? d.operations.slice(0, 200).filter(function (op) {
      return op && typeof op === "object" && !Array.isArray(op) &&
        typeof op.op_id === "string" && op.op_id.length > 0 && op.op_id.length <= 128;
    }) : [];
    d.quotable = Array.isArray(d.quotable) ? d.quotable.filter(function (item) {
      return item && typeof item === "object" && !Array.isArray(item) && typeof item.quote_ref === "string";
    }) : [];
    d.mentionable = Array.isArray(d.mentionable) ? d.mentionable.filter(function (item) {
      return item && typeof item === "object" && !Array.isArray(item) && typeof item.ref === "string";
    }) : [];
    d.removable_members = Array.isArray(d.removable_members) ? d.removable_members.filter(function (item) {
      return item && typeof item === "object" && !Array.isArray(item) && typeof item.ref === "string";
    }) : [];

    // ⚠️ 服务端会清洗并回显 group_ref。若我们**传了值、它却回空**，
    //    说明参数没送达（GET 的参数在**查询串**里，不在 kwargs）或该群标识非法。
    //    早期这里直接 `opsState.group_ref = d.group_ref || ""` ⇒ 静默清空选择 ⇒
    //    用户看到的是**"选一个群就跳回未选择"**，完全猜不到原因。
    //    现在：本地选中的群确实在群列表里时，**保留选择并明确报警**，
    //    把一个"神秘的界面故障"变成一句能照着排查的提示。
    var echoed = d.group_ref || "";
    var lost = "";
    var known = (d.groups || []).some(function (g) { return g.group_ref === want; });
    if (echoed) {
      opsState.group_ref = echoed;
    } else if (want && (known || pinned === want)) {
      // `pinned`：从「引用回复」进来时，群是**已知有效**的 —— 即使它
      // 恰好不在这个下拉列表里（例如列表只列已绑定的群），也保留它。
      // 否则会出现"点了引用回复，群却丢了"，而提交时群为空必然失败。
      opsState.group_ref = want;
      if (!known) lost = want;
    } else {
      opsState.group_ref = "";
    }

    var actionContext = { group_ref: opsState.group_ref, generation: generation, sequence: sequence };
    var nodes = [];

    if (lost) {
      var warn = el("div", { class: "callout" });
      warn.style.borderColor = "var(--danger)";
      warn.innerHTML = "❌ <strong>选中的群没有送到后端</strong> —— " +
        "界面已保留你的选择，但这一页的数据读不到它。<br>" +
        '<span class="muted" style="font-size:12px">' +
        "这通常意味着请求参数没被后端读到（GET 的参数走查询串）。" +
        "请刷新页面重试；若持续如此，把这条提示连同插件日志一起反馈。" +
        "</span>";
      nodes.push(warn);
    }

    // ① 平台连接状态 —— 必须最先看到
    nodes.push(platformBanner(d.platform || {}));

    // ② 选群
    var contextHelp = "本页操作面向所选群。群资料、机器人权限和入群申请按当前群展示，执行结果显示在对应操作卡内。";
    if (typeof d.audit_notice === "string") contextHelp += "\n\n" + d.audit_notice.slice(0, 4000);
    var context = uiPanel("操作上下文", helpTip(contextHelp,
      "查看操作上下文说明"));
    context.body.classList.add("ui-stack");
    var pick = el("div", { class: "ui-filter-grid" });
    var sel = el("select");
    sel.appendChild(el("option", { value: "" }, "（先选一个群）"));
    (d.groups || []).forEach(function (g) {
      sel.appendChild(el("option", { value: g.group_ref },
        esc(refLabel(g.label, "（未命名）") + (g.name ? " · " + g.name : ""))));
    });
    sel.value = opsState.group_ref;
    sel.addEventListener("change", function () {
      opsState.group_ref = sel.value || "";
      renderOps(host);
    });
    pick.appendChild(uiField("选择群", sel));
    if (!(d.groups || []).length) {
      pick.appendChild(el("span", { class: "hint" },
        "还没有已绑定的群。"));
      pick.appendChild(viewButton("去群与绑定", "groups"));
    }
    context.body.appendChild(pick);

    // ③ 该群的状态（含"能否主动发言"）
    if (d.profile) context.body.appendChild(profileCard(d.profile));
    nodes.push(context.panel);

    // ③b 模型健康 —— 判定模型被停用了没有、还剩多久、怎么恢复。
    //     放在"操控机器人"之前：模型坏了是**比操作失败更要紧**的事
    //     （操作失败看得见，模型静默降级/未判定看不见）。
    if (d.model_health) nodes.push(modelHealthCard(d.model_health, host));

    // ③c 入群申请 —— 放在「操作卡片」**之前**：它是"今天要你动手的事"，
    //     比一堆操作按钮更该先被看到。总开关关 / 平台未连接时也照样显示
    //     （否则用户会以为"这块功能没了"）。
    if (opsState.group_ref) {
      nodes.push(joinPanel(opsState.group_ref, d.platform || null));
    } else {
      nodes.push(el("p", { class: "hint" },
        "选一个群之后，这里会显示该群的入群申请（同意 / 拒绝）。"));
    }

    // ④ 操作卡片，按分组
    //    预填（来自「原始记录」页的「引用回复」按钮）在**函数开头**已经取过了
    //    （`prefill`），这里直接用 —— ⚠️ **绝不能再来一次 `var prefill = …`**：
    //    `var` 是函数级作用域，重复声明=后者覆盖前者。本次我就在这里手滑写了一次，
    //    被静态检查 E 当场抓住（本项目第 N 次栽在"后定义者赢"上）。
    //    预填的消费时机见函数末尾（渲染成功后才置空）。
    var byGroup = Object.create(null);
    d.operations.forEach(function (op) {
      var name = typeof op.group === "string" && op.group ? op.group.slice(0, 128) : "其他操作";
      (byGroup[name] = byGroup[name] || []).push(op);
    });
    var categories = Array.isArray(d.op_groups) ? d.op_groups.filter(function (name, index, names) {
      return typeof name === "string" && !!byGroup[name] && names.indexOf(name) === index;
    }) : [];
    Object.keys(byGroup).forEach(function (name) {
      if (categories.indexOf(name) < 0) categories.push(name);
    });
    if (categories.length) {
      var workspace = uiPanel("群操作", helpTip(
        "先选择操作类别，再填写卡片内的参数。带风险标记的操作保留二次确认，批量执行可在各自卡片内展开。",
        "查看群操作使用说明"));
      workspace.body.classList.add("ui-stack");
      var categorySelect = el("select", { "aria-label": "操作类别" });
      var categorySections = [];
      var selectedCategory = categories.indexOf(opsState.category) >= 0 ? opsState.category : categories[0];
      categories.forEach(function (name) {
        if (prefill && byGroup[name].some(function (op) { return op.op_id === prefill.op_id; }))
          selectedCategory = name;
        categorySelect.appendChild(el("option", { value: name }, esc(name + "（" + byGroup[name].length + "）")));
        var section = el("div", { class: "ui-section-grid ops-card-grid" });
        byGroup[name].forEach(function (op) { section.appendChild(opCard(op, d, host, prefill, actionContext)); });
        categorySections.push({ name: name, node: section });
      });
      categorySelect.value = selectedCategory;
      function showCategory() {
        opsState.category = categorySelect.value;
        categorySections.forEach(function (section) { section.node.hidden = section.name !== opsState.category; });
      }
      categorySelect.addEventListener("change", showCategory);
      var categoryToolbar = el("div", { class: "ui-filter-grid" });
      categoryToolbar.appendChild(uiField("操作类别", categorySelect));
      workspace.body.appendChild(categoryToolbar);
      categorySections.forEach(function (section) { workspace.body.appendChild(section.node); });
      showCategory();
      nodes.push(workspace.panel);
    } else {
      nodes.push(el("div", { class: "ui-empty" }, "当前没有可用操作。"));
    }
    if (prefill) {
      // 预填页面上找不到对应的操作卡（比如那个操作被关掉了）—— 如实说一句，
      // 免得用户以为"点了按钮什么都没发生"。
      var missing = !(d.operations || []).some(function (op) {
        return op.op_id === prefill.op_id;
      });
      if (missing) {
        var prefillWarn = el("div", { class: "callout" });
        prefillWarn.style.borderColor = "var(--warn)";
        prefillWarn.innerHTML = "⚠️ 这条记录要用的操作（「" + esc(prefill.op_id) +
          "」）当前不可用，预填没有生效。";
        nodes.push(prefillWarn);
      }
    }

    // ⑤ 平台做不到的事 —— 如实列出，省得反复试
    if ((d.unavailable || []).length) {
      var unavailable = el("details", { class: "ops-compact-details" });
      unavailable.appendChild(el("summary", null,
        "平台不支持的功能（" + d.unavailable.length + " 项）"));
      var ul = el("div", { class: "card" });
      (d.unavailable || []).forEach(function (item) {
        ul.appendChild(el("div", { style: "margin-bottom:8px" },
          "<strong>" + esc(item.title) + "</strong><br>" +
          '<span class="muted" style="font-size:12px">' + esc(item.reason) +
          (item.workaround ? "<br>替代： " + esc(item.workaround) : "") + "</span>"));
      });
      var unavailableBody = el("div", { class: "ops-compact-body" });
      unavailableBody.appendChild(ul);
      unavailable.appendChild(unavailableBody);
      nodes.push(unavailable);
    }

    host.replaceChildren.apply(host, nodes);

    // 预填**在这里才消费掉**（而不是一进函数就置空）。
    // 两个理由：
    //   1. 渲染中途失败（例如某个卡片抛异常）时，预填**还在** ——
    //      用户再点一次按钮/切回来仍能生效，不必重新去原始记录找；
    //   2. 置空是为了"后续重渲染不要盖掉用户已经改过的输入"，
    //      而那只在**渲染成功之后**才有意义。
    if (prefill) opsState.prefill = null;
  }

  /* 「模型健康」卡片：哪个判定模型被暂时停用了、还剩多久、怎么手动恢复。
   *
   * 为什么放在操作台：模型降级是**静默**发生的（消息照常过，只是判定换了个
   * 模型、或者干脆没判定）。没有一块看得见的地方，用户只会在"为什么最近
   * 误判变多了"时才发现 —— 那是几天以后的事。
   *
   * 三条如实展示，缺一不可：
   *   1. 状态是**内存态**、重启归零（写在 notice 里，后端给的原文照印）；
   *   2. 只有被调用过的模型才出现（不是"它很健康"，是"还没用过它"）；
   *   3. 当前实际会用到的**顺序**（该群配置的 / 插件级默认）。
   */
  function modelHealthCard(h, host) {
    var details = el("details", { class: "model-health-details" });
    var summary = el("summary", { class: "model-health-summary" });
    var rows = Array.isArray(h.models) ? h.models : [];
    if (h.mode === "relay") {
      summary.appendChild(el("strong", null, "模型健康"));
      summary.appendChild(el("span", { class: "tag" }, "当前由中转站池接管"));
      details.appendChild(summary);
      var relayBox = el("div", { class: "card model-health-body" });
      relayBox.appendChild(el("p", { class: "hint fdesc" }, esc(h.message || "当前使用中转站模式。")));
      relayBox.appendChild(viewButton("前往模型调用管理", "relay"));
      details.appendChild(relayBox);
      return details;
    }
    var disabledCount = rows.filter(function (model) { return model.disabled; }).length;
    summary.appendChild(el("strong", null, "模型健康"));
    summary.appendChild(el("span", { class: "tag" },
      h.available
        ? (disabledCount ? disabledCount + " 个模型暂时停用" : "查看模型运行状态")
        : String(h.message || "暂无模型运行数据")));
    details.appendChild(summary);
    var box = el("div", { class: "card model-health-body" });
    var head = el("div", { class: "row" });
    head.appendChild(el("strong", null, "模型健康（自动降级）"));
    if (h.available) {
      head.appendChild(el("span", { class: "tag" },
        "连续失败 " + h.threshold + " 次停用 · 停用 "
        + Math.round((h.cooldown_seconds || 0) / 60) + " 分钟后自动恢复"));
      if (h.notify_interval_seconds > 0) {
        head.appendChild(el("span", { class: "tag" },
          "同类邮件 " + Math.round(h.notify_interval_seconds / 60) + " 分钟内合并一封"));
      } else {
        head.appendChild(el("span", { class: "tag tag-warn" },
          "邮件不合并（每次都发）"));
      }
    }
    box.appendChild(head);

    // 后端给的说明原样展示（与「群成员」页同做法：边界写在页面上）
    if (h.notice) box.appendChild(el("p", { class: "hint fdesc" }, esc(h.notice)));

    if (!h.available) {
      var off = el("p", { class: "hint" });
      off.innerHTML = "ⓘ " + esc(h.message || "当前没有可展示的模型状态。");
      box.appendChild(off);
      box.appendChild(chainBlock(h, host));
      details.appendChild(box);
      return details;
    }

    if (!rows.length) {
      box.appendChild(el("p", { class: "hint" }, esc(h.message || "暂无调用记录。")));
    } else {
      var table = el("table");
      table.innerHTML = "<thead><tr><th>模型</th><th>状态</th><th>连续失败</th>"
        + "<th>累计停用</th><th>累计调用</th><th>最近失败原因</th><th></th></tr></thead>";
      var tbody = el("tbody");
      rows.forEach(function (m) {
        var tr = el("tr");
        tr.appendChild(refCell(m.provider_id, "（无标识）"));
        var st = el("td", null, "");
        st.innerHTML = m.disabled
          ? '<span class="tag tag-warn">已停用 · 剩 ' + Math.round(m.disabled_remaining / 60)
            + " 分</span>"
          : '<span class="tag">可用</span>';
        tr.appendChild(st);
        tr.appendChild(el("td", null, esc(String(m.failures))));
        tr.appendChild(el("td", null, esc(String(m.trips))));
        tr.appendChild(el("td", null, esc(String(m.attempts))));
        // 原因显示**人话 + 原码**：人话方便读，原码方便与日志/邮件对照。
        // 映射由后端给（reason_labels），前端不硬编码 —— 否则三处必然漂移。
        var reasonText = m.last_reason
          ? (reasonLabel(h, m.last_reason) + "（" + m.last_reason + "）")
          : "—";
        var reasonCell = el("td", null, '<span class="muted">' + esc(reasonText) + "</span>");
        if (m.last_detail) reasonCell.title = "平台原话：" + String(m.last_detail);
        tr.appendChild(reasonCell);
        var act = el("td", null, "");
        var btn = el("button", { class: "btn btn-sm", type: "button" },
          m.disabled || m.failures ? "恢复这个" : "清零计数");
        btn.addEventListener("click", function () {
          recoverModels(host, String(m.provider_id || ""), btn);
        });
        act.appendChild(btn);
        tr.appendChild(act);
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      box.appendChild(table);

      var bar = el("div", { class: "row" });
      var all = el("button", { class: "btn btn-sm", type: "button" }, "全部恢复");
      all.addEventListener("click", function () { recoverModels(host, "", all); });
      bar.appendChild(all);
      bar.appendChild(el("span", { class: "hint" },
        "恢复只是把本地的失败计数清零、立刻允许再用它 —— 不需要二次确认"
        + "（最坏后果是它下次失败时多试一次）。"));
      box.appendChild(bar);
    }

    if (h.last_used || h.downgrades) {
      var used = el("p", { class: "hint" });
      used.innerHTML = "最近一次**成功**判定用的是：" +
        '<code class="copiable" title="点击复制完整标识">' + esc(h.last_used || "—") + "</code>"
        // 「降级次数」回答的是"我配的那些备用模型到底有没有被用上"——
        // 配了 6 层却一直是 0，说明首选一直很稳；一直涨则说明首选在坏。
        + "；本进程内已发生 <strong>" + Number(h.downgrades || 0) + "</strong> 次降级"
        + "（= 首选失败改用了后面的候选）。";
      box.appendChild(used);
    }

    box.appendChild(chainBlock(h, host));
    box.appendChild(poolBlock(h));
    details.appendChild(box);
    return details;
  }

  /* 模型告警的收件人解析链：四层，每层标出**配没配 / 用没用**。
   *
   * 为什么要逐层显示：只回一句"没有配置收件人"的话，运维得自己翻三处配置
   * 才知道卡在哪一层 —— 而这正是用户"从没收到过邮件"却查不出原因的原因。 */
  function judgeAlertBlock(d) {
    var box = el("div");
    var head = el("div", { class: "ui-toolbar" });
    head.appendChild(el("strong", null, "模型告警（超时 / 熔断）"));
    head.appendChild(helpTip(
      "收件人按专用收件人、全局收件人、各群收件人并集依次回退。可在设置的语义判定中配置专用收件人，模型告警开关独立于违规邮件总开关。",
      "查看模型告警收件人规则"));
    if (!d.enabled) {
      head.appendChild(el("span", { class: "tag tag-warn" }, "开关已关闭"));
    } else if (d.blocked_by === "none_configured") {
      head.appendChild(el("span", { class: "tag tag-danger" }, "没有收件人"));
    } else {
      head.appendChild(el("span", { class: "tag tag-ok" }, "已配置"));
    }
    box.appendChild(head);

    // 横幅只在"真有问题"时出现；开关关闭是用户的选择，不算问题、不红字
    if (d.enabled && d.blocked_by === "none_configured") {
      box.appendChild(el("div", { class: "banner" }, esc(d.detail || "")));
    } else {
      box.appendChild(el("p", { class: "hint" }, esc(d.detail || "")));
    }

    var table = el("table");
    table.innerHTML = "<thead><tr><th>回落层</th><th>收件人</th><th>状态</th></tr></thead>";
    var tbody = el("tbody");
    (d.chain || []).forEach(function (row) {
      var state = row.used
        ? '<span class="tag tag-ok">本次用它</span>'
        : (row.configured
          ? '<span class="tag">已配置（上一层已命中）</span>'
          : '<span class="muted">未配置</span>');
      tbody.appendChild(el("tr", null,
        "<td>" + esc(row.label || row.layer) + "</td>"
        + "<td>" + (row.values && row.values.length
          ? esc(row.values.join(", "))
          : '<span class="muted">—</span>') + "</td>"
        + "<td>" + state + "</td>"));
    });
    table.appendChild(tbody);
    var tableWrap = el("div", { class: "table-scroll" });
    tableWrap.appendChild(table);
    box.appendChild(tableWrap);
    return box;
  }

  /* 原因码 → 人话。映射来自**后端**（h.reason_labels），前端不硬编码：
     日志 / 邮件 / 面板三处各写一份映射必然漂移（"日志说限流、面板说不健康"）。 */
  function reasonLabel(h, code) {
    var table = (h && h.reason_labels) || {};
    return table[code] || String(code || "");
  }

  /* 并发池：每额度组的 槽位 / 在途 / 因满跳过 / 冷却剩余。
   *
   * 为什么必须显示「因满跳过次数」：它是"并发额度配小了"的唯一信号 ——
   * 没有它，用户只会看到"有时候没判定"，而看不出是额度不够。 */
  function poolBlock(h) {
    var p = (h && h.pool) || {};
    var box = el("div");
    /* 「我填了，但它没生效」必须**看得见** —— 这是本项目最怕的一类静默失效：
       用户写了 `Cheap/Key1=1`，而真实 provider id 是 `cheap/key1`（只是大小写不同），
       于是那个模型静默变成**不限流**，用户以为限住了、1302 照旧复发，
       而界面上**看不出任何异常**。所以下面几段提示放在最前面（不启用时也显示）——
       "配置写错了"与"还没启用"是两件事，前者更该先被看见。 */
    var unmatched = p.unmatched || [];
    var dropped = p.dropped || [];
    var conflicts = p.conflicts || [];
    if (unmatched.length) {
      box.appendChild(el("p", { class: "hint" },
        "⚠️ 有 " + unmatched.length + " 项并发额度**没匹配到任何模型**（provider id 区分大小写）："
        + unmatched.map(function (id) {
            return '<code class="copiable" title="点击复制完整标识">' + esc(id) + "</code>";
          }).join("、")
        + "<br>这些项当前**等于不限流** —— 到「设置 → 语义判定 → 模型并发额度」里，"
        + "从模型下拉框**直接复制**正确的大小写。"));
    }
    if (conflicts.length) {
      box.appendChild(el("p", { class: "hint" },
        "⚠️ 同一个额度组声明了不同的槽位数（运行期按最后一条生效，前面的被覆盖）："
        + "<br>" + conflicts.map(esc).join("<br>")));
    }
    if (dropped.length) {
      box.appendChild(el("p", { class: "hint" },
        "⚠️ 有 " + dropped.length + " 项并发额度**格式不对、已被跳过**（这些项等于不限流）："
        + "<br>" + dropped.map(function (d) {
            return '<code class="copiable">' + esc(d.item) + "</code> —— " + esc(d.reason);
          }).join("<br>")));
    }
    if (p.enabled && !p.providers_known
        && Object.keys(p.providers || {}).length) {
      /* 拿不到模型清单时**如实说没检查** —— 假装"全都匹配上了"比不提示更糟：
         它会让人停止怀疑（本项目已经栽过一次"像验证、其实什么都没验证"）。 */
      box.appendChild(el("p", { class: "hint" },
        "ℹ️ 这次**没能读取 AstrBot 的模型清单**，所以没有核对并发额度里的模型 id "
        + "是否都存在。请自行确认它们与「判定模型」下拉里的写法**完全一致**（区分大小写）。"));
    }
    if (!p.enabled) {
      box.appendChild(el("p", { class: "hint" },
        "多模型并发：**未启用**（顺序降级）。开启后不同消息可同时落在不同"
        + "模型 / 不同 key 上并行分担 —— 在「设置 → 语义判定 → 多模型并行分担」。"));
      return box;
    }
    box.appendChild(el("p", { class: "hint" },
      "多模型并发：**已启用**，全部满时最多等 " + (p.wait_ms || 0) + " 毫秒。"
      + "「在途」是此刻正在处理的请求数；「因满跳过」是额度不够被放弃的判定次数"
      + "（**不计失败、不会熔断模型**）。"));
    var groups = p.groups || [];
    if (!groups.length) {
      box.appendChild(el("p", { class: "hint" },
        "还没有任何额度记录（第一条群消息送审之后才会有）。"));
      return box;
    }
    var table = el("table");
    table.innerHTML = "<thead><tr><th>额度组</th><th>槽位</th><th>在途</th>"
      + "<th>因满跳过</th><th>限流冷却</th></tr></thead>";
    var tbody = el("tbody");
    groups.forEach(function (g) {
      var cooling = g.cooling
        ? '<span class="tag tag-warn">剩 ' + Math.round(g.cooldown_remaining) + " 秒</span>"
        : '<span class="tag">正常</span>';
      tbody.appendChild(el("tr", null,
        '<td><code class="copiable" title="点击复制完整标识">' + esc(g.group) + "</code></td>"
        + "<td>" + (g.unlimited ? '<span class="muted">不限</span>' : esc(String(g.slots))) + "</td>"
        + "<td>" + esc(String(g.in_flight)) + "</td>"
        + "<td>" + esc(String(g.skipped_full)) + "</td>"
        + "<td>" + cooling + "</td>"));
    });
    table.appendChild(tbody);
    box.appendChild(table);
    return box;
  }

  /* 降级顺序：该群配置的优先，没配就用插件级默认。两个都显示 ——
     否则用户会分不清"我配的那份到底生效了没有"。 */
  function chainBlock(h, host) {
    var wrap = el("div");
    var chain = h.chain || {};
    var own = (chain.group || []).length
      ? chain.group
      : (chain.plugin_default || []);
    var source = (chain.group || []).length
      ? "本群配置"
      : ((chain.plugin_default || []).length ? "插件级默认" : "");
    var p = el("p", { class: "hint" });
    if (!own.length) {
      p.innerHTML = "降级顺序：<strong>没有配置</strong> —— 只用「判定模型」一个，"
        + "它失败时这条消息按「未判定」处理（不处置，但会计数与告警）。"
        + "顺序在「群与绑定 → 该群 → 配置」里设置。";
    } else {
      p.innerHTML = "降级顺序（" + esc(source) + "，前面的没成功才用后面的）："
        + own.map(function (id) {
          return '<code class="copiable" title="点击复制完整标识">' + esc(id) + "</code>";
        }).join(" → ")
        + (opsState.group_ref ? "" : "（未选群，显示的是插件级默认）");
    }
    wrap.appendChild(p);
    return wrap;
  }

  async function recoverModels(host, providerId, btn) {
    // ⚠️ 绝不用 confirm()：面板沙箱没有 allow-modals，它恒返回 false。
    if (btn) btn.disabled = true;
    try {
      var r = await call("apiPost", "ops/recover", { provider_id: providerId });
      if (!r.ok) { banner(r.message || "恢复失败", "error"); return; }
      var d = r.data || {};
      if (!d.ok) { banner(d.detail || "恢复失败", "error"); return; }
      // 恢复成功后**重拉整页** —— 状态是服务端算的，本地推演会与它漂移
      await renderOps(host);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* 「引用回复」按钮 —— 把操作台那个表单**预填好并切过去**。
   *
   * 为什么要有它（用户 2026-10-05 报「粘贴上相应的 ID 之后，并没有引用那条消息」）：
   *
   *   1. **要引用一条消息，需要的是「可引用 ID」**（`REFIDX_…`，实测 135 个
   *      字符、含 `+` 与 `/`），**不是**撤回用的那个消息 ID（`ROBOT1.0_…`）。
   *      两者长得像、都在这一页，手工抄极容易拿错 —— 而拿错了平台**不报错**，
   *      只是照常把消息发出去、不显示引用。用户完全无从判断。
   *   2. 本项目已经因为"让用户搬运不可读长串"踩过两次（撤回的 message_id、
   *      模型 id），规矩是：**能一键完成就别让人抄**。
   *
   * 顺带把「被动回复」的凭据（事件 d.id）也带上 —— 但**只在 5 分钟内**：
   * 超窗的 msg_id 平台一定拒（304103 / 40034005），带上就是发一次注定失败的请求。
   * 超窗时如实说明"这次只能主动发送"，而不是让用户在失败里猜。
   */
  function quoteReplyBtn(row) {
    var btn = el("button", { class: "btn btn-sm", type: "button" }, "引用回复");
    if (!row.quote_ref) {
      // 老记录（v0.45.0 之前落盘的）没有这一列的值 —— 如实禁用，不假装能引用。
      btn.disabled = true;
      btn.title = "这条记录没有「可引用 ID」（v0.45.0 之前的留痕没有记下它）";
      return btn;
    }
    btn.title = "在操作台里引用这条消息（不必复制 ID）";
    btn.addEventListener("click", function () {
      var when = Number(row.message_ts || row.ts || 0);
      var age = when > 0 ? Math.max(0, Math.floor(Date.now() / 1000 - when)) : -1;
      // 平台：被动回复 5 分钟内有效。留 5 秒余量，免得刚过线时白发一次。
      //
      // ⚠️ 超窗时**不带**被动凭据，但不是"因此就不能引用"——见下面 note 的措辞：
      //    我们**不确定**平台是否要求引用必须配被动凭据（文档没说），
      //    所以不擅自禁用按钮，只如实说明"可能不生效 + 怎么试"。
      //    拿不准的事就不许"假装知道"。用户引用一条昨天的消息是完全合理的诉求。
      var passive = age >= 0 && age <= 295;
      opsState.group_ref = row.group_ref || "";
      opsState.prefill = {
        op_id: "send_message",
        //: 群也一并带上：renderOps 会据此**钉住**这个群
        //: （即使它不在下拉列表里也不清空 —— 它来自一条真实记录，一定有效）。
        group_ref: row.group_ref || "",
        quote_ref: row.quote_ref,
        reply_to: passive ? String(row.message_id || "") : "",
        note: passive
          ? "已填好「引用 ID」和「被动回复的消息 ID」（这条是 "
            + age + " 秒前的，仍在 5 分钟被动回复窗口内）—— 引用 + 被动回复都带上了。"
          : "已填好「引用 ID」。这条消息已过去 "
            + (age < 0 ? "（时间未知）" : age + " 秒")
            + "，超出 5 分钟被动回复窗口，所以没有带被动回复凭据（本次走主动发送，需要该群开启「允许主动发送」）。"
            + "引用由「引用 ID」决定、与 5 分钟窗口无关；若群里没显示引用，请把当时的结果反馈给我们。",
      };
      activate("ops");
    });
    return btn;
  }

  /* 平台连接状态横幅 —— 不可用时给出**可操作**的建议，而不是让人猜。 */
  function platformBanner(state) {    var box = el("div", { class: "callout" });
    if (state.ready) {
      box.innerHTML = "✅ <strong>平台连接已建立</strong> —— 下面的操作会真的执行。";
      return box;
    }
    box.style.borderColor = "var(--warn)";
    box.innerHTML = "⚠️ <strong>平台连接尚未建立</strong> —— 现在执行写操作一定会失败。" +
      "<div style='margin-top:4px'>原因：" + esc(state.reason || "") + "</div>" +
      (state.hint ? '<div class="muted" style="font-size:12px;margin-top:4px">' +
        esc(state.hint) + "</div>" : "");
    return box;
  }

  /* 群状态卡片 —— `recv_msg_setting` 是"机器人收不到消息"最常被问到的答案。 */
  function profileCard(p) {
    p = p && typeof p === "object" && !Array.isArray(p) ? p : {};
    var box = el("div", { class: "card group-profile-card" });
    var lines = [];
    if (p.info_ok === true) {
      var memberNum = (typeof p.member_num === "number" || typeof p.member_num === "string") &&
        p.member_num !== "" ? Number(p.member_num) : null;
      var memberNumText = Number.isSafeInteger(memberNum) && memberNum >= 0 && memberNum <= 1000000
        ? (memberNum ? "　人数 " + memberNum : "") : "";
      lines.push("群名：" + (typeof p.name === "string" && p.name ? esc(p.name.slice(0, 256)) : "（平台未给）") +
        memberNumText);
      if (typeof p.owner_openid === "string" && p.owner_openid) {
        lines.push("群主标识：<code class=\"copiable\" title=\"点击复制完整标识\">" +
          esc(p.owner_openid.slice(0, 128)) + "</code>");
      }
    } else {
      lines.push('<span class="muted">群资料（/info）未取到：' +
        esc(p.detail || p.code || "未知原因") + "</span>");
    }
    if (p.bot_state_ok === true) {
      lines.push("机器人在群内状态：可主动发言 = " +
        (p.allow_proactive_msg === true ? '<span style="color:var(--ok)">是</span>'
          : (p.allow_proactive_msg === false ? '<span style="color:var(--danger)">否（主动发消息会被拒）</span>'
            : '<span class="muted">未知</span>')) +
        (typeof p.member_role === "string" && p.member_role
          ? "　角色 " + esc(p.member_role.slice(0, 64)) : ""));
      if (p.recv_msg_hint) {
        var warn = p.recv_msg_setting === "only_mention";
        lines.push("接收设置：" + esc(p.recv_msg_setting) + " —— " +
          '<span style="color:' + (warn ? "var(--warn)" : "var(--muted)") + '">' +
          esc(p.recv_msg_hint) + "</span>");
      }
      var permissionLabels = {
        remove_member: "移除群成员",
        recall_others_message: "撤回他人消息",
        at_all_members: "全体成员"
      };
      var permissionValues = { remove_member: null, recall_others_message: null, at_all_members: null };
      var seenPermissions = Object.create(null);
      if (Array.isArray(p.admin_permissions) && p.admin_permissions.length <= 12) {
        p.admin_permissions.forEach(function (item) {
          if (!item || typeof item !== "object" || Array.isArray(item) ||
              typeof item.permission !== "string" ||
              !Object.prototype.hasOwnProperty.call(permissionLabels, item.permission)) return;
          permissionValues[item.permission] = seenPermissions[item.permission] ? null
            : (item.group_authorized === true ? true : (item.group_authorized === false ? false : null));
          seenPermissions[item.permission] = true;
        });
      }
      var permissionLines = Object.keys(permissionLabels).map(function (key) {
        var value = permissionValues[key];
        return permissionLabels[key] + " " +
          (value === true ? "群主已授权" : (value === false ? "群主未授权" : "状态未知"));
      }).filter(Boolean);
      if (permissionLines.length) {
        lines.push("群主授权给机器人的群内权限：" + esc(permissionLines.join("；")));
      }
    } else {
      lines.push('<span class="muted">机器人在群内状态（/bot_state）未取到：' +
        esc(p.detail || p.code || "未知原因") + "</span>");
    }
    box.innerHTML = lines.map(function (t) { return "<div>" + t + "</div>"; }).join("");
    return box;
  }

  /* 一个操作卡片：说明 + 平台限制 + 参数表单 + 执行 + 结果 + （可选）批量。 */
  function opCard(op, page, host, prefill, actionContext) {
    var box = el("div", { class: "opcard ui-panel risk-" + esc(op.risk) });
    var header = el("div", { class: "ui-panel-header" });
    header.appendChild(el("h4", { class: "ui-panel-title" },
      esc(op.title) + '　<span class="tag ' +
      (op.risk === "high" ? "tag-danger" : (op.risk === "medium" ? "tag-warn" : "tag-ok")) +
      '">' + esc(op.risk_label) + "</span>" +
      (op.batchable ? '　<span class="tag">可批量</span>' : "")));
    box.appendChild(header);
    var body = el("div", { class: "ui-panel-body ui-stack" });
    if (op.summary) body.appendChild(el("div", { class: "hint" }, esc(op.summary)));
    box.appendChild(body);

    if (Array.isArray(op.limits) && op.limits.length) {
      // 常驻简短前置条件和后果，参数用法及平台背景在问号帮助中查看。
      var ul = el("ul", { class: "oplimits" });
      op.limits.forEach(function (t) { ul.appendChild(el("li", null, esc(t))); });
      body.appendChild(ul);
    }
    if (Array.isArray(op.notes) && op.notes.length) {
      //: `notes` 是**背景说明**，默认收起 —— 与 limits 相反：它不拦人，
      //: 只是"为什么是这样"。收起不误事。（老后端不发 `notes`，用 `|| []` 兜。）
      var noteBox = el("details", { class: "opnotes help-tip" });
      noteBox.appendChild(el("summary", { "aria-label": "查看" + op.title + "说明", title: "操作说明" }, "?"));
      var nul = el("ul");
      nul.classList.add("help-tip-body");
      op.notes.forEach(function (t) { nul.appendChild(el("li", null, esc(t))); });
      noteBox.appendChild(nul);
      header.appendChild(noteBox);
    }

    var form = el("div", { class: "ui-form-stack" });
    body.appendChild(form);
    var inputs = Object.create(null);
    var strictConfirmInput = null;
    var strictConfirmHint = null;
    var sendPickerControls = [];
    //: 「引用哪条消息」的候选刷新器（见下面的 quote_ref 分支）。
    //: 发送成功后统一调一次，让"刚发出去的那条"立刻能被引用。
    var quoteRefreshers = [];

    //: ★ 「候选驱动的格子」（`quote_ref` / `mention_ref`）在**没有候选**时的正确表现（v0.58.0）。
    //:
    //: 2026-10-10 的真实事故：这两个格子原来写成
    //: ``if (sp.name === "quote_ref" && (page.quotable || []).length) { …下拉… }``
    //: —— 候选为空时**整段被跳过**，落到下面那个"纯文本框"分支。
    //: 而候选**只在选中群之后**才由后端下发（`webui_ops_view` 的 `if target:`）
    //: ⇒ 用户没选群时看到的是两个**普通文本框** ⇒ 连报两轮"你把下拉框改没了"，
    //: 我还因此去改代码、把界面真的改坏了一次。
    //: ⇒ 教训：**"看起来不存在" 与 "不存在" 是两件事**；界面不能靠"没有就什么都不画"
    //:   来表达状态，那等于把「还没选群」和「这个格子本来就没有」画成一个样子。
    //:
    //: 现在的规矩：**无论有没有候选，格子都在位**。没有候选时给一个**禁用的下拉 + 说明**，
    //: 让它**一眼就能看出"这里本来是个下拉、只是还不能用"**。
    //:
    //: ⚠️ 说明必须**分得清两种原因**（"还没选群" vs "选了群但该群还没有记录"）——
    //:   把两种根因说成一种正是本项目反复踩的坑（用户会往完全错的方向排查）。
    //:
    //: ★ 但**不能只画一个禁用下拉就当完事**：候选为空 ≠ "这一格不该有值"。
    //:   尤其「原始记录 → 引用回复」的一键入口会带一个**已知的** `quote_ref` 过来；
    //:   若这里没有可承载它的控件，那个带过来的值会被**静默丢掉**（提交时是空）——
    //:   我第一版就是这么写的，被 `panel_probe.js` 的"终点断言"当场抓住
    //:   （★ 这就是"读源码字符串的测试"永远发现不了的那类问题）。
    //:   ⇒ 占位里**必须保留手动填写兜底**，且把带入值填进去，`inputs[sp.name]` 指向它。
    function candidatePlaceholder(sp, sourceLabel, emptyText, manualLabel, field) {
      var why = opsState.group_ref
        ? emptyText                                // 选了群但该群还没有记录
        : "（请先在上方「选择群」里选一个群）";      // 还没选群 —— 两种原因必须分开说
      var sel = el("select");
      sendPickerControls.push(sel);
      sel.setAttribute("aria-label", sp.label + "候选");
      sel.setAttribute("disabled", "disabled");
      sel.appendChild(el("option", { value: "" }, esc(why)));

      var incoming = pf ? String(pf[sp.name] || "") : "";
      var manual = el("input", { type: "text" });
      manual.setAttribute("aria-label", sp.label + "手动填写");
      manual.setAttribute("placeholder",
        sp.name === "quote_ref" ? "粘贴完整消息 ID" : "输入完整成员标识");
      manual.hidden = true;
      if (sp.name === "member_ref" && op.op_id === "remove_member") {
        // 没有候选时仍允许严格的手动标识路径，输入框直接可见。
        manual.hidden = false;
        manual.setAttribute("placeholder", "可粘贴从原始记录复制的成员 openid");
        manual.addEventListener("input", updateStrictConfirmHint);
      }
      var toggle = el("button", { class: "btn btn-sm", type: "button" },
        (sp.name === "member_ref" && op.op_id === "remove_member")
          ? "收起手动填写" : manualLabel);
      toggle.addEventListener("click", function () {
        manual.hidden = !manual.hidden;
        toggle.textContent = manual.hidden ? manualLabel : "收起手动填写";
        if (!manual.hidden) manual.value = incoming;
      });

      var wrap = el("div", { class: "chain" });
      wrap.appendChild(sel);
      wrap.appendChild(toggle);
      wrap.appendChild(manual);
      //: ★ 带上来的值**照样落到文本框**（哪怕是空的），提交路径与有候选时完全一致。
      manual.value = incoming;
      inputs[sp.name] = manual;
      field.appendChild(wrap);
      field.appendChild(el("div", { class: "muted chainempty" },
        esc(opsState.group_ref
          ? "该群目前还没有可用于这里的记录，可手动填写。"
          : "选好群之后，可从「" + sourceLabel + "」下拉挑选。")));
      return;
    }
    // 预填**提前取用**：构建「引用」下拉时就要知道"要不要把带过来的值放进去"，
    // 否则会出现"下拉显示（不引用）、文本框里却有值"的自相矛盾画面。
    var pf = (prefill && prefill.op_id === op.op_id) ? prefill : null;
    (Array.isArray(op.params) ? op.params : []).forEach(function (sp) {
      if (!sp || typeof sp !== "object" || Array.isArray(sp) ||
          typeof sp.name !== "string" || !sp.name || sp.name.length > 128) return;
      var field = el("div", { class: "ui-field" });
      if (sp.kind === "long" || sp.name === "quote_ref" || sp.name === "mention_ref")
        field.classList.add("ui-field-wide");
      var fieldHeading = el("div", { class: "hint op-field-label ui-field-label" });
      fieldHeading.appendChild(el("span", null, esc(sp.label) +
        (sp.required ? "" : "（可留空）")));
      var specHint = String(sp.hint || "").trim();
      if (specHint) {
        fieldHeading.appendChild(helpTip(specHint, "查看" + sp.label + "填写说明"));
      }
      field.appendChild(fieldHeading);
      form.appendChild(field);

      // ★ 「引用哪条消息」用**下拉挑**，不是让人填那 135 个字符（v0.45.2）。
      //
      // 为什么必须这样：用户连报三次"没有引用"，最后一次的自证日志写着
      // `引用=无` —— **ID 根本没填进去**。上一版我加了「原始记录 → 引用回复」
      // 的一键入口，以为解决了；但**他没找到那个按钮**，而在操作台里手抄一个
      // 135 字符、含 `+` `/` 的 ID 是做不到的。
      // ⇒ **"再提供一个入口"不等于解决问题。要让这件事在他本来就在的页面里
      //    直接可完成。**
      if (sp.name === "quote_ref") {
        //: ⚠️ 候选为空**不是**"这个格子不存在"，而是"还没选群 / 该群还没有记录" ⇒ 出占位。
        if (!(page.quotable || []).length) {
          candidatePlaceholder(sp, "原始记录", "这个群里还没有可引用的记录", "手动填 ID", field);
          return;
        }
        var incoming = pf ? String(pf.quote_ref || "") : "";
        //: ★ 「点开就拉最新」：候选只在页面加载时取过一次，于是"刚发出去的那条"
        //:   得刷新页面才能被引用。下面在**打开下拉**（mousedown / focus）时重取一次。
        //:   ⇒ 它是**可变**的，不能用 `page.quotable` 那个常量快照。
        var liveList = (page.quotable || []).slice();
        //: 带过来的值不在候选里（例如那条已经超出候选窗口）——**照样列出来**，
        //: 否则它会在下拉里"凭空消失"，用户会以为没带上。
        var pinIncoming = !!(incoming && !liveList.some(function (it) {
          return it.quote_ref === incoming;
        }));

        var picker = el("select");
        sendPickerControls.push(picker);
        picker.setAttribute("aria-label", sp.label + "候选");
        var hintEl = el("div", { class: "muted chainempty" });
        // 先在内存里攒齐选项再一次性挂上（顺序可控，且不依赖 insertBefore）。
        function rebuild() {
          var opts = [{ value: "", label: "（不引用）" }];
          if (pinIncoming) {
            opts.push({ value: incoming, label: "（已带入）" + incoming.slice(0, 18) + "…" });
          }
          liveList.forEach(function (it) {
            opts.push({
              value: it.quote_ref,
              label: it.label + (it.passive_ok ? "　（可同时带被动回复凭据）" : "　（超出 5 分钟，仅引用、不带被动凭据）"),
            });
          });
          var keep = picker.value;
          picker.replaceChildren();
          opts.forEach(function (o) {
            picker.appendChild(el("option", { value: o.value }, esc(o.label)));
          });
          picker.value = keep;
          hintEl.textContent = "候选来自「原始记录」，最近 " + liveList.length + " 条。";
        }
        rebuild();
        picker.value = incoming;

        //: 打开下拉时重取一次最新候选。**失败不白屏**：保留原候选 + 一行提示。
        //: 那个路由可能还没注册好（返回「未找到该路由」）—— 那是**正常状态不是错误**，
        //: 不该弹红、更不该把已经能用的候选清掉。
        var fetching = false;
        async function fetchLatest() {
          if (fetching || !opsContextCurrent(actionContext) || !actionContext.group_ref) return;
          fetching = true;
          var prev = hintEl.textContent;
          hintEl.textContent = "正在获取最新消息…";
          var res = await call("apiGet", "ops/quotable", { group_ref: actionContext.group_ref });
          fetching = false;
          if (!opsContextCurrent(actionContext) || res.cancelled) return;
          var payload = (res && res.ok && res.data) || null;
          //: ⚠️ `ok:false`（群标识非法 / 读取失败）时后端仍会回一个**空** quotable ——
          //: 那种空**不能**当成"这个群确实没有候选"，否则一次失败就把已经能用的候选清光。
          var fresh = (payload && payload.ok !== false && Array.isArray(payload.quotable))
            ? payload.quotable
            : null;
          if (!fresh) {
            hintEl.textContent = prev + "（暂时取不到最新消息，已列出上次的候选）";
            return;
          }
          liveList = fresh.slice();
          pinIncoming = !!(incoming && !liveList.some(function (it) {
            return it.quote_ref === incoming;
          }));
          rebuild();
        }
        picker.addEventListener("mousedown", fetchLatest);
        picker.addEventListener("focus", fetchLatest);
        //: 发送成功后也刷一次 —— "刚发出去的那条"立刻能被引用。
        quoteRefreshers.push(fetchLatest);

        //: 手动输入兜底：候选里没有的（例如很久以前的）仍可粘贴。
        //: 做"下拉 + 文本框并存"而不是只做下拉，避免把能力做窄。
        var manual = el("input", { type: "text" });
        manual.setAttribute("aria-label", sp.label + "手动填写");
        manual.setAttribute("placeholder", "粘贴完整消息 ID");
        manual.hidden = true;
        var manualToggle = el("button", { class: "btn btn-sm", type: "button" },
          "手动填 ID");
        manualToggle.addEventListener("click", function () {
          manual.hidden = !manual.hidden;
          manualToggle.textContent = manual.hidden ? "手动填 ID" : "收起手动填写";
          if (!manual.hidden) manual.value = picker.value;
        });
        //: 挑中一条时**顺手**把被动回复凭据也填上（5 分钟内的才填）——
        //: 它只影响"算不算被动回复"，与引用是否显示无关（引用由 REFIDX 决定）。
        picker.addEventListener("change", function () {
          manual.value = picker.value;
          var hit = liveList.filter(function (it) {
            return it.quote_ref === picker.value;
          })[0];
          if (hit && inputs.reply_to) {
            inputs.reply_to.value = hit.passive_ok ? String(hit.message_id || "") : "";
          }
        });

        var rowBox = el("div", { class: "chain" });
        rowBox.appendChild(picker);
        var act = el("div", { class: "chainrow" });
        act.appendChild(manualToggle);
        rowBox.appendChild(act);
        rowBox.appendChild(manual);
        //: 「引用」这个字段的真实值以**文本框**为准（下拉只是帮它填），
        //: 这样"手动填"和"下拉挑"走**同一条提交路径**，不会有两套逻辑。
        manual.value = incoming;
        inputs[sp.name] = manual;
        field.appendChild(rowBox);
        field.appendChild(hintEl);
        return;
      }

      // ★ 候选下拉方便识别已见成员，手动输入可以填入不在本地名录中的 member_openid。
      if (sp.name === "mention_ref") {
        var mIncoming = pf ? String(pf.mention_ref || "") : "";
        var mIncomingRefs = mIncoming.split(/[\s,，;；]+/).filter(function (value) { return !!value; });
        var mPicker = el("select");
        mPicker.multiple = true;
        mPicker.size = Math.min(8, Math.max(3, (page.mentionable || []).length));
        sendPickerControls.push(mPicker);
        mPicker.setAttribute("aria-label", sp.label + "候选");
        var mentionCandidates = page.mentionable || [];
        mentionCandidates.forEach(function (it) {
          var role = (it.role === "owner") ? "群主"
                   : (it.role === "admin") ? "管理员" : "成员";
          var option = el("option", { value: it.ref });
          option.textContent = "@" + String(it.name || "（无昵称）") + "　（" + role
            + "，发言 " + Number(it.messages || 0) + " 次）";
          option.selected = mIncomingRefs.indexOf(it.ref) >= 0;
          mPicker.appendChild(option);
        });
        if (!mentionCandidates.length) {
          var emptyMentionOption = el("option", { value: "" });
          emptyMentionOption.disabled = true;
          emptyMentionOption.textContent = "本群暂无已见成员，可手动填写";
          mPicker.appendChild(emptyMentionOption);
        }

        var mManual = el("textarea", { rows: "3" });
        mManual.setAttribute("aria-label", sp.label + "手动填写");
        mManual.setAttribute("placeholder", "可填写多个成员 openid，一行一个或用逗号分隔");
        mManual.value = mIncomingRefs.filter(function (ref) {
          return !mentionCandidates.some(function (item) { return item.ref === ref; });
        }).join("\n");

        // 保持下拉选择和手动输入分开，用户可以取消某个下拉选择。
        // 提交时再合并、去重，发送成功后 value setter 同时清空两处。
        inputs[sp.name] = {};
        Object.defineProperty(inputs[sp.name], "value", {
          get: function () {
            var all = [];
            Array.prototype.forEach.call(mPicker.options, function (option) {
              if (option.selected && option.value && all.indexOf(option.value) < 0) {
                all.push(option.value);
              }
            });
            String(mManual.value || "").split(/[\s,，;；]+/).forEach(function (ref) {
              if (ref && all.indexOf(ref) < 0) all.push(ref);
            });
            return all.join("\n");
          },
          set: function (value) {
            mManual.value = String(value || "");
            Array.prototype.forEach.call(mPicker.options, function (option) {
              option.selected = false;
            });
          }
        });

        var mBox = el("div", { class: "chain" });
        mBox.appendChild(mPicker);
        mBox.appendChild(mManual);
        field.appendChild(mBox);
        field.appendChild(el("div", { class: "muted chainempty" },
          "可按住 Ctrl 或 Command 多选。下拉只包含本群已见成员，手动输入可填写未见成员。两处会在发送时合并去重。"));
        return;
      }

      // 「移除群成员」必须从可读的候选中选择，手动填写只作为平台标识兜底。
      // 候选来自机器人已经见过的发言成员，不把它伪装成全量群成员名单。
      if (sp.name === "member_ref" && op.op_id === "remove_member") {
        var removable = page.removable_members || [];
        if (!removable.length) {
          candidatePlaceholder(sp, "群成员", "这个群还没有可供选择的成员记录", "手动填成员标识", field);
          return;
        }
        var removeIncoming = pf ? String(pf.member_ref || "") : "";
        var removePicker = el("select");
        removePicker.setAttribute("aria-label", sp.label + "候选");
        removePicker.appendChild(el("option", { value: "" }, "（请选择要移除的成员）"));
        removable.forEach(function (it) {
          var role = (it.role === "owner") ? "群主"
                   : (it.role === "admin") ? "管理员" : "成员";
          var name = String(it.name || "（无昵称）");
          var removeOption = el("option", { value: it.ref });
          removeOption.textContent = name + "　（" + role + "，发言 "
            + Number(it.messages || 0) + " 次）";
          removePicker.appendChild(removeOption);
        });
        removePicker.value = removeIncoming;

        var removeManual = el("input", { type: "text" });
        removeManual.setAttribute("aria-label", sp.label + "手动填写");
        removeManual.setAttribute("placeholder", "可粘贴从原始记录复制的成员 openid");
        // 手动输入是正式入口，不隐藏。下拉只负责帮助识别人和填入标识。
        removeManual.hidden = false;
        removeManual.value = removeIncoming;
        var removeToggle = el("button", { class: "btn btn-sm", type: "button" }, "收起手动填写");
        removeToggle.addEventListener("click", function () {
          removeManual.hidden = !removeManual.hidden;
          removeToggle.textContent = removeManual.hidden ? "手动填成员标识" : "收起手动填写";
          if (!removeManual.hidden) removeManual.value = removePicker.value;
          updateStrictConfirmHint();
        });
        removePicker.addEventListener("change", function () {
          removeManual.value = removePicker.value;
          updateStrictConfirmHint();
        });
        removeManual.addEventListener("input", updateStrictConfirmHint);
        var removeBox = el("div", { class: "chain" });
        removeBox.appendChild(removePicker);
        var removeAct = el("div", { class: "chainrow" });
        removeAct.appendChild(removeToggle);
        removeBox.appendChild(removeAct);
        removeBox.appendChild(removeManual);
        inputs[sp.name] = removeManual;
        field.appendChild(removeBox);
        field.appendChild(el("div", { class: "muted chainempty" },
          "下拉候选来自本群最近发言成员。也可以在群内 @ 目标成员后，"
          + "到「原始记录」复制该成员标识，再粘贴到下面。实际操作使用成员 openid。"));
        return;
      }

      var ctl = el(sp.kind === "long" ? "textarea" : "input",
        sp.kind === "long" ? { rows: "3" } : { type: "text" });
      ctl.setAttribute("aria-label", String(sp.label || sp.name));
      if (sp.kind === "int") ctl.setAttribute("type", "number");
      if (specHint) ctl.setAttribute("placeholder", "填写" + String(sp.label || "内容"));
      if (sp.default !== undefined && sp.default !== null) ctl.value = String(sp.default);
      inputs[sp.name] = ctl;
      field.appendChild(ctl);
    });

    if (op.confirm_mode === "target") {
      var confirmField = el("div", { class: "ui-field ui-field-wide" });
      var confirmHeading = el("div", { class: "hint op-field-label ui-field-label" });
      confirmHeading.appendChild(el("span", null, "严格确认"));
      confirmHeading.appendChild(helpTip(
        "必须完整输入页面显示的确认短语，后端会按当前群和成员重新核对。",
        "查看严格确认说明"));
      confirmField.appendChild(confirmHeading);
      strictConfirmHint = el("div", { class: "muted chainempty" });
      confirmField.appendChild(strictConfirmHint);
      strictConfirmInput = el("input", { type: "text" });
      strictConfirmInput.setAttribute("aria-label", "严格确认短语");
      strictConfirmInput.setAttribute("autocomplete", "off");
      strictConfirmInput.placeholder = "完整输入上方确认短语";
      confirmField.appendChild(strictConfirmInput);
      form.appendChild(confirmField);
    }

    function expectedStrictConfirm() {
      return "确认移除群成员：" + String(actionContext.group_ref || "") + "：" +
        String(inputs.member_ref ? inputs.member_ref.value || "" : "").trim();
    }
    function updateStrictConfirmHint() {
      if (!strictConfirmHint) return;
      var member = String(inputs.member_ref ? inputs.member_ref.value || "" : "").trim();
      if (!member) {
        strictConfirmHint.textContent = "请先选择成员，页面会显示需要输入的确认短语。";
        return;
      }
      var hit = (page.removable_members || []).filter(function (it) {
        return it && String(it.ref || "") === member;
      })[0];
      var readable = hit ? String(hit.name || "（无昵称）") : "手动填写的成员";
      strictConfirmHint.textContent = "即将移除「" + readable + "」。请完整输入：" +
        expectedStrictConfirm();
    }
    updateStrictConfirmHint();

    // 从「原始记录」页的「引用回复」按钮带过来的预填（见 quoteReplyBtn）。
    var applied = null;
    if (prefill && prefill.op_id === op.op_id) {
      applied = [];
      ["quote_ref", "reply_to"].forEach(function (k) {
        if (prefill[k] && inputs[k]) { inputs[k].value = String(prefill[k]); applied.push(k); }
      });
      // ⚠️ `focus()` 是**装饰性**的，绝不能让它有能力毁掉整块界面。
      //    真实浏览器里它当然存在；但它（以及任何"顺手加的一步"）一旦抛异常，
      //    异常会一路冒到 activate() 的 catch ⇒ **整个操作台被替换成一句
      //    「渲染失败」** —— 用户什么也点不了（本项目纪律：单块失败不许整页白屏）。
      //    2026-10-05 运行时探针就是靠这一步发现操作台一个输入框都没渲染出来。
      //    凡是"渲染路径上的非必要步骤"，都要问一句"它失败了会怎样"。
      if (applied.length && inputs.text && typeof inputs.text.focus === "function") {
        try { inputs.text.focus(); } catch (e) { /* 聚焦失败不影响填写与提交 */ }
      }
    }
    if (applied) {
      var tip = el("div", { class: "callout" });
      tip.style.borderColor = "var(--accent)";
      tip.innerHTML = "↳ <strong>已从上一条记录带入</strong>：" +
        esc((prefill.note || "")) +
        '<div class="muted" style="font-size:12px">填好内容后点「执行」即可。</div>';
      body.appendChild(tip);
    }

    var out = el("div", { class: "ui-panel-body ui-stack", role: "status", "aria-live": "polite" });
    out.hidden = true;
    var actionLabels = {
      send_message: "发送消息", send_markdown: "发送 Markdown", recall_message: "撤回消息",
      mute_member: "应用禁言设置", remove_member: "移除群成员", mute_state: "查询禁言", group_profile: "查询群状态"
    };
    var runLabel = Object.prototype.hasOwnProperty.call(actionLabels, op.op_id) ? actionLabels[op.op_id] : "执行操作";
    var runBtn = el("button", {
      class: "btn " + (op.need_confirm ? "btn-danger" : "btn-primary"),
      type: "button", "data-op-run": op.op_id
    }, runLabel);
    var bar = el("div", { class: "ui-panel-footer ui-actions" });
    bar.appendChild(runBtn);
    box.appendChild(bar);
    box.appendChild(out);

    runBtn.addEventListener("click", async function () {
      if (runBtn.disabled || !opsContextCurrent(actionContext)) return;
      var params = {};
      Object.keys(inputs).forEach(function (k) { params[k] = inputs[k].value; });
      if (op.confirm_mode === "target") {
        var expected = expectedStrictConfirm();
        if (!strictConfirmInput || String(strictConfirmInput.value || "").trim() !== expected) {
          out.hidden = false;
          out.replaceChildren(el("div", { class: "opresult bad" },
            "❌ 严格确认未通过，请完整输入：" + expected));
          return;
        }
      }
      // 高风险操作两步确认（⚠️ 后端也校验同一个值 —— 这里只是少误点）
      if (op.need_confirm && !armed(runBtn, "确认" + runLabel + "？再点一次", runLabel)) return;
      runBtn.disabled = true;
      out.hidden = false;
      out.replaceChildren(el("div", { class: "ui-status-strip" }, "正在执行…"));
      try {
        var res = await call("apiPost", "ops/run", {
          op_id: op.op_id, group_ref: actionContext.group_ref,
          params: params, confirm: "yes",
          confirm_text: strictConfirmInput ? String(strictConfirmInput.value || "").trim() : ""
        });
        if (!opsContextCurrent(actionContext)) return;
        paintOpResult(out, res, op.op_id);
        var isMessageSend = op.op_id === "send_message" || op.op_id === "send_markdown";
        if (isMessageSend && res.ok && res.data && res.data.ok) {
          ["text", "quote_ref", "mention_ref", "reply_to"].forEach(function (key) {
            if (inputs[key]) inputs[key].value = "";
          });
          sendPickerControls.forEach(function (picker) {
            if (picker && picker.multiple) {
              Array.prototype.forEach.call(picker.options, function (option) {
                option.selected = false;
              });
            } else if (picker) {
              picker.value = "";
            }
          });
        } else if (op.op_id === "remove_member" && res.ok && res.data && res.data.ok) {
          if (inputs.member_ref) inputs.member_ref.value = "";
          if (strictConfirmInput) strictConfirmInput.value = "";
          updateStrictConfirmHint();
        } else if (isMessageSend && res.ok && res.data && res.data.ok === false) {
          out.appendChild(el("div", { class: "hint" },
            "发送失败，正文、引用和凭据已保留。"));
        } else if (isMessageSend) {
          out.appendChild(el("div", { class: "hint" },
            "发送结果未确认，正文、引用和凭据已保留。若群里已经收到消息，请先核对后再重试。"));
        }
        //: 发成功之后刷新「引用」候选 —— 刚发出去的那条立刻能被引用
        //: （候选的刷新在 quote_ref 分支里注册；失败也不影响这次结果展示）。
        if (res.ok && res.data && res.data.ok) {
          quoteRefreshers.forEach(function (fn) {
            try { fn(); } catch (e) { /* 刷新失败不影响"发送成功"这个事实 */ }
          });
        }
      } finally { runBtn.disabled = !opsContextCurrent(actionContext); }
    });

    if (op.batchable && (page.groups || []).length > 1) {
      box.appendChild(batchPanel(op, page, inputs, actionContext));
    }
    return box;
  }

  /* 批量：勾选多个群，逐个执行并**逐个如实回报**（不汇总成一句"完成"）。 */
  function batchPanel(op, page, inputs, actionContext) {
    var wrap = el("div", { class: "opbatch ui-panel-footer ui-stack" });
    var toggle = el("button", { class: "btn btn-sm", type: "button" },
      "批量对多个群执行…");
    toggle.setAttribute("aria-expanded", "false");
    var area = el("div", { class: "ui-stack" });
    area.hidden = true;
    var boxes = Object.create(null);
    var choices = el("div", { class: "ui-choice-list", role: "group", "aria-label": "批量执行目标群" });
    (page.groups || []).forEach(function (g) {
      var cb = el("input", { type: "checkbox" });
      cb.value = g.group_ref;
      boxes[g.group_ref] = cb;
      var lab = el("label");
      lab.appendChild(cb);
      lab.appendChild(el("span", null, " " + esc(refLabel(g.label, "（未命名）"))));
      choices.appendChild(lab);
    });
    var hint = el("div", { class: "hint" },
      "每次最多 " + esc(page.batch_max || 20) + " 个群，执行后逐群显示结果。");
    var goBtn = el("button", { class: "btn btn-primary", type: "button" }, "批量执行");
    var out = el("div", { class: "ui-stack", role: "status", "aria-live": "polite" });
    var bar = el("div", { class: "ui-actions" });
    bar.appendChild(goBtn);
    bar.appendChild(helpTip("批量执行复用本卡片已填写的参数。插件会在各群之间等待以遵守平台限频，结果逐群反馈。", "查看批量执行规则"));
    area.appendChild(hint);
    area.appendChild(choices);
    area.appendChild(bar);
    area.appendChild(out);
    toggle.addEventListener("click", function () {
      area.hidden = !area.hidden;
      toggle.setAttribute("aria-expanded", String(!area.hidden));
      toggle.textContent = area.hidden ? "批量对多个群执行…" : "收起批量选择";
    });

    goBtn.addEventListener("click", async function () {
      if (goBtn.disabled || !opsContextCurrent(actionContext)) return;
      var refs = Object.keys(boxes).filter(function (k) { return boxes[k].checked; });
      if (!refs.length) { paintOpResult(out, { ok: false, detail: "先勾选至少一个群" }); return; }
      if (op.need_confirm && !armed(goBtn, "真的对 " + refs.length + " 个群执行？再点一次",
        "批量执行")) return;
      goBtn.disabled = true;
      try {
        // 批量不需要上面那些参数输入框的值 —— 但它们同属一张卡片，
        // 所以这里把卡片里已填的参数一起带上（例如发消息的正文）。
        var params = {};
        Object.keys(inputs || {}).forEach(function (k) { params[k] = inputs[k].value; });
        var res = await call("apiPost", "ops/run", {
          op_id: op.op_id, group_refs: refs, confirm: "yes", params: params
        });
        if (!opsContextCurrent(actionContext)) return;
        paintBatchResult(out, res, page);
      } finally { goBtn.disabled = !opsContextCurrent(actionContext); }
    });

    wrap.appendChild(toggle);
    wrap.appendChild(area);
    return wrap;
  }


  /* 「查询群禁言状态」的**成员明细**渲染器（按 op_id 分派，见下方 OP_EXTRAS）。
   *
   * 背景：后端 `query_mute_state` 一直把成员明细放在结果的 **`members`** 字段里 ——
   * ⚠️ 注意它的**位置**：`webui_ops_platform.result(..., extra=...)` 会把 extra
   *    **摊平到结果体顶层**（`body.update(extra)`），所以前端拿到的是 `data.members`
   *    / `data.global_mode`，**不是** `data.extra`。此前前端只读 `detail`，
   *    于是界面上只有"当前有 N 人被禁言"、看不到是哪些人。
   *
   * 纪律：
   *   - 空列表**不画空表格**（后端 detail 已经说了"当前没有人被禁言"）；
   *   - **不** `JSON.stringify`，一律按字段渲染成人话；
   *   - 标识**完整显示 + 可复制**（与面板其它地方同口径）；
   *   - 字段缺失给可读占位，绝不出现 `undefined` / `NaN` / `Invalid Date`。 */
  function renderMuteStateExtra(data) {
    var d = data || {};
    var members = Array.isArray(d.members) ? d.members : [];
    var mode = String(d.global_mode || "");
    var modeHint = String(d.global_mode_hint || "");
    //: 没有任何可说的 ⇒ 不画（避免一个空的明细区）
    if (!members.length && !mode && !modeHint) return null;

    var box = el("div", { class: "opdetail" });
    if (mode || modeHint) {
      box.appendChild(el("div", { class: "muted" },
        "全员禁言模式：" + esc(modeHint || mode)));
    }
    if (members.length) {
      var table = el("table");
      table.appendChild(el("thead", null,
        "<tr><th>成员</th><th>标识</th><th>到期时间</th></tr>"));
      var tb = el("tbody");
      members.forEach(function (m) {
        var member = m || {};
        var name = String(member.name || "").trim();
        var exp = fmtExpireAt(member.expire_at);

        var nameCell = el("td");
        if (name) nameCell.textContent = name;
        else nameCell.appendChild(el("span", { class: "muted" },
          "（平台未提供昵称）"));

        var refTd = refCell(String(member.member_ref || "").trim(),
          "（平台未提供标识）");
        refTd.className = "refcell";

        var expCell = el("td");
        expCell.textContent = exp.text;
        if (exp.hint) expCell.appendChild(
          el("span", { class: "muted" }, " " + exp.hint));

        var tr = el("tr");
        tr.appendChild(nameCell);
        tr.appendChild(refTd);
        tr.appendChild(expCell);
        tb.appendChild(tr);
      });
      table.appendChild(tb);
      box.appendChild(table);
      box.appendChild(el("div", { class: "muted", style: "margin-top:4px" },
        "「到期时间」显示的是平台返回的原始值（本机未实测其确切格式），"
        + "括号里是尽力解读后的本地时间。"));
    }
    return box;
  }

  /* op_id → 明细渲染器。**新增一个 op 的明细 = 在这里加一条**，
     而不是在 paintOpResult 里再加一个 `if`（那是"改一处判断"的老路）。 */
  var OP_EXTRAS = {
    mute_state: renderMuteStateExtra
  };

  /* 结果渲染 —— **原样展示平台给的 code 与 detail**，不美化失败。 */
  function paintOpResult(host, res, op_id) {
    var data = (res && res.data) || res || {};
    var ok = !!data.ok;
    var box = el("div", { class: "opresult " + (ok ? "ok" : "bad") });
    var lines = [];
    lines.push((ok ? "✅ " : "❌ ") + esc(data.detail || data.message || (ok ? "执行成功" : "执行失败")));
    if (!ok) {
      if (data.code) lines.push("结果码：" + esc(data.code));
      if (data.hint) lines.push("说明：" + esc(data.hint));
      if (data.platform_hint) lines.push("怎么办：" + esc(data.platform_hint));
    }
    if (data.mode) lines.push("方式：" + esc(data.mode));
    if (data.mention_count) lines.push("提及成员：" + esc(data.mention_count) + " 人");
    if (data.chars !== undefined) lines.push("长度：" + esc(data.chars) + " 字");
    // ★ 「本次到底带没带引用」——**成功时也要显示**（2026-10-05 用户第三次反馈）。
    //   在此之前 note 只在失败分支里出现过（那一支显示的是 hint），
    //   于是"什么都没填 → 结果只说成功" ⇒ 用户以为引用成功了。
    //   凡是"用户会据以判断成败"的信息，都不能只挂在失败路径上。
    if (data.note) lines.push(esc(String(data.note)));
    if (data.verdict) {
      var v = data.verdict;
      lines.push("判定：" + (v.violation ? "违规" : "未违规") +
        (v.severity !== undefined ? "　严重度 " + esc(v.severity) : "") +
        (v.category ? "　类别 " + esc(v.category) : ""));
      if (v.reason) lines.push("理由：" + esc(v.reason));
      if (data.judged === false) {
        lines.push("⚠️ 本次**没有真的调用大模型** —— 这个结论不代表内容合规。");
      }
      if (data.llm_note) lines.push(esc(data.llm_note));
    }
    if (data.platform_hint && ok) lines.push(esc(data.platform_hint));
    box.innerHTML = lines.join("<br>");
    // ★ 按 op_id 分派的**明细**渲染（见 OP_EXTRAS）。
    //   ⚠️ 每个 op 的附加字段含义完全不同，一律渲染会把结果框变成一坨陌生 JSON
    //   （本项目已有一处 `JSON.stringify(extra)` 的坏例子，别学它）——
    //   所以只渲染**登记过**的那些；新增一个 op 的明细 = 在 OP_EXTRAS 里加一条。
    var extraFn = OP_EXTRAS[String(op_id || "")];
    if (extraFn) {
      var detail = extraFn(data);
      if (detail) box.appendChild(detail);
    }
    host.replaceChildren(box);
  }

  /* 批量结果：逐群一行，成功/失败都列出来。 */
  function paintBatchResult(host, res, page) {
    var data = (res && res.data) || res || {};
    if (!Array.isArray(data.results)) { paintOpResult(host, res); return; }
    var head = el("div", { class: "ui-status-strip" },
      "共 " + esc(data.total) + " 个群，成功 " + esc(data.ok_count) + "，失败 " + esc(data.fail_count));
    var list = el("div", { class: "ui-stack" });
    data.results.forEach(function (item) {
      if (!item || typeof item !== "object" || Array.isArray(item)) return;
      var groupRef = typeof item.group_ref === "string" && item.group_ref.length <= 256 ? item.group_ref : "";
      var group = (Array.isArray(page.groups) ? page.groups : []).filter(function (entry) {
        return entry && typeof entry === "object" && entry.group_ref === groupRef;
      })[0];
      var name = group ? (group.label || group.group_ref) : (groupRef || "目标群未知");
      list.appendChild(el("div", {
        class: "opresult " + (item.ok ? "ok" : "bad"),
        style: "margin-top:4px"
      }, (item.ok ? "✅ " : "❌ ") + esc(name) + "　" +
        esc(item.detail || (item.ok ? "成功" : (item.code || "失败")))));
    });
    host.replaceChildren(head);
    host.appendChild(list);
  }

  var adminAuditState = {
    initialized: false, since: "", until: "", group_ref: "", source: "",
    action_key: "", actor_ref: "", status: "", snapshot_id: null,
    before_ts: null, before_id: null, summary: null
  };
  var adminAuditSequence = 0;

  function setAuditGroupOptions(select, rows, selected) {
    var options = Array.isArray(rows) ? rows : [];
    select.replaceChildren(el("option", { value: "" }, "全部群"));
    var seen = Object.create(null);
    options.forEach(function (item) {
      if (!item || typeof item.group_ref !== "string" || !item.group_ref ||
          item.group_ref.length > 512 || seen[item.group_ref]) return;
      seen[item.group_ref] = true;
      var label = String(item.label || "").trim();
      var name = String(item.name || "").trim();
      var readable = [];
      if (label) readable.push(label);
      if (name && name !== label) readable.push(name);
      var optionText = readable.length
        ? readable.join(" / ") + " · " + item.group_ref
        : item.group_ref;
      var option = el("option", { value: item.group_ref });
      option.textContent = optionText;
      option.title = item.group_ref;
      select.appendChild(option);
    });
    if (selected && !seen[selected]) {
      var selectedOption = el("option", { value: selected });
      selectedOption.textContent = selected + "（当前筛选）";
      select.appendChild(selectedOption);
    }
    select.value = selected || "";
  }

  function dateInputValue(date) {
    var year = date.getFullYear();
    var month = String(date.getMonth() + 1).padStart(2, "0");
    var day = String(date.getDate()).padStart(2, "0");
    return year + "-" + month + "-" + day;
  }

  async function renderAdminAudit(host) {
    if (activeView && activeView !== "admin-audit") return;
    host.classList.add("ui-stack");
    var sequence = ++adminAuditSequence;
    var generation = navigationGeneration;
    if (!adminAuditState.initialized) {
      var now = new Date();
      adminAuditState.until = dateInputValue(now);
      adminAuditState.since = dateInputValue(new Date(now.getTime() - 29 * 86400000));
      adminAuditState.initialized = true;
    }

    var filterPanel = uiPanel("筛选审计记录");
    var form = el("div", { class: "ui-filter-grid admin-audit-filters" });
    var sinceInput = el("input", { type: "date" });
    sinceInput.value = adminAuditState.since;
    var untilInput = el("input", { type: "date" });
    untilInput.value = adminAuditState.until;
    var groupSearch = el("input", { type: "search", maxlength: "512", placeholder: "搜索历史群标识前缀" });
    var groupInput = el("select");
    groupInput.setAttribute("aria-label", "从审计历史中选择群");
    var groupPicker = el("div", { class: "admin-audit-group-filter" });
    groupPicker.appendChild(groupSearch);
    groupPicker.appendChild(groupInput);
    var groupHint = el("div", { class: "ui-muted" },
      "优先显示群备注，其次显示平台群名，并附完整标识。已移除绑定但仍有审计记录的群也可选。");
    var sourceSelect = el("select");
    sourceSelect.appendChild(el("option", { value: "" }, "全部来源"));
    sourceSelect.appendChild(el("option", { value: "group_command" }, "群内命令"));
    sourceSelect.appendChild(el("option", { value: "console_operation" }, "控制台操作"));
    sourceSelect.value = adminAuditState.source;
    var actionInput = el("input", { type: "text", maxlength: "120", placeholder: "精确命令名或操作 ID" });
    actionInput.value = adminAuditState.action_key;
    var actorInput = el("input", { type: "text", maxlength: "512", placeholder: "群内操作者标识" });
    actorInput.value = adminAuditState.actor_ref;
    var statusSelect = el("select");
    [["", "全部结果"], ["completed", "成功或已返回"], ["failed", "失败"],
      ["denied", "拒绝"], ["timeout", "超时"], ["skipped", "跳过"],
      ["started", "处理中"], ["interrupted", "中断"]].forEach(function (entry) {
      statusSelect.appendChild(el("option", { value: entry[0] }, entry[1]));
    });
    statusSelect.value = adminAuditState.status;
    var sinceField = uiField("开始日期", sinceInput); sinceField.classList.add("ui-span-3");
    var untilField = uiField("结束日期", untilInput); untilField.classList.add("ui-span-3");
    var groupField = uiField("群标识", groupPicker); groupField.classList.add("ui-span-6");
    groupField.appendChild(groupHint);
    var sourceField = uiField("来源", sourceSelect); sourceField.classList.add("ui-span-3");
    var actionField = uiField("命令或操作", actionInput); actionField.classList.add("ui-span-3");
    var actorField = uiField("操作者标识", actorInput); actorField.classList.add("ui-span-3");
    var statusField = uiField("结果", statusSelect); statusField.classList.add("ui-span-3");
    form.appendChild(sinceField);
    form.appendChild(untilField);
    form.appendChild(sourceField);
    form.appendChild(statusField);
    form.appendChild(groupField);
    form.appendChild(actionField);
    form.appendChild(actorField);
    var actions = el("div", { class: "ui-actions admin-audit-filter-actions" });
    var searchBtn = el("button", { class: "btn btn-primary", type: "button" }, "查询");
    var resetBtn = el("button", { class: "btn", type: "button" }, "重置筛选");
    actions.appendChild(searchBtn);
    actions.appendChild(resetBtn);
    filterPanel.body.appendChild(form);
    filterPanel.body.appendChild(actions);

    var groupLookupSequence = 0;
    var groupLookupTimer = 0;
    async function loadGroupOptions(prefix) {
      var lookup = ++groupLookupSequence;
      if (!currentRender("admin-audit", generation)) return;
      groupHint.textContent = prefix ? "正在搜索历史群…" : "正在读取有审计记录的群…";
      var groupResponse = await call("apiGet", "admin-audit/groups", {
        prefix: prefix, include_group_ref: adminAuditState.group_ref, limit: 100
      });
      if (lookup !== groupLookupSequence || !currentRender("admin-audit", generation)) return;
      if (!groupResponse.ok || !groupResponse.data || !Array.isArray(groupResponse.data.groups)) {
        groupHint.textContent = "历史群候选读取失败，可重新输入群标识开头搜索。";
        return;
      }
      setAuditGroupOptions(groupInput, groupResponse.data.groups, adminAuditState.group_ref);
      groupHint.textContent = groupResponse.data.groups.length
        ? "群备注优先，其次为平台群名；已移除绑定但仍有审计记录的群也可选。"
        : (prefix ? "没有找到此前有审计记录的群。" : "暂无群命令或控制台操作记录。输入群标识开头可搜索历史记录。");
    }
    groupSearch.addEventListener("input", function () {
      if (groupLookupTimer) clearTimeout(groupLookupTimer);
      groupLookupTimer = setTimeout(function () {
        loadGroupOptions(groupSearch.value.trim()).catch(function () {
          groupHint.textContent = "历史群候选读取失败，可重新输入群标识开头搜索。";
        });
      }, 250);
    });
    loadGroupOptions("").catch(function () {
      groupHint.textContent = "历史群候选读取失败，可重新输入群标识开头搜索。";
    });

    var loading = empty("正在读取使用审计…");
    host.replaceChildren(filterPanel.panel, loading);
    var query = {
      since: adminAuditState.since, until: adminAuditState.until,
      group_ref: adminAuditState.group_ref, source: adminAuditState.source,
      action_key: adminAuditState.action_key, actor_ref: adminAuditState.actor_ref,
      status: adminAuditState.status, limit: 50,
      snapshot_id: adminAuditState.snapshot_id || "",
      before_ts: adminAuditState.before_ts || "",
      before_id: adminAuditState.before_id || "",
      include_summary: adminAuditState.summary ? "0" : "1"
    };
    function resetAndRender() {
      adminAuditState.since = sinceInput.value;
      adminAuditState.until = untilInput.value;
      adminAuditState.group_ref = groupInput.value.trim();
      adminAuditState.source = sourceSelect.value;
      adminAuditState.action_key = actionInput.value.trim();
      adminAuditState.actor_ref = actorInput.value.trim();
      adminAuditState.status = statusSelect.value;
      adminAuditState.snapshot_id = null;
      adminAuditState.before_ts = null;
      adminAuditState.before_id = null;
      adminAuditState.summary = null;
      renderAdminAudit(host);
    }
    searchBtn.addEventListener("click", resetAndRender);
    resetBtn.addEventListener("click", function () {
      var now = new Date();
      var resetSince = dateInputValue(new Date(now.getTime() - 29 * 86400000));
      var resetUntil = dateInputValue(now);
      sinceInput.value = resetSince;
      untilInput.value = resetUntil;
      groupSearch.value = "";
      groupInput.value = "";
      sourceSelect.value = "";
      actionInput.value = "";
      actorInput.value = "";
      statusSelect.value = "";
      adminAuditState.initialized = true;
      adminAuditState.since = resetSince;
      adminAuditState.until = resetUntil;
      adminAuditState.group_ref = "";
      adminAuditState.source = "";
      adminAuditState.action_key = "";
      adminAuditState.actor_ref = "";
      adminAuditState.status = "";
      adminAuditState.snapshot_id = null;
      adminAuditState.before_ts = null;
      adminAuditState.before_id = null;
      adminAuditState.summary = null;
      renderAdminAudit(host);
    });
    var response = await call("apiGet", "admin-audit/page", query);
    if (sequence !== adminAuditSequence || !currentRender("admin-audit", generation) || response.cancelled) return;
    if (!response.ok) {
      host.replaceChildren(filterPanel.panel, empty(response.message || "读取使用审计失败"));
      return;
    }
    var data = response.data && typeof response.data === "object" ? response.data : {};
    if (data.ready === false) {
      host.replaceChildren(filterPanel.panel, empty(data.message || "审计读取暂时不可用，请稍后重试。"));
      return;
    }
    var rows = Array.isArray(data.rows) ? data.rows.slice(0, 50) : [];
    adminAuditState.snapshot_id = safeSnapshot(data.snapshot_id);
    if (data.summary && typeof data.summary === "object") adminAuditState.summary = data.summary;
    var nodes = [filterPanel.panel];
    if (adminAuditState.summary) {
      var summary = adminAuditState.summary;
      var metrics = el("div", { class: "overview-metric-grid" });
      metrics.classList.add("admin-audit-metrics");
      [
        ["记录总数", summary.total],
        ["成功或已返回", summary.completed],
        ["失败、超时或中断", summary.failed], ["拒绝", summary.denied],
        ["跳过", summary.skipped], ["处理中", summary.started]
      ].forEach(function (item) {
        var card = el("div", { class: "card" });
        card.classList.add("admin-audit-summary-card");
        card.appendChild(el("div", { class: "muted" }, item[0]));
        card.appendChild(el("strong", null, String(Number(item[1] || 0))));
        metrics.appendChild(card);
      });
      nodes.push(metrics);

      var daily = Array.isArray(summary.daily) ? summary.daily.slice(-30) : [];
      if (daily.length) {
        var trendCard = el("div", { class: "card" });
        trendCard.classList.add("admin-audit-trend-card", "admin-audit-summary-card");
        trendCard.appendChild(el("strong", null, "每日操作趋势"));
        trendCard.appendChild(el("div", { class: "muted" }, "按服务器本地日期汇总当前筛选结果，柱条下方标注日期。"));
        var trendScroll = el("div", { class: "table-scroll" });
        var chart = el("div", { class: "admin-audit-trend", role: "img", "aria-label": "每日审计记录数量趋势" });
        chart.style.gridTemplateColumns = "repeat(" + daily.length + ", minmax(30px, 1fr))";
        chart.style.minWidth = Math.max(360, daily.length * 36) + "px";
        var peak = daily.reduce(function (maximum, item) {
          return Math.max(maximum, Number(item.count || 0));
        }, 0) || 1;
        daily.forEach(function (item) {
          var count = Math.max(0, Number(item.count || 0));
          var bar = el("div", { class: "admin-audit-trend-bar" });
          bar.style.height = Math.max(2, Math.round(count / peak * 72)) + "px";
          var day = String(item.day || "");
          var dayItem = el("div", { class: "admin-audit-trend-item" });
          var dayLabel = day.length >= 10 ? day.slice(5).replace("-", "/") : day;
          dayItem.title = day + " · " + count + " 条";
          dayItem.setAttribute("aria-label", day + " " + count + " 条");
          dayItem.appendChild(bar);
          dayItem.appendChild(el("span", { class: "admin-audit-trend-label", "aria-hidden": "true" }, dayLabel));
          chart.appendChild(dayItem);
        });
        trendScroll.appendChild(chart);
        trendCard.appendChild(trendScroll);
        nodes.push(trendCard);
      }
      nodes.push(el("div", { class: "hint" },
        "统计范围为当前日期与筛选条件。群命令记录处理器返回状态，控制台操作记录执行结果，命令回复投递结果单独记录。"));
    }

    if (!rows.length) {
      nodes.push(empty("当前条件下没有审计记录。"));
    } else {
      var table = el("table");
      table.appendChild(el("thead", null,
        "<tr><th>时间</th><th>来源</th><th>操作</th><th>群</th><th>操作者</th><th>命令消息 ID</th><th>结果</th><th>耗时</th><th>回执</th></tr>"));
      var body = el("tbody");
      var sourceLabels = { group_command: "群内命令", console_operation: "控制台操作" };
      var statusLabels = {
        completed: "成功或已返回", failed: "失败", denied: "拒绝", timeout: "超时",
        skipped: "跳过", started: "处理中", interrupted: "中断"
      };
      var roleLabels = { owner: "群主", admin: "管理员", member: "成员", unknown: "未知" };
      var reportStateLabels = {
        disabled: "未开启群成员举报", review_disabled: "本群审核总开关未开启",
        group_unbound: "本群尚未完成绑定",
        no_quote: "未引用消息",
        unlocatable_quote: "引用无法定位原消息", target_not_found: "引用消息不在本机记录",
        target_ambiguous: "找到多条相同内容消息",
        lookup_window_exhausted: "超出配置的反查范围",
        archive_disabled: "未开启原始消息留痕",
        target_unavailable: "无法读取被举报消息", target_not_reportable: "被举报消息不可处置",
        target_admin: "管理员消息不能举报", target_exempt_user: "免审用户消息不能举报",
        target_protected: "消息均来自管理员或免审成员",
        already_recalled: "消息已经撤回", clean: "大模型判定未违规",
        suspect: "疑似提示词注入，未处置", undecided: "大模型未给出有效结论",
        below_threshold: "违规但未达到处置阈值", no_actions: "违规但本群未配置处置动作",
        dry_run: "演练模式未实际处置", actions_skipped: "处置动作均未执行",
        handled: "已按本群配置处置", action_failed: "处置动作存在失败",
        duplicate: "30 秒内重复举报",
        internal_error: "举报处理内部错误"
      };
      var reportVerdictLabels = {
        clean: "未违规", violation: "违规", suspect: "疑似注入", undecided: "未判定"
      };
      var reportActionLabels = {
        recall: "撤回", warn: "群内警告", mute: "禁言", notify: "通知管理员"
      };
      function reportActionText(value) {
        var text = String(value || "");
        var at = text.indexOf(":");
        var state = at >= 0 ? text.slice(0, at) : text;
        var code = at >= 0 ? text.slice(at + 1) : "";
        var codeLabels = {
          dry_run: "演练模式未执行", disabled: "未启用", skipped: "条件不满足",
          permission_denied: "机器人权限不足", not_supported: "平台不支持",
          timeout: "请求超时", rate_limited: "平台限流", not_run: "未执行",
          failed: "调用失败"
        };
        if (state === "ok") return "成功";
        if (state === "failed") return "失败（" + (codeLabels[code] || code || "未知") + "）";
        return "未执行（" + (codeLabels[code] || code || "条件不满足") + "）";
      }
      rows.forEach(function (item) {
        if (!item || typeof item !== "object") return;
        var tr = el("tr");
        var details = item.details && typeof item.details === "object" ? item.details : {};
        var groupReadable = [];
        if (item.group_label) groupReadable.push(String(item.group_label));
        if (item.group_name && String(item.group_name) !== String(item.group_label || "")) {
          groupReadable.push(String(item.group_name));
        }
        tr.appendChild(el("td", null, esc(fmtTime(item.ts))));
        tr.appendChild(el("td", null, esc(sourceLabels[item.source] || item.source || "未知")));
        tr.appendChild(el("td", null, esc(item.action_key || "未知")));
        tr.appendChild(el("td", null, item.group_ref
          ? (groupReadable.length ? esc(groupReadable.join(" / ")) + "<br>" : "") +
            '<code class="copiable" title="点击复制完整标识">' + esc(item.group_ref) + "</code>"
          : '<span class="muted">—</span>'));
        tr.appendChild(el("td", null, item.actor_name
          ? esc(item.actor_name) + (item.actor_ref ? "<br><code>" + esc(item.actor_ref) + "</code>" : "") +
            (item.actor_role ? '<br><span class="tag">' + esc(roleLabels[item.actor_role] || item.actor_role) + "</span>" : "")
          : (item.actor_ref
            ? "<code>" + esc(item.actor_ref) + "</code>" +
              (item.actor_role ? '<br><span class="tag">' + esc(roleLabels[item.actor_role] || item.actor_role) + "</span>" : "")
            : '<span class="muted">未提供</span>')));
        tr.appendChild(el("td", null, item.message_id
          ? '<code class="copiable" title="点击复制完整消息 ID">' + esc(item.message_id) + "</code>"
          : '<span class="muted">—</span>'));
        var outcomeNotes = [];
        if (typeof details.after === "boolean") {
          outcomeNotes.push("本群大模型 " + (details.after ? "开启" : "关闭"));
          if (typeof details.effective_after === "boolean") {
            outcomeNotes.push("当前" + (details.effective_after ? "生效" : "未生效"));
          }
        }
        if (typeof details.recall === "string" && details.recall) {
          outcomeNotes.push("无权限命令撤回 " + details.recall);
        }
        if (typeof details.report_state === "string" && details.report_state) {
          outcomeNotes.push("举报处理：" + (reportStateLabels[details.report_state] || details.report_state));
          if (typeof details.report_target_message_id === "string" && details.report_target_message_id) {
            outcomeNotes.push("被举报消息：" + details.report_target_message_id);
          }
          if (typeof details.report_target_count === "number" && details.report_target_count > 1) {
            outcomeNotes.push("涉及消息：" + details.report_target_count + " 条" +
              (typeof details.report_sender_count === "number"
                ? "，发送者：" + details.report_sender_count + " 位" : ""));
          }
          if (typeof details.report_verdict === "string" && details.report_verdict) {
            var reportVerdict = reportVerdictLabels[details.report_verdict] || details.report_verdict;
            if (typeof details.report_severity === "number") {
              reportVerdict += "（严重度 " + details.report_severity + "）";
            }
            outcomeNotes.push("大模型判定：" + reportVerdict);
          }
          if (details.report_actions && typeof details.report_actions === "object" && !Array.isArray(details.report_actions)) {
            var reportParts = Object.keys(details.report_actions).map(function (name) {
              return (reportActionLabels[name] || name) + " " + reportActionText(details.report_actions[name]);
            });
            if (reportParts.length) outcomeNotes.push("处置结果：" + reportParts.join("；"));
          }
          if (details.report_violation_duplicate === true) {
            outcomeNotes.push("违规记录：同消息已存在，未重复写入");
          } else if (details.report_violation_stored === false) {
            outcomeNotes.push("违规记录：写入失败");
          }
          if (typeof details.report_note === "string" && details.report_note) {
            outcomeNotes.push("备注：" + details.report_note);
          }
        }
        var resultCell = el("td");
        resultCell.innerHTML = esc(statusLabels[item.status] || item.status || "未知") +
          (item.result_code ? "<br><code>" + esc(item.result_code) + "</code>" : "") +
          (outcomeNotes.length
            ? '<div class="muted">' + outcomeNotes.map(esc).join("<br>") + "</div>"
            : "");
        tr.appendChild(resultCell);
        tr.appendChild(el("td", null, String(Math.max(0, Number(item.duration_ms || 0))) + " ms"));
        var replyLabel = item.source === "console_operation" ? "—"
          : (item.reply_code || (item.status === "started" ? "执行中" : "未记录"));
        tr.appendChild(el("td", null, esc(replyLabel)));
        body.appendChild(tr);
      });
      table.appendChild(body);
      var scroll = el("div", { class: "table-scroll" });
      scroll.appendChild(table);
      nodes.push(scroll);
    }
    var pager = el("div", { class: "ui-actions" });
    var olderBtn = el("button", { class: "btn", type: "button" }, "更早记录");
    olderBtn.disabled = data.has_more !== true || !rows.length;
    pager.appendChild(olderBtn);
    pager.appendChild(el("span", { class: "muted" },
      rows.length ? ("本页 " + rows.length + " 条，最多返回 50 条") : "固定时间范围内没有记录"));
    nodes.push(pager);
    host.replaceChildren.apply(host, nodes);

    olderBtn.addEventListener("click", function () {
      if (!data.has_more || !rows.length) return;
      var last = rows[rows.length - 1];
      adminAuditState.before_ts = last.ts;
      adminAuditState.before_id = last.id;
      renderAdminAudit(host);
    });
  }

  function renderRelay(host) {
    var page = window.NGuardRelayPage;
    if (!page || typeof page.render !== "function") {
      host.replaceChildren(empty("中转站页面资源未加载，请刷新控制台后重试。"));
      return Promise.resolve();
    }
    var generation = navigationGeneration;
    return page.render(host, {
      active: function () { return currentRender("relay", generation); },
      refresh: function () { activate("relay", true); },
      notify: banner,
      get: function (route, payload) { return call("apiGet", route, payload); },
      post: function (route, payload) { return call("apiPost", route, payload); },
      el: el, esc: esc,
      uiPanel: function (title, help) {
        return uiPanel(title, help ? helpTip(help, "查看" + title + "说明") : null);
      },
      uiField: uiField, empty: empty,
      fmtTime: fmtTime, confirmDialog: confirmDialog
    });
  }

  var RENDERERS = {
    overview: renderOverview, groups: renderGroups, violations: renderViolations,
    raw: renderRaw,
    members: renderMembers,
    //: `words` / `images` 仍然保留：容器缺失时 `activate()` 会回落到老路径
    //: （见那里的说明）—— 它们不是死键，是兼容通道。
    blacklist: renderBlacklist, words: renderWords, images: renderImages,
    regex: renderRegexLists, builtin: renderBuiltinRules,
    commands: renderCommands,
    settings: renderSettings, notify: renderNotify, selftest: renderSelftest,
    purge: renderPurge, relay: renderRelay, ops: renderOps, evidence: renderEvidence,
    "admin-audit": renderAdminAudit
  };
  var PAGE_META = {
    overview: ["总览", "运行状态与待处理事项", ""],
    groups: ["群与绑定", "按群管理审核策略和绑定",
      "创建绑定码并在目标群内发送后，该群会出现在列表中。绑定群的策略和覆盖项在群配置里修改。"],
    ops: ["操作台", "手动查询和执行群管理操作",
      "先选择群，再使用该群可用的操作。操作是否成功取决于 QQ 平台权限和消息时限。文本模拟位于“测试”页。"],
    violations: ["违规记录", "查看判定结果和处置状态", ""],
    raw: ["原始记录", "查看收到的消息及审核留痕", ""],
    evidence: ["动作证据", "核对撤回、禁言等操作结果", ""],
    relay: ["模型调用管理", "管理中转线路、动态换站、兜底模型与历史统计",
      "两种模型调用模式互斥。总时间预算包含普通线路、并行候补和兜底，不会给它们各自再追加一份预算。"],
    "admin-audit": ["使用审计", "汇总群内命令与控制台操作记录",
      "记录按固定时间范围查询，每页最多 50 条。列表不读取或保存命令正文和发送消息内容。"],
    blacklist: ["内容黑名单", "管理文字词表、图片黑名单、自定义正则和系统内置规则", ""],
    members: ["群成员", "查看近期发言成员及其角色观测记录",
      "成员名录按近期收到的群消息积累，不代表完整群名单。角色是最近观测值，页面会标出观测时间。"],
    commands: ["群内命令", "查看可用命令和操作权限", ""],
    settings: ["设置", "管理全局运行参数",
      "全局默认项和运行参数在这里修改。按群配置的判定模型、处置动作和豁免名单在「群与绑定」中管理。需重启的字段会单独标出。"],
    notify: ["邮件通知", "配置违规通知和邮件服务", ""],
    selftest: ["测试", "在保存规则前验证判定效果", ""],
    purge: ["数据清理", "按类别清理历史数据", ""]
  };

  function updatePageHeading(view) {
    var meta = PAGE_META[view] || [view, "", ""];
    var title = document.getElementById("pageTitle");
    var description = document.getElementById("pageDescription");
    var help = document.getElementById("pageHelp");
    if (title) title.textContent = meta[0];
    if (description) description.textContent = meta[1];
    if (help) {
      help.replaceChildren();
      if (meta[2]) help.appendChild(helpTip(meta[2], "查看" + meta[0] + "说明"));
    }
  }

  var loaded = {};

  function resetPagedReadState(view) {
    var state = view === "raw" ? rawState
      : (view === "violations" ? vioState
        : (view === "evidence" ? evState : null));
    if (state) {
      state.offset = 0;
      state.snapshot_id = null;
      state.known_count = null;
      state.before_id = null;
      state.after_id = null;
      state.has_older = false;
      state.has_newer = false;
      state.busy = false;
    }
    if (view === "admin-audit") {
      adminAuditState.snapshot_id = null;
      adminAuditState.before_ts = null;
      adminAuditState.before_id = null;
      adminAuditState.summary = null;
    }
  }

  function activate(view, force) {
    //: 兼容老视图名：`words` / `images` 已于 2026-10-22 合并进「内容黑名单」。
    //: 老书签、`refreshAll` 的旧状态、以及几支按 `activate("words")` 写的探针
    //: 都还可能出现这两个词 —— 映射过去并选中对应分段，不让它们"点了没反应"。
    var sub = "";
    if (view === "words" || view === "images" || view === "regex" || view === "builtin") {
      sub = view; view = "blacklist";
    }
    if (!RENDERERS[view]) return;
    if (!force && activeView === view && Object.keys(activeReadRequests).length) return;
    if (force || activeView !== view) resetPagedReadState(view);
    invalidateAllReads();
    flushQueuedReadCancellations();
    stopJoinPoll();
    clearRawLoadingTimer();
    navigationGeneration += 1;
    activeView = view;
    updatePageHeading(view);
    var generation = navigationGeneration;
    document.querySelectorAll(".tab").forEach(function (t) {
      var selected = t.dataset.view === view;
      t.setAttribute("aria-selected", String(selected));
      t.setAttribute("tabindex", selected ? "0" : "-1");
    });
    document.querySelectorAll(".view").forEach(function (s) {
      var selected = s.id === "view-" + view;
      s.classList.toggle("is-active", selected);
      if (selected) s.setAttribute("aria-labelledby", "tab-" + view);
    });
    var host = document.getElementById("view-" + view);
    if (!host && view === "blacklist") {
      //: 「内容黑名单」的容器不存在 —— 两种可能：① 浏览器缓存了老版 index.html；
      //: ② 探针/测试只造了 `view-words` / `view-images` 两个老容器。
      //: ⇒ **回落到老路径**（直接渲染到子面板），绝不让整页白屏。
      //: 真机上出现 ① 时用户看到的仍是能用的词表页，而静态测试盯着 index.html，
      //: 保证这个回落不会被"页面结构改坏"长期掩盖。
      var legacyId = sub || "words";
      var legacyPane = document.getElementById("view-" + legacyId);
      var legacyFn = RENDERERS[legacyId];
      if (legacyPane && legacyFn) {
        legacyFn(legacyPane).catch(function (e) {
          if (currentRender(view, generation))
            legacyPane.replaceChildren(empty("渲染失败：" + (e && e.message ? e.message : e)));
        });
      }
      loaded[view] = true;
      return;
    }
    if (view === "blacklist") {
      renderBlacklist(host, sub).catch(function (e) {
        if (currentRender(view, generation))
          host.replaceChildren(empty("渲染失败：" + (e && e.message ? e.message : e)));
      });
      loaded[view] = true;
      return;
    }
    var fn = RENDERERS[view];
    if (fn) fn(host).catch(function (e) {
      // 单块失败不许整页白屏
      if (currentRender(view, generation))
        host.replaceChildren(empty("渲染失败：" + (e && e.message ? e.message : e)));
    });
    loaded[view] = true;
  }

  function bind() {
    var versionBadge = document.getElementById("verBadge");
    if (versionBadge) versionBadge.textContent = APP_VERSION;
    var nav = document.getElementById("tabs");
    nav.addEventListener("click", function (ev) {
      var btn = ev.target.closest(".tab");
      if (btn) navigateToView(btn.dataset.view);
    });
    nav.addEventListener("keydown", function (ev) {
      var keys = ["ArrowDown", "ArrowRight", "ArrowUp", "ArrowLeft", "Home", "End"];
      if (keys.indexOf(ev.key) < 0) return;
      var tabs = Array.prototype.slice.call(nav.querySelectorAll(".tab"));
      if (!tabs.length) return;
      var current = tabs.indexOf(document.activeElement);
      if (current < 0) current = tabs.findIndex(function (tab) {
        return tab.getAttribute("aria-selected") === "true";
      });
      if (current < 0) current = 0;
      var next = current;
      if (ev.key === "Home") next = 0;
      else if (ev.key === "End") next = tabs.length - 1;
      else if (ev.key === "ArrowDown" || ev.key === "ArrowRight") next = (current + 1) % tabs.length;
      else next = (current + tabs.length - 1) % tabs.length;
      ev.preventDefault();
      if (typeof tabs[next].focus === "function") tabs[next].focus();
      navigateToView(tabs[next].dataset.view);
    });
    if (typeof window.addEventListener === "function") {
      window.addEventListener("hashchange", function () {
        var view = String(window.location && window.location.hash || "").replace(/^#/, "");
        if ((RENDERERS[view] || view === "words" || view === "images") && view !== activeView)
          activate(view);
      });
    }
    //: 页面切到后台 ⇒ 停表；切回前台 ⇒ 若还停在操作台，按原间隔恢复。
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "hidden") { pauseJoinPoll(); return; }
      resumeJoinPoll();
    });
    document.getElementById("refreshAll").addEventListener("click", function () {
      var active = document.querySelector('.tab[aria-selected="true"]');
      var view = active ? active.dataset.view : "overview";
      activate(view, true);
    });
    var initialView = String(window.location && window.location.hash || "").replace(/^#/, "");
    activate(RENDERERS[initialView] || initialView === "words" || initialView === "images"
      ? initialView : "overview");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }
})();

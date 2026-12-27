/* N-Guard 控制台「模型调用管理」页面。通过 app.js 传入的 DOM 与桥接工具工作，
 * 不直接访问 AstrBot 内部对象。所有写操作都等待后端确认后再刷新。 */
(function () {
  "use strict";

  var state = { modality: "text", range: "24h", data: null };
  var ctx = null;

  function E(tag, attrs, text) {
    return ctx.el(tag, attrs, text === undefined || text === null ? undefined : ctx.esc(text));
  }
  function wrapRelayBooleanChoice(control) {
    if (!control || control.tagName !== "INPUT" || control.type !== "checkbox") return control;
    control.classList.add("boolean-choice-input");
    var box = E("span", { class: "boolean-choice" });
    box.appendChild(control);
    box.appendChild(E("span", { class: "boolean-choice-option boolean-choice-on" }, "启用"));
    box.appendChild(E("span", { class: "boolean-choice-option boolean-choice-off" }, "停用"));
    return box;
  }

  function pct(value) {
    return (Math.max(0, Math.min(1, Number(value) || 0)) * 100).toFixed(1).replace(/\\.0$/, "") + "%";
  }
  function ms(value) {
    var number = Number(value) || 0;
    return number >= 1000
      ? (number / 1000).toFixed(1).replace(/\\.0$/, "") + " 秒"
      : Math.round(number) + " 毫秒";
  }
  function numberValue(value, fallback) {
    var number = Number(value);
    return isFinite(number) ? number : fallback;
  }
  function setNotice(message, kind) {
    if (ctx && typeof ctx.notify === "function") ctx.notify(message, kind);
  }
  function refresh() {
    if (ctx && ctx.active()) ctx.refresh();
  }
  async function post(route, payload, okMessage) {
    var result = await ctx.post(route, payload);
    if (!result.ok) {
      setNotice(result.message || "操作失败", "error");
      return null;
    }
    if (okMessage) setNotice(okMessage, "ok");
    if (ctx.active()) ctx.refresh();
    return result.data;
  }

  async function render(host, api) {
    ctx = api;
    host.replaceChildren(E("div", { class: "spin" }, "加载中…"));
    var result = await ctx.get("relay/page", { modality: state.modality, range: state.range });
    if (!ctx.active() || result.cancelled) return;
    if (!result.ok) {
      host.replaceChildren(ctx.empty("读取模型调用管理失败：" + (result.message || "未知错误")));
      return;
    }
    state.data = result.data;
    host.replaceChildren.apply(host, buildPage(result.data));
  }

  function buildPage(data) {
    var nodes = [];
    nodes.push(modePanel(data));
    nodes.push(statsRow(data.stats || {}));
    nodes.push(routesPanel(data));
    var twoCol = E("div", { class: "relay-two-col section-gap" });
    var policyDraft = {};
    Object.keys(data.policy || {}).forEach(function (key) { policyDraft[key] = data.policy[key]; });
    twoCol.appendChild(policyPanel(data, policyDraft));
    twoCol.appendChild(fallbackPanel(data, policyDraft));
    nodes.push(twoCol);
    nodes.push(trendPanel(data));
    return nodes;
  }

  function modePanel(data) {
    var panel = ctx.uiPanel("模型调用模式", "两种模式互斥，由选择的模式执行一次模型判定。切换只影响之后开始的审核，已经发出的请求使用开始时的快照。");
    panel.body.classList.add("relay-mode-box");
    panel.body.appendChild(E("div", { class: "relay-mode-intro" },
      "当上游模型来自价格较低、响应较慢且失败率较高的 API 中转站时，建议选择「低价中转站」模式。N-Guard 会按各线路近期表现自动排序、动态等待并在失败时切换线路，可用兜底模型限制最坏等待时间。"));
    var left = E("div");
    var segmented = E("div", { class: "relay-segmented", role: "group", "aria-label": "模型调用模式" });
    var a = E("button", { class: "relay-segment", type: "button", "aria-pressed": String(data.mode === "astrbot") }, "AstrBot 模型");
    var b = E("button", { class: "relay-segment", type: "button", "aria-pressed": String(data.mode === "relay") }, "低价中转站");
    a.disabled = data.mode === "astrbot";
    b.disabled = data.mode === "relay";
    a.addEventListener("click", function () { saveModePatch({ mode_enabled: false }, "已切回 AstrBot 模型模式"); });
    b.addEventListener("click", function () { saveModePatch({ mode_enabled: true }, "已启用低价中转站模式"); });
    segmented.appendChild(a); segmented.appendChild(b);
    left.appendChild(segmented);
    left.appendChild(E("p", { class: "hint", style: "margin:9px 0 0" },
      data.mode === "relay"
        ? "中转站池接管新的大模型审核。分群原有模型选择暂不参与调用，分群大模型开关、定时审核和本地规则仍然有效。"
        : "继续使用各群原来的主模型、降级顺序和并发池。已经配置的中转站线路不会收到审核请求。"));
    var right = E("div", { class: "relay-live-state" });
    right.appendChild(E("span", { class: "relay-live-dot" + (data.mode === "relay" ? "" : " off") }));
    var copy = E("div");
    copy.appendChild(E("strong", null, data.mode === "relay" ? "当前生效：低价中转站模式" : "当前生效：AstrBot 模型模式"));
    copy.appendChild(E("div", { class: "hint" }, data.mode === "relay"
      ? "启用且已保存密钥的线路 " + data.routes.filter(function (route) { return route.enabled && route.has_key; }).length + " 条"
      : "原有模型设置保持不变"));
    right.appendChild(copy); panel.body.appendChild(left); panel.body.appendChild(right);
    var warning = E("div", { class: "relay-privacy" },
      "第三方数据处理提示：启用中转站后，参与审核的消息正文、上下文和配置提供的图片会发送给所选第三方服务。请只添加你信任的服务。");
    panel.panel.appendChild(warning);
    return panel.panel;
  }

  async function saveModePatch(patch, message) {
    if (!state.data) return;
    if (patch.mode_enabled === false) {
      var ok = await ctx.confirmDialog({
        title: "切回 AstrBot 模型模式？",
        lines: ["切换只影响之后开始的审核。原有 AstrBot 模型、降级链和并发池配置会恢复使用。"],
        confirmText: "切回 AstrBot 模型"
      });
      if (!ok) return;
    }
    var policy = {};
    Object.keys(state.data.policy || {}).forEach(function (key) { policy[key] = state.data.policy[key]; });
    Object.keys(patch).forEach(function (key) { policy[key] = patch[key]; });
    await post("relay/policy_save", { policy: policy, expected_revision: state.data.revision }, message);
  }

  function statsRow(stats) {
    var grid = E("div", { class: "relay-stats" });
    function card(label, value, hint) {
      var box = E("div", { class: "relay-stat" });
      box.appendChild(E("span", null, label)); box.appendChild(E("strong", null, value)); box.appendChild(E("small", null, hint));
      return box;
    }
    grid.appendChild(card("有效审核结论率", pct(stats.valid_rate), "所选内容与时间范围"));
    grid.appendChild(card("平均首判时间", ms(stats.mean_ms), "取得有效结论的平均耗时"));
    grid.appendChild(card("额外候补调用", pct(stats.extra_rate), "超出首次调用的线路比例"));
    grid.appendChild(card("兜底触发", String(stats.fallback_triggers || 0) + " 次", "到达触发时间仍无有效结果"));
    return grid;
  }

  function routesPanel(data) {
    var panel = ctx.uiPanel("调用线路", "一条线路由中转站、模型和支持能力组成。文本与图片统计分开，视觉失败不会拖累普通文本。");
    var toolbar = E("div", { class: "relay-toolbar-line" });
    var modality = E("select", { "aria-label": "统计内容" });
    [["text", "文本审核"], ["vision", "带图片审核"]].forEach(function (pair) { modality.appendChild(E("option", { value: pair[0] }, pair[1])); });
    modality.value = data.modality;
    modality.addEventListener("change", function () { state.modality = modality.value; refresh(); });
    var timeRange = E("select", { "aria-label": "统计时间范围" });
    [["1h", "最近 1 小时"], ["24h", "最近 24 小时"], ["7d", "最近 7 天"]].forEach(function (pair) { timeRange.appendChild(E("option", { value: pair[0] }, pair[1])); });
    timeRange.value = data.range;
    timeRange.addEventListener("change", function () { state.range = timeRange.value; refresh(); });
    toolbar.appendChild(E("label", { class: "hint" }, "统计内容")); toolbar.appendChild(modality);
    toolbar.appendChild(E("label", { class: "hint" }, "时间范围")); toolbar.appendChild(timeRange);
    var add = E("button", { class: "btn btn-primary btn-sm", type: "button" }, "＋ 添加中转站");
    add.addEventListener("click", function () { openEditor(null); });
    toolbar.appendChild(add); panel.header.appendChild(toolbar);
    panel.body.appendChild(E("div", { class: "relay-sort-note" },
      "自动排序依据：排除停用、能力不匹配、配置错误、冷却中和并发已满的线路，再比较近期在 " +
      String(data.policy.comparison_window_seconds || 8) +
      " 秒内取得有效审核结论的概率。硬失败立即换站；没有报错但迟迟不返回时，等待时间按该线路有效响应的 P90 动态计算。"));
    var list = E("div", { class: "relay-route-list" });
    var routes = (data.routes || []).slice().sort(function (a, b) {
      var ar = a.rank === null || a.rank === undefined ? 9999 : a.rank;
      var br = b.rank === null || b.rank === undefined ? 9999 : b.rank;
      return ar - br || String(a.name).localeCompare(String(b.name), "zh-CN");
    });
    if (!routes.length) list.appendChild(ctx.empty("还没有中转站线路。先添加线路并测试，再启用中转站模式。"));
    routes.forEach(function (route) { list.appendChild(routeRow(route, data)); });
    panel.body.appendChild(list);
    return panel.panel;
  }

  function statusClass(code) {
    if (code === "running") return "ok";
    if (code === "observing" || code === "probing" || code === "idle") return "warn";
    if (code === "config_error" || code === "cooldown") return "bad";
    return "off";
  }

  function routeRow(route, data) {
    var row = E("article", { class: "relay-route" + (route.rank === 1 ? " is-rank" : "") + (route.enabled ? "" : " is-disabled") });
    row.appendChild(E("div", { class: "relay-rank" + (route.rank === 1 ? " is-one" : "") }, route.rank ? String(route.rank) : "—"));
    var name = E("div", { class: "relay-route-name" });
    var title = E("strong", null, route.name + (route.text_enabled ? " [文本]" : "") + (route.vision_enabled ? " [图片]" : ""));
    name.appendChild(title);
    name.appendChild(E("div", { class: "relay-route-meta", title: route.base_url }, route.model + " · " + route.base_url));
    row.appendChild(name);
    var status = E("div");
    status.appendChild(E("span", { class: "relay-status " + statusClass(route.status) }, route.status_text));
    status.appendChild(E("div", { class: "relay-route-meta" }, route.last_test_at
      ? "测试" + (route.last_test_ok ? "通过" : "失败") + " · " + ctx.fmtTime(route.last_test_at)
      : (route.has_key ? "密钥已保存" : "尚未配置密钥")));
    row.appendChild(status);
    var windowMetric = E("div", { class: "relay-metric relay-capacity" });
    windowMetric.appendChild(E("span", null, "近期窗口内有效"));
    windowMetric.appendChild(E("strong", null, route.recent && route.recent.known ? pct(route.recent.within_window_rate) : "观察中"));
    windowMetric.appendChild(E("span", null, route.recent && route.recent.known
      ? "有效结果率 " + pct(route.recent.success_rate)
      : "有效样本约 " + Number(route.recent.samples || 0).toFixed(0) + " / " + data.policy.min_samples));
    row.appendChild(windowMetric);
    var latency = E("div", { class: "relay-metric relay-inflight" });
    latency.appendChild(E("span", null, "P90 / 平均"));
    latency.appendChild(E("strong", null, route.recent && route.recent.calls ? ms(route.recent.p90_ms) + " / " + ms(route.recent.mean_ms) : "—"));
    latency.appendChild(E("span", null, "当前 " + route.in_flight + " / " + route.concurrency));
    row.appendChild(latency);
    var period = E("div", { class: "relay-metric" });
    period.appendChild(E("span", null, "所选时段"));
    period.appendChild(E("strong", null, Number(route.period.calls || 0).toLocaleString() + " 次"));
    period.appendChild(E("span", null, route.period.calls ? pct(route.period.valid_rate) + " 有效" : "暂无调用"));
    row.appendChild(period);
    var actions = E("div", { class: "relay-actions" });
    var edit = E("button", { class: "btn btn-sm", type: "button" }, "编辑");
    edit.addEventListener("click", function () { openEditor(route); });
    actions.appendChild(edit);
    if (route.status === "cooldown" || route.status === "config_error" || route.status === "probing") {
      var recover = E("button", { class: "btn btn-sm", type: "button" }, "恢复");
      recover.addEventListener("click", function () { recoverRoute(route); });
      actions.appendChild(recover);
    }
    var toggle = E("button", { class: "btn btn-sm", type: "button" }, route.enabled ? "停用" : "启用");
    toggle.addEventListener("click", function () { toggleRoute(route); });
    actions.appendChild(toggle); row.appendChild(actions);
    return row;
  }

  async function toggleRoute(route) {
    await post("relay/route_enable", {
      route_id: route.id, enabled: !route.enabled, expected_revision: state.data.revision
    }, route.name + (route.enabled ? " 已停用" : " 已启用"));
  }

  async function recoverRoute(route) {
    await post("relay/recover", { route_id: route.id, modality: state.modality },
      route.name + " 的冷却或配置错误状态已清除");
  }

  function policyPanel(data, draft) {
    var panel = ctx.uiPanel("换站与等待策略", "总时间预算包含普通线路、候补和兜底。所有参数按新开始的审核快照生效。");
    var save = E("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存策略与兜底");
    save.addEventListener("click", function () { savePolicyDraft(draft); });
    panel.header.appendChild(save);

    var presets = E("div", { class: "relay-preset-row", role: "group", "aria-label": "策略倾向" });
    [["save", "更省钱"], ["balance", "平衡（推荐）"], ["fast", "更快出结论"]].forEach(function (pair) {
      var button = E("button", { class: "btn btn-sm", type: "button" }, pair[1]);
      button.addEventListener("click", function () {
        var values = {};
        Object.keys(draft).forEach(function (key) { values[key] = draft[key]; });
        if (pair[0] === "save") {
          values.total_timeout_seconds = 45; values.initial_wait_seconds = 12;
          values.normal_concurrency = 1; values.max_attempts = 2;
        } else if (pair[0] === "fast") {
          values.total_timeout_seconds = 25; values.initial_wait_seconds = 5;
          values.normal_concurrency = 2; values.max_attempts = 3; values.comparison_window_seconds = 5;
        } else {
          values.total_timeout_seconds = 30; values.initial_wait_seconds = 8;
          values.normal_concurrency = 2; values.max_attempts = 3; values.comparison_window_seconds = 8;
        }
        savePolicyDraft(values);
      });
      presets.appendChild(button);
    });
    panel.body.appendChild(presets);

    var grid = E("div", { class: "relay-form-grid" });
    function numberField(label, key, min, max, step, help) {
      var input = E("input", { type: "number", min: String(min), max: String(max), step: String(step || 1) });
      input.value = String(draft[key] === undefined || draft[key] === null ? "" : draft[key]);
      input.addEventListener("input", function () { draft[key] = numberValue(input.value, draft[key]); });
      grid.appendChild(ctx.uiField(label, input, help));
    }
    numberField("单次审核最长等待（总上限）", "total_timeout_seconds", 5, 120, 1,
      "从本次审核开始计算的硬截止时间，包含普通线路、并行候补和兜底。到点仍无有效结论时按未判定处理，并停止继续等待。");
    numberField("初始等待", "initial_wait_seconds", 1, 120, 1,
      "新线路或历史样本不足时，等待多久启动候补。");
    var formula = E("div", { class: "relay-inline" },
      "近期有效响应 P90 × " + String(draft.wait_multiplier || 1.15) + "，约 " +
      Math.round(Number(draft.jitter_ratio || 0) * 100) + "% 抖动");
    grid.appendChild(ctx.uiField("动态等待", formula, "样本足够后按线路历史计算，不超过线路硬超时和剩余总预算。"));
    var concurrent = E("select");
    [1, 2, 3].forEach(function (n) {
      concurrent.appendChild(E("option", { value: String(n) }, n + " 条" + (n === 2 ? "（推荐）" : n === 1 ? "（更省钱）" : "（费用较高）")));
    });
    concurrent.value = String(draft.normal_concurrency || 2);
    concurrent.addEventListener("change", function () { draft.normal_concurrency = Number(concurrent.value); });
    grid.appendChild(ctx.uiField("普通线路同时调用", concurrent, "达到上限后不再启动新的候补。"));
    numberField("普通线路尝试上限", "max_attempts", 1, 5, 1, "最多调用几条普通线路，不重复尝试同一条。");
    numberField("排序比较窗口", "comparison_window_seconds", 1, 120, 1, "比较各线路在这段时间内给出有效结论的概率。");
    panel.body.appendChild(grid);

    var advanced = E("details", { class: "ui-field", style: "margin-top:12px" });
    advanced.appendChild(E("summary", null, "高级参数"));
    var advancedGrid = E("div", { class: "relay-form-grid", style: "margin-top:10px" });
    function advancedNumber(label, key, min, max, step, help) {
      var input = E("input", { type: "number", min: String(min), max: String(max), step: String(step || 1) });
      input.value = String(draft[key] === undefined ? "" : draft[key]);
      input.addEventListener("input", function () { draft[key] = numberValue(input.value, draft[key]); });
      advancedGrid.appendChild(ctx.uiField(label, input, help));
    }
    advancedNumber("历史半衰期", "stats_half_life_minutes", 1, 1440, 1, "单位分钟，近期表现权重更高。");
    advancedNumber("参考历史范围", "stats_lookback_hours", 1, 168, 1, "单位小时。");
    advancedNumber("正常排序样本数", "min_samples", 5, 1000, 1, "有效样本不足时显示观察中。");
    advancedNumber("新线路探索比例", "explore_ratio", 0, 0.5, 0.01, "例如 0.05 表示 5%。");
    advancedNumber("并发已满等待上限", "capacity_wait_seconds", 0, 30, 1, "所有线路都忙时，最多等待多久再返回忙。0 表示不等待。");
    advancedNumber("连续失败熔断", "circuit_failures", 1, 100, 1, "连续多少次硬失败后暂停线路。");
    advancedNumber("失败比例熔断", "circuit_failure_ratio", 0.1, 1, 0.05, "达到样本数后，失败占比达到该值即熔断。");
    advancedNumber("初始冷却", "circuit_cooldown_seconds", 1, 3600, 1, "单位秒。");
    advancedNumber("最长冷却", "circuit_max_cooldown_seconds", 1, 86400, 1, "连续恢复失败时冷却延长到该上限。");
    advanced.appendChild(advancedGrid); panel.body.appendChild(advanced);
    panel.body.appendChild(E("div", { class: "relay-callout" },
      "明确报错立即换下一条线路。只有接口没有报错但迟迟不返回时，才等待动态阈值启动候补。并发已满属于忙碌，不计入线路故障。"));
    return panel.panel;
  }

  function fallbackPanel(data, draft) {
    var panel = ctx.uiPanel("自定义兜底模型", "到达指定时间仍没有有效结论时，立即启动兜底调用。");
    var enableLabel = E("label", { class: "ui-switch-row" });
    var enabled = E("input", { type: "checkbox", "aria-label": "启用兜底模型" });
    enabled.checked = !!draft.fallback_enabled;
    enabled.addEventListener("change", function () { draft.fallback_enabled = enabled.checked; });
    enableLabel.appendChild(wrapRelayBooleanChoice(enabled));
    enableLabel.appendChild(E("span", null, "启用兜底模型"));
    panel.body.appendChild(enableLabel);

    var kind = E("select");
    kind.appendChild(E("option", { value: "astrbot" }, "AstrBot 已配置模型"));
    kind.appendChild(E("option", { value: "relay" }, "中转站线路"));
    kind.value = draft.fallback_kind || "astrbot";
    var target = E("select");
    function fillTargets() {
      target.replaceChildren();
      var source = kind.value === "relay"
        ? (data.fallback_options.relay || [])
        : (data.fallback_options.astrbot || []);
      var found = false;
      source.forEach(function (item) {
        var suffix = kind.value === "relay" && item.supports_current === false ? "（不支持当前内容）" : "";
        target.appendChild(E("option", { value: String(item.id) }, String(item.label || item.id) + suffix));
        if (String(item.id) === String(draft.fallback_target || "")) found = true;
      });
      if (!source.length) target.appendChild(E("option", { value: "" }, "没有可选项，请先配置"));
      if (!found && source.length) draft.fallback_target = String(source[0].id);
      target.value = String(draft.fallback_target || "");
    }
    kind.addEventListener("change", function () { draft.fallback_kind = kind.value; draft.fallback_target = ""; fillTargets(); });
    target.addEventListener("change", function () { draft.fallback_target = target.value; });
    fillTargets();
    panel.body.appendChild(ctx.uiField("兜底模型来源", kind));
    panel.body.appendChild(ctx.uiField("兜底模型", target));
    var after = E("input", { type: "number", min: "1", max: "120", step: "1" });
    after.value = String(draft.fallback_after_seconds || 12);
    after.addEventListener("input", function () { draft.fallback_after_seconds = numberValue(after.value, 12); });
    panel.body.appendChild(ctx.uiField("无有效结果达到多少秒后启动兜底", after,
      "从本次审核开始计时。达到该时间仍没有有效审核结论时启动兜底，触发后仍必须在单次审核最长等待总上限内返回，至少要给兜底预留 1 秒响应时间。"));
    panel.body.appendChild(E("div", { class: "relay-callout" },
      "兜底按“到时仍无有效结论”这一条件触发。普通线路已经给出有效结果时不会调用。例如总上限 30 秒、兜底 12 秒，前 12 秒使用普通线路，12 秒仍无有效结论时启动兜底，最多等到 30 秒；到点仍无结果就按未判定处理。触发后不再启动普通线路，已经运行的请求可以继续，第一条通过审核格式校验的回复生效。兜底只调用一次，内部不再执行另一条降级链。"));
    if (draft.fallback_enabled && data.fallback_for_current === false) {
      panel.body.appendChild(E("div", { class: "banner", role: "alert" },
        "当前兜底线路不支持本次页面选择的内容类型，对应审核不会启动它。请选择兼容线路或更换兜底来源。"));
    }
    var save = E("button", { class: "btn btn-primary btn-sm", type: "button", style: "margin-top:12px" }, "保存兜底设置");
    save.addEventListener("click", function () { savePolicyDraft(draft); });
    panel.body.appendChild(save);
    return panel.panel;
  }

  async function savePolicyDraft(draft) {
    if (!state.data) return;
    await post("relay/policy_save", {
      policy: draft, expected_revision: state.data.revision
    }, "换站与兜底策略已保存");
  }

  function trendPanel(data) {
    var panel = ctx.uiPanel("有效审核结论趋势", "按服务器本地时间汇总。有效结论包含正常和违规，只排除超时、错误和无法解析的返回。");
    var series = ((data.stats && data.stats.series) || []).slice();
    if (data.range === "7d" && series.length > 28) {
      var byDay = {};
      series.forEach(function (point) {
        var date = new Date(Number(point.ts) * 1000);
        var key = date.getFullYear() + "-" + (date.getMonth() + 1) + "-" + date.getDate();
        var item = byDay[key] || (byDay[key] = { ts: point.ts, ok: 0, fail: 0, calls: 0 });
        item.ok += Number(point.ok || 0); item.fail += Number(point.fail || 0); item.calls += Number(point.calls || 0);
      });
      series = Object.keys(byDay).sort().map(function (key) { return byDay[key]; });
    } else if (series.length > 24) {
      series = series.slice(-24);
    }
    if (!series.length) { panel.body.appendChild(ctx.empty("所选时间范围内还没有中转站调用统计。")); return panel.panel; }
    var chart = E("div", { class: "relay-chart" });
    var labels = E("div", { class: "relay-chart-labels" });
    chart.style.gridTemplateColumns = "repeat(" + series.length + ",minmax(10px,1fr))";
    labels.style.gridTemplateColumns = "repeat(" + series.length + ",minmax(10px,1fr))";
    series.forEach(function (point) {
      var date = new Date(Number(point.ts) * 1000);
      var label = data.range === "7d"
        ? (date.getMonth() + 1) + "/" + date.getDate()
        : (date.getHours() < 10 ? "0" : "") + date.getHours() + ":" + (date.getMinutes() < 10 ? "0" : "") + date.getMinutes();
      var rate = point.calls ? point.ok / point.calls : 0;
      var wrap = E("div", { class: "relay-bar-wrap", title: label + "，有效 " + point.ok + "，失败 " + point.fail });
      var bar = E("div", { class: "relay-bar" + (point.calls && rate < 0.9 ? " has-failure" : "") });
      // 纵轴从 70% 起画，避免 93% 与 98% 在图中看起来一样高。
      bar.style.height = String(Math.max(6, Math.min(100, (rate - 0.7) / 0.3 * 100))) + "%";
      wrap.appendChild(bar); chart.appendChild(wrap); labels.appendChild(E("span", { title: label }, label));
    });
    panel.body.appendChild(chart); panel.body.appendChild(labels);
    return panel.panel;
  }

  function openEditor(route) {
    var editing = !!route;
    var item = route || {
      id: "", name: "", base_url: "", model: "", protocol: "openai_chat",
      text_enabled: true, vision_enabled: false, concurrency: 4,
      timeout_seconds: 30, allow_private: false, enabled: true, has_key: false
    };
    var overlay = E("div", { class: "relay-editor-backdrop" });
    var drawer = E("aside", { class: "relay-editor", role: "dialog", "aria-modal": "true", "aria-label": editing ? "编辑中转站线路" : "添加中转站" });
    var head = E("div", { class: "relay-editor-head" });
    var title = E("div"); title.appendChild(E("h3", { style: "margin:0" }, editing ? "编辑中转站线路" : "添加中转站"));
    title.appendChild(E("div", { class: "hint" }, "密钥只保存在服务端，保存后不会再次显示完整内容。"));
    var close = E("button", { class: "btn btn-sm", type: "button", "aria-label": "关闭" }, "关闭");
    head.appendChild(title); head.appendChild(close);
    var body = E("div", { class: "relay-editor-body ui-form-stack" });
    var foot = E("div", { class: "relay-editor-foot" });

    function inputField(label, value, type, help) {
      var input = E("input", { type: type || "text" }); input.value = String(value === undefined || value === null ? "" : value);
      body.appendChild(ctx.uiField(label, input, help)); return input;
    }
    body.appendChild(E("div", { class: "relay-editor-section" }, "中转站与模型"));
    var nameInput = inputField("显示名称", item.name, "text", "给管理员识别用的名称，例如“夜间低价文本”或“识图备用”。");
    var urlInput = inputField("接口地址", item.base_url, "url", "OpenAI 兼容接口的基地址。默认禁止本机和内网地址。");
    var keyInput = inputField("API 密钥", "", "password", editing && item.has_key ? "已保存，留空表示不修改。" : "新建线路必须填写。");
    if (editing && item.has_key) keyInput.placeholder = "已保存，留空表示不修改";
    var modelPicker = E("div");
    var modelRow = E("div", { class: "relay-model-row" });
    var modelInput = E("input", { type: "text", placeholder: "可手动填写，也可先获取上游模型列表" });
    modelInput.value = String(item.model || "");
    var fetchModels = E("button", { class: "btn btn-sm", type: "button" }, "获取模型列表");
    modelRow.appendChild(modelInput); modelRow.appendChild(fetchModels);
    var modelSelect = E("select", { class: "relay-model-select", "aria-label": "上游返回的模型" });
    modelSelect.hidden = true;
    var modelStatus = E("div", { class: "relay-model-status", role: "status" });
    modelPicker.appendChild(modelRow); modelPicker.appendChild(modelSelect); modelPicker.appendChild(modelStatus);
    body.appendChild(ctx.uiField("模型 ID", modelPicker,
      "可以直接手动填写。也支持向上游 OpenAI 兼容接口的 /models 查询模型后从中选择。上游不提供该接口时继续手动填写即可。"));
    fetchModels.addEventListener("click", async function () {
      fetchModels.disabled = true;
      fetchModels.textContent = "正在获取…";
      modelStatus.style.color = "var(--muted)";
      modelStatus.textContent = "正在向上游查询模型列表…";
      var result = await ctx.post("relay/models", {
        route_id: editing ? item.id : "",
        route: payload()
      });
      if (!result.ok) {
        modelSelect.hidden = true;
        modelStatus.style.color = "var(--danger)";
        modelStatus.textContent = result.message || "获取模型列表失败，可继续手动填写模型 ID。";
      } else if (!result.data || !result.data.ok) {
        var failure = result.data || {};
        modelSelect.hidden = true;
        modelStatus.style.color = "var(--danger)";
        modelStatus.textContent = "获取失败（" + (failure.code || "错误") + "）：" +
          (failure.detail || "未取得模型列表") + "。可继续手动填写模型 ID。";
      } else {
        var models = Array.isArray(result.data.models) ? result.data.models : [];
        modelSelect.replaceChildren();
        modelSelect.appendChild(E("option", { value: "" }, "请选择上游返回的模型（共 " + models.length + " 个）"));
        models.forEach(function (modelId) {
          modelSelect.appendChild(E("option", { value: String(modelId) }, String(modelId)));
        });
        if (modelInput.value && models.indexOf(modelInput.value) >= 0) modelSelect.value = modelInput.value;
        modelSelect.hidden = false;
        modelStatus.style.color = "var(--muted)";
        modelStatus.textContent = "已获取 " + models.length + " 个模型" +
          (result.data.truncated ? "（列表较大，仅显示前 2000 个）" : "") +
          "。请从下方选择，也可以继续手动填写模型 ID。";
      }
      fetchModels.disabled = false;
      fetchModels.textContent = "获取模型列表";
    });
    function syncSelectedModel() {
      if (!modelSelect.value) return;
      modelInput.value = modelSelect.value;
      modelStatus.style.color = "var(--accent)";
      modelStatus.textContent = "已选择 " + modelSelect.value + "，并同步填入模型 ID。";
    }
    modelSelect.addEventListener("change", syncSelectedModel);
    modelSelect.addEventListener("input", syncSelectedModel);
    modelInput.addEventListener("input", function () {
      if (!modelSelect.hidden && modelSelect.value && modelInput.value.trim() !== modelSelect.value) {
        modelSelect.value = "";
      }
    });
    var protocol = E("select"); protocol.appendChild(E("option", { value: "openai_chat" }, "OpenAI 兼容 Chat Completions（非流式）"));
    protocol.value = item.protocol || "openai_chat"; body.appendChild(ctx.uiField("接口类型", protocol));
    var caps = E("div", { class: "row" });
    var textLabel = E("label", { class: "ui-switch-row" });
    var textBox = E("input", { type: "checkbox" }); textBox.checked = !!item.text_enabled;
    textLabel.appendChild(wrapRelayBooleanChoice(textBox)); textLabel.appendChild(E("span", null, "文本审核"));
    var visionLabel = E("label", { class: "ui-switch-row" });
    var visionBox = E("input", { type: "checkbox" }); visionBox.checked = !!item.vision_enabled;
    visionLabel.appendChild(wrapRelayBooleanChoice(visionBox)); visionLabel.appendChild(E("span", null, "带图片审核"));
    caps.appendChild(textLabel); caps.appendChild(visionLabel);
    body.appendChild(ctx.uiField("支持的内容", caps, "只勾选实际测试成功的类型。视觉失败只停用该线路的图片调用。"));

    body.appendChild(E("div", { class: "relay-editor-section" }, "线路限制"));
    var concurrencyInput = inputField("允许同时调用", item.concurrency, "number", "1–64。此线路同时最多占用几个审核请求。");
    var timeoutInput = inputField("单次最长等待（秒）", item.timeout_seconds, "number", "仍不超过本次审核的剩余总预算。");

    body.appendChild(E("div", { class: "relay-editor-section" }, "安全与启用状态"));
    var privateLabel = E("label", { class: "ui-switch-row" }); var privateBox = E("input", { type: "checkbox" }); privateBox.checked = !!item.allow_private;
    function invalidateModelList() {
      modelSelect.hidden = true;
      modelStatus.textContent = "";
    }
    urlInput.addEventListener("input", invalidateModelList);
    keyInput.addEventListener("input", invalidateModelList);
    privateBox.addEventListener("change", invalidateModelList);
    privateLabel.appendChild(wrapRelayBooleanChoice(privateBox)); privateLabel.appendChild(E("span", null, "允许连接本机、局域网或内网地址"));
    body.appendChild(privateLabel);
    body.appendChild(E("div", { class: "hint", style: "margin:4px 0 8px" }, "只在连接自己控制的本机中转服务时开启。开启后服务端可以访问指定的内网地址。"));
    var enabledLabel = E("label", { class: "ui-switch-row" }); var enabledBox = E("input", { type: "checkbox" }); enabledBox.checked = !!item.enabled;
    enabledLabel.appendChild(wrapRelayBooleanChoice(enabledBox)); enabledLabel.appendChild(E("span", null, "启用这条线路"));
    body.appendChild(enabledLabel);
    var message = E("div", { class: "relay-test-result" }); body.appendChild(message);

    function payload() {
      var chosenModel = modelInput.value.trim();
      // 某些嵌入式浏览器可能延迟派发 select 的 change 事件。测试和保存时
      // 再从已选中的下拉项同步一次，避免把空模型 ID 发给后端。
      if (!chosenModel && !modelSelect.hidden && modelSelect.value) {
        chosenModel = String(modelSelect.value).trim();
        modelInput.value = chosenModel;
      }
      return {
        name: nameInput.value.trim(), base_url: urlInput.value.trim(), api_key: keyInput.value,
        model: chosenModel, protocol: protocol.value,
        text_enabled: textBox.checked, vision_enabled: visionBox.checked,
        concurrency: numberValue(concurrencyInput.value, 4), timeout_seconds: numberValue(timeoutInput.value, 30),
        allow_private: privateBox.checked, enabled: enabledBox.checked
      };
    }
    function showResult(ok, text) { message.className = "relay-test-result show " + (ok ? "ok" : "bad"); message.textContent = text; }
    var test = E("button", { class: "btn btn-sm", type: "button" }, "测试连接");
    test.addEventListener("click", async function () {
      test.disabled = true; showResult(true, "正在发送一次最小审核请求…");
      var result = await ctx.post("relay/test", { route_id: editing ? item.id : "", route: payload() });
      if (!result.ok) showResult(false, result.message || "测试请求失败");
      else if (result.data.ok) showResult(true, "测试通过：返回内容可解析为审核结论，耗时 " + ms(result.data.latency_ms) + "。本次测试会产生一次实际调用费用；格式通过不代表判定质量。");
      else showResult(false, "测试未通过（" + (result.data.code || "错误") + "）：" + (result.data.detail || "未取得有效结论") + "。本次测试可能产生调用费用。");
      test.disabled = false;
    });
    var save = E("button", { class: "btn btn-primary btn-sm", type: "button" }, "保存线路");
    save.addEventListener("click", async function () {
      save.disabled = true;
      var result = await ctx.post("relay/route_save", {
        route_id: editing ? item.id : "", expected_revision: state.data.revision, route: payload()
      });
      if (!result.ok) { showResult(false, result.message || "保存失败"); save.disabled = false; return; }
      setNotice("线路已保存", "ok"); overlay.remove(); refresh();
    });
    var left = E("div");
    if (editing) {
      var remove = E("button", { class: "btn btn-sm btn-danger", type: "button" }, "删除线路");
      remove.addEventListener("click", async function () {
        var extra = E("label", { class: "ui-switch-row" }); var deleteStats = E("input", { type: "checkbox" });
        extra.appendChild(wrapRelayBooleanChoice(deleteStats)); extra.appendChild(E("span", null, "同时删除该线路的历史统计"));
        var ok = await ctx.confirmDialog({
          title: "删除“" + item.name + "”？",
          lines: ["线路配置和 API 密钥会被移除。审核记录、原始消息和动作证据不受影响。"],
          extra: extra, confirmText: "确认删除"
        });
        if (!ok) return;
        var result = await ctx.post("relay/route_delete", {
          route_id: item.id, delete_stats: deleteStats.checked, expected_revision: state.data.revision
        });
        if (!result.ok) { showResult(false, result.message || "删除失败"); return; }
        setNotice("线路已删除", "ok"); overlay.remove(); refresh();
      });
      left.appendChild(remove);
    }
    left.appendChild(test);
    var right = E("div", { class: "row" });
    var cancel = E("button", { class: "btn btn-sm", type: "button" }, "取消"); cancel.addEventListener("click", function () { overlay.remove(); });
    right.appendChild(cancel); right.appendChild(save);
    foot.appendChild(left); foot.appendChild(right);
    drawer.appendChild(head); drawer.appendChild(body); drawer.appendChild(foot); overlay.appendChild(drawer);
    document.body.appendChild(overlay);
    close.addEventListener("click", function () { overlay.remove(); });
    nameInput.focus();
  }

  window.NGuardRelayPage = { render: render };
})();

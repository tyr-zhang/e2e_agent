// E2E Agent management UI — vanilla JS, no build step.
// All values from the app under test are rendered via textContent (never innerHTML).

const $view = document.getElementById("view");
const $tabs = document.getElementById("tabs");
const $toast = document.getElementById("toast");
let sse = null;
let sseKey = "";

const PAGES = [
  ["tasks", "任务"], ["approvals", "审批"], ["defects", "缺陷"],
  ["replay", "证据回放"], ["lessons", "经验教训"], ["templates", "模板与知识"],
];

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "value") node.value = v;
    else if (["selected", "disabled", "checked"].includes(k)) node[k] = !!v;
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: { "Content-Type": "application/json" },
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
  });
  const isJson = res.headers.get("content-type")?.includes("json");
  const data = isJson ? await res.json() : null;
  if (!res.ok) {
    const d = data?.detail;
    throw new Error(typeof d === "string" ? d
      : Array.isArray(d) ? d.map(x => x.msg).join("；") : `HTTP ${res.status}`);
  }
  return data;
}

function toast(msg) {
  $toast.textContent = msg;
  $toast.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { $toast.hidden = true; }, 3200);
}

function fail(err) { toast(String(err.message || err)); }

function badge(text, cls = "") {
  return el("span", { class: "badge " + cls }, text);
}

function statusBadge(s) {
  const cls = /done|achieved|completed|approved|verified|passed|ok/.test(s) ? "ok"
    : /blocked|failed|rejected|denied|terminated|stopped/.test(s) ? "bad"
    : /running|pending|escalate|needs_follow_up/.test(s) ? "warn" : "";
  return badge(s, cls);
}

function table(headers, rows) {
  const body = rows.length
    ? rows.map(r => el("tr", {}, r.map(cell => el("td", {}, cell))))
    : [el("tr", {}, el("td", { colspan: headers.length },
        el("div", { class: "empty" }, "暂无数据")))];
  return el("table", {},
    el("thead", {}, el("tr", {}, headers.map(h => el("th", {}, h)))),
    el("tbody", {}, body),
  );
}

function connectSSE(taskId, onChange) {
  const key = "task-" + taskId;
  if (sseKey === key && sse) return;
  if (sse) sse.close();
  sseKey = key;
  sse = new EventSource(`/api/tasks/${taskId}/activity/stream`);
  sse.onmessage = () => onChange();
  sse.onerror = () => { /* browser reconnects automatically */ };
}

function disconnectSSE() {
  if (sse) { sse.close(); sse = null; }
  sseKey = "";
}

function navigate(hash = location.hash || "#/tasks") {
  if (location.hash !== hash) { location.hash = hash; return; }
  disconnectSSE();
  const [path, arg] = hash.replace(/^#\//, "").split("/");
  const page = PAGES.some(p => p[0] === path) ? path : "tasks";
  $tabs.replaceChildren(...PAGES.map(([k, label]) =>
    el("a", { href: "#/" + k, class: k === page ? "active" : "" }, label)));
  const routes = {
    tasks: () => renderTasks(arg ? Number(arg) : null),
    approvals: renderApprovals,
    defects: renderDefects,
    replay: () => renderReplay(arg ? Number(arg) : null),
    lessons: renderLessons,
    templates: renderTemplates,
  };
  routes[page]().catch(fail);
}

window.addEventListener("hashchange", () => navigate());
document.addEventListener("click", e => {
  const a = e.target.closest("a[data-act]");
  if (a) { e.preventDefault(); a.onclick?.(); }
});

// ---- Tasks ------------------------------------------------------------

async function renderTasks(taskId) {
  if (taskId) return renderTaskDetail(taskId);
  const [tasks, targets, templates] = await Promise.all([
    api("/api/tasks"), api("/api/app/targets"), api("/api/templates"),
  ]);
  $view.replaceChildren(
    el("h1", {}, "任务列表"),
    el("div", { class: "panel" },
      el("h2", {}, "新建任务"),
      el("div", { class: "grid" },
        el("div", {}, el("label", { class: "label" }, "被测端"),
          el("select", { id: "nt-target" }, targets.map(t =>
            el("option", { value: t.id }, `${t.product} · ${t.platform} · ${t.env_level} · ${t.entry}`)))),
        el("div", {}, el("label", { class: "label" }, "模板（可选）"),
          el("select", { id: "nt-template" },
            el("option", { value: "" }, "不使用模板"),
            templates.map(t => el("option", { value: t.name }, t.name)))),
        el("div", {}, el("label", { class: "label" }, "测试目标"),
          el("input", { id: "nt-goal", placeholder: "验证转账正常流程与金额边界" })),
      ),
      el("div", { class: "row", style: "margin-top:12px" },
        el("button", { class: "primary", onclick: async () => {
          const goal = document.getElementById("nt-goal").value.trim();
          const template = document.getElementById("nt-template").value;
          const target_id = Number(document.getElementById("nt-target").value);
          if (!target_id || (!goal && !template)) return toast("请选择被测端并填写目标或模板");
          try {
            const r = await api("/api/tasks", { method: "POST",
              body: { target_id, goal: goal || undefined, template: template || undefined } });
            toast("任务已创建");
            navigate("#/tasks/" + r.id);
          } catch (err) { fail(err); }
        } }, "创建并开始"),
        el("span", { class: "muted" }, "未配置模型时使用离线模式（零 token）；设置 OPENAI_API_KEY 后自动调用。"),
      ),
    ),
    el("div", { class: "panel" },
      el("h2", {}, "已有任务"),
      table(["ID", "目标", "状态", "到达覆盖", "验证覆盖", "完整", "Token", "操作"],
        tasks.map(t => [
          t.id, t.goal, statusBadge(t.status),
          Math.round((t.coverage?.reach || 0) * 100) + "%",
          Math.round((t.coverage?.verified || 0) * 100) + "%",
          badge(t.coverage_complete ? "完整" : "不完整", t.coverage_complete ? "ok" : "warn"),
          `${t.tokens || 0} / ${t.budget?.max_tokens || 0}`,
          el("div", { class: "row" },
            el("a", { href: "#/tasks/" + t.id }, "详情"),
            el("a", { href: "#/replay/" + t.id }, "回放"),
          ),
        ])),
    ),
  );
}

async function renderTaskDetail(taskId) {
  const report = await api(`/api/tasks/${taskId}`);
  const cov = report.coverage;
  const t = report.task;
  const pct = v => Math.round((v || 0) * 100) + "%";
  const bar = v => el("div", { class: "bar" }, el("i", { style: `width:${pct(v)}` }));

  $view.replaceChildren(
    el("h1", {}, `任务 #${taskId} · ${t.goal}`, " ", statusBadge(t.status),
      " ", badge(t.coverage_complete ? "覆盖完整" : "覆盖不完整", t.coverage_complete ? "ok" : "warn")),
    el("div", { class: "row" },
      ["pause", "resume", "terminate"].map(a =>
        el("button", { class: a === "terminate" ? "danger" : "",
          onclick: async () => {
            try { await api(`/api/tasks/${taskId}/control`, { method: "POST", body: { action: a } });
              toast("操作已提交"); renderTaskDetail(taskId);
            } catch (err) { fail(err); }
          } }, a === "pause" ? "暂停" : a === "resume" ? "恢复" : "终止")),
      el("a", { href: "#/replay/" + taskId }, "证据回放"),
    ),
    el("div", { class: "grid" },
      el("div", { class: "panel" }, el("h2", {}, "到达覆盖率"), bar(cov.reach), pct(cov.reach),
        el("div", { class: "muted" }, `已知界面 ${cov.known_screens}`)),
      el("div", { class: "panel" }, el("h2", {}, "验证覆盖率"), bar(cov.verified), pct(cov.verified)),
      el("div", { class: "panel" }, el("h2", {}, "断言密度"), String(cov.assertion_density)),
      el("div", { class: "panel" }, el("h2", {}, "模型花费"),
        `${report.usage.tokens} tokens / ${report.usage.calls} 次调用`),
    ),
    el("div", { class: "panel" },
      el("h2", {}, "目标与意图"),
      table(["目标", "状态"], report.goals.map(g => [g.text, statusBadge(g.status)])),
      el("div", { class: "row", style: "margin-top:10px" },
        el("input", { id: "goal-text", placeholder: "添加测试目标或线索" }),
        el("button", { onclick: async () => {
          const text = document.getElementById("goal-text").value.trim();
          if (!text) return;
          await api(`/api/tasks/${taskId}/goals`, { method: "POST", body: { text } });
          document.getElementById("goal-text").value = "";
          renderTaskDetail(taskId);
        } }, "添加目标"),
        el("button", { onclick: async () => {
          const text = document.getElementById("goal-text").value.trim();
          if (!text) return;
          await api(`/api/tasks/${taskId}/hints`, { method: "POST", body: { text } });
          document.getElementById("goal-text").value = "";
          toast("线索已添加");
        } }, "添加线索"),
      ),
      el("div", { class: "muted", style: "margin-top:8px" },
        "意图状态: " + report.intents.join(", ")),
    ),
    el("div", { class: "panel" },
      el("h2", {}, "覆盖缺口"),
      table(["界面", "路由模板", "未记录维度"],
        cov.gaps.map(g => [g.screen_id, g.route_template,
          g.missing.length ? g.missing.join(", ") : badge("无缺口", "ok")])),
    ),
    el("div", { class: "panel" },
      el("h2", {}, "观察记录"),
      table(["ID", "类型", "摘要", "详情", "来源", "置信度"],
        report.observations.map(o => [o.id, o.kind, o.summary, o.detail, o.source || "", o.confidence || ""])),
    ),
  );
  connectSSE(taskId, () => renderTaskDetail(taskId));
}

// ---- Approvals --------------------------------------------------------

async function renderApprovals() {
  const rows = await api("/api/approvals");
  $view.replaceChildren(
    el("h1", {}, "审批收件箱"),
    el("div", { class: "panel" },
      el("p", { class: "muted" }, "低风险待决项可批量处理；超时未决定视为拒绝。"),
      el("div", { class: "row" },
        el("button", { onclick: async () => {
          const low = rows.filter(r => r.risk_level === "low").map(r => r.id);
          if (!low.length) return toast("没有低风险待决项");
          const r = await api("/api/approvals/batch-decide", { method: "POST",
            body: { ids: low, approve: true } });
          toast(`已批准 ${r.updated} 项，跳过 ${r.rejected.length} 项高风险`);
          renderApprovals();
        } }, "批量批准低风险"),
        el("button", { class: "danger", onclick: async () => {
          const low = rows.filter(r => r.risk_level === "low").map(r => r.id);
          if (!low.length) return toast("没有低风险待决项");
          await api("/api/approvals/batch-decide", { method: "POST",
            body: { ids: low, approve: false } });
          renderApprovals();
        } }, "批量拒绝低风险"),
      ),
    ),
    el("div", { class: "panel" },
      table(["ID", "任务", "动作", "原因", "风险", "操作"],
        rows.map(r => [r.id, r.task_id, el("span", { class: "mono" }, r.action), r.reason,
          badge(`${r.risk_level} (${r.risk_score})`, r.risk_level === "high" ? "bad" : "warn"),
          el("div", { class: "row" },
            el("button", { class: "sm primary", onclick: async () => {
              await api(`/api/approvals/${r.id}/decide`, { method: "POST", body: { approve: true } });
              renderApprovals();
            } }, "批准"),
            el("button", { class: "sm danger", onclick: async () => {
              await api(`/api/approvals/${r.id}/decide`, { method: "POST", body: { approve: false } });
              renderApprovals();
            } }, "拒绝"))])),
    ),
  );
}

// ---- Defects ----------------------------------------------------------

async function renderDefects() {
  const rows = await api("/api/defects");
  $view.replaceChildren(
    el("h1", {}, "缺陷"),
    el("div", { class: "panel" },
      table(["ID", "任务", "标题", "严重程度", "证据等级", "验证状态", "期望依据", "处置", "操作"],
        rows.map(d => [d.id, d.task_id, d.title, d.severity,
          badge(d.evidence_level, d.evidence_level === "L3" || d.evidence_level === "L4" ? "ok" : "warn"),
          statusBadge(d.verification_status), `${d.basis_type}: ${d.basis_ref}`,
          statusBadge(d.disposition),
          el("div", { class: "row" },
            el("button", { class: "sm", onclick: async () => {
              const r = await api(`/api/defects/${d.id}/retest`, { method: "POST" });
              toast("复测结论: " + r.conclusion);
              renderDefects();
            } }, "复测"),
            el("button", { class: "sm", onclick: async () => {
              const v = prompt("处置：confirmed / false_positive / deferred / won't_fix", d.disposition);
              if (!v) return;
              await api(`/api/defects/${d.id}/triage`, { method: "POST", body: { disposition: v } });
              renderDefects();
            } }, "人工裁定"),
          ),
        ])),
    ),
  );
}

// ---- Dual-trajectory replay ------------------------------------------

async function renderReplay(taskId) {
  if (!taskId) {
    const tasks = await api("/api/tasks");
    $view.replaceChildren(el("h1", {}, "证据回放"),
      el("div", { class: "panel" },
        "选择任务：" + el("div", { class: "row", style: "margin-top:8px" },
          tasks.map(t => el("a", { href: "#/replay/" + t.id, class: "badge info" },
            `#${t.id} ${t.goal}`)))));
    return;
  }
  const data = await api(`/api/tasks/${taskId}/replay`);
  $view.replaceChildren(
    el("h1", {}, `双轨迹回放 · 任务 #${taskId}`),
    el("p", { class: "muted" }, "左侧为智能体决策与闸门裁决，右侧为设备动作与截图时间轴，按步骤对齐。"),
    el("div", { class: "split" },
      el("div", { class: "panel" }, el("h2", {}, "决策轨迹"),
        table(["ID", "事件", "内容"], data.activity.map(a => [
          a.id, a.kind, el("span", { class: "mono" }, JSON.stringify(a.payload)),
        ]))),
      el("div", { class: "panel" }, el("h2", {}, "设备轨迹"),
        data.steps.length ? data.steps.map(s =>
          el("div", { class: "replay-step " +
              (s.gate_decision === "deny" ? "blocked" : "allowed") },
            el("div", { class: "row" },
              badge("#" + s.index, "info"),
              el("span", { class: "mono" }, JSON.stringify(s.action)),
              " ", statusBadge(s.gate_decision),
              el("span", { class: "muted mono" }, s.gate_rule)),
            el("div", { class: "muted mono" },
              `${s.before_screen} → ${s.after_screen}`),
            s.screenshots.map(sh => el("img", {
              class: "shot", alt: "截图 " + sh.hash.slice(0, 8),
              src: `/api/evidence/${sh.id}/blob`,
            })),
            s.tree ? el("details", {}, el("summary", {}, "界面树快照"),
              el("pre", {}, s.tree.slice(0, 4000))) : null,
          )) : el("div", { class: "empty" }, "暂无步骤记录")),
    ),
  );
}

// ---- Lessons ----------------------------------------------------------

async function renderLessons() {
  const lessons = await api("/api/lessons");
  $view.replaceChildren(
    el("h1", {}, "经验教训"),
    el("p", { class: "muted" },
      "经验由触发情形、应对动作与类型组成，只有带证据的才会保存。三种注入模式：关闭 / 只记录不注入 / 注入。"),
    el("div", { class: "panel" },
      el("h2", {}, "新增经验"),
      el("div", { class: "grid" },
        el("div", {}, el("label", { class: "label" }, "产品"), el("input", { id: "ls-product" })),
        el("div", {}, el("label", { class: "label" }, "功能"), el("input", { id: "ls-feature" })),
        el("div", {}, el("label", { class: "label" }, "类型"),
          el("select", { id: "ls-kind" },
            ["reuse", "avoid", "verify"].map(k => el("option", { value: k }, k)))),
        el("div", {}, el("label", { class: "label" }, "注入模式"),
          el("select", { id: "ls-mode" },
            ["record_only", "inject", "off"].map(k => el("option", { value: k }, k)))),
      ),
      el("label", { class: "label" }, "触发情形"), el("input", { id: "ls-trigger" }),
      el("label", { class: "label" }, "应对动作"), el("input", { id: "ls-action" }),
      el("label", { class: "label" }, "证据（JSON 数组，如 [{\"evidence_type\":\"defect\",\"evidence_id\":1}]）"),
      el("textarea", { id: "ls-evidence", placeholder: '[{"evidence_type":"defect","evidence_id":1}]' }),
      el("div", { style: "margin-top:10px" },
        el("button", { class: "primary", onclick: async () => {
          const v = id => document.getElementById(id).value.trim();
          let evidence;
          try { evidence = JSON.parse(v("ls-evidence")); }
          catch { return toast("证据 JSON 格式错误"); }
          try {
            await api("/api/lessons", { method: "POST", body: {
              product: v("ls-product"), feature: v("ls-feature"), kind: v("ls-kind"),
              inject_mode: v("ls-mode"), trigger: v("ls-trigger"), action: v("ls-action"),
              evidence,
            } });
            toast("经验已保存"); renderLessons();
          } catch (err) { fail(err); }
        } }, "保存经验")),
    ),
    el("div", { class: "panel" },
      el("h2", {}, "已有经验"),
      table(["ID", "范围", "类型", "触发情形", "应对动作", "注入模式", "证据数", "模式切换"],
        lessons.map(l => [l.id, `${l.product || "*"} / ${l.feature || "*"}`, l.kind,
          l.trigger, l.action, statusBadge(l.inject_mode), l.evidence.length,
          el("select", { onchange: async e => {
            await api(`/api/lessons/${l.id}`, { method: "PATCH",
              body: { inject_mode: e.target.value } });
            toast("注入模式已更新");
          } }, ["off", "record_only", "inject"].map(m =>
            el("option", { value: m, selected: m === l.inject_mode }, m))),
        ])),
    ),
  );
}

// ---- Templates & knowledge -------------------------------------------

async function renderTemplates() {
  const [templates, knowledge] = await Promise.all([api("/api/templates"), api("/api/skills")]);
  $view.replaceChildren(
    el("h1", {}, "模板与知识"),
    el("div", { class: "panel" },
      el("h2", {}, "任务模板"),
      table(["名称", "说明", "目标", "维度", "预算"],
        templates.map(t => [t.name, t.description, t.goal,
          (t.dimensions || []).join(", "), el("span", { class: "mono" }, JSON.stringify(t.budget))])),
    ),
    el("div", { class: "panel" },
      el("h2", {}, "保存新模板"),
      el("div", { class: "grid" },
        el("div", {}, el("label", { class: "label" }, "名称"), el("input", { id: "tp-name" })),
        el("div", {}, el("label", { class: "label" }, "目标"), el("input", { id: "tp-goal" })),
        el("div", {}, el("label", { class: "label" }, "维度（逗号分隔）"), el("input", { id: "tp-dims", value: "smoke,invariant" })),
      ),
      el("label", { class: "label" }, "说明"), el("input", { id: "tp-desc" }),
      el("div", { style: "margin-top:10px" },
        el("button", { class: "primary", onclick: async () => {
          const v = id => document.getElementById(id).value.trim();
          try {
            await api("/api/templates", { method: "POST", body: {
              name: v("tp-name"), goal: v("tp-goal"), description: v("tp-desc"),
              dimensions: v("tp-dims").split(",").map(s => s.trim()).filter(Boolean),
            } });
            toast("模板已保存"); renderTemplates();
          } catch (err) { fail(err); }
        } }, "保存模板")),
    ),
    el("div", { class: "split" },
      el("div", { class: "panel" }, el("h2", {}, "技能"),
        table(["名称", "说明", "所需 MCP"],
          knowledge.skills.map(s => [s.name, s.description, (s.required_mcp || []).join(", ")]))),
      el("div", { class: "panel" }, el("h2", {}, "MCP 服务（延迟加载）"),
        table(["名称", "说明", "状态"],
          knowledge.mcp.map(m => [m.name, m.description,
            badge(m.enabled ? "已登记" : "未启用", m.enabled ? "ok" : "")]))),
    ),
  );
}

navigate();

// WebProbe management UI — 项目 → 站点 → 案例集.
// Vanilla JS, no build step. All text from crawled sites goes through textContent.

const $view = document.getElementById("view");
const $crumbs = document.getElementById("crumbs");
let pollTimer = null;

// ------------------------------------------------------------------ helpers

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "value") node.value = v;
    else if (k === "selected" || k === "disabled" || k === "checked") node[k] = !!v;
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
  if (res.status === 204) return null;
  const isJson = res.headers.get("content-type")?.includes("json");
  const data = isJson ? await res.json() : null;
  if (!res.ok) {
    const detail = data?.detail;
    const err = new Error(typeof detail === "string" ? detail
      : Array.isArray(detail) ? detail.map((d) => d.msg).join("；") : `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return data;
}

const STATUS_LABEL = {
  idle: "未探索", exploring: "探索中", ready: "就绪", running: "运行中", error: "出错",
  draft: "草稿", approved: "已通过", rejected: "已拒绝", defect_candidate: "待裁决缺陷",
  needs_review: "需复审", quarantine: "隔离", active: "生效",
  candidate: "待裁决", proposed: "待审", applied: "已应用", confirmed: "确认缺陷", wont_fix: "暂不修复", false_positive: "误报",
  passed: "通过", failed: "失败", flaky: "Flaky", skipped: "跳过", quarantined: "隔离",
};
const STATUS_CLS = {
  ready: "ok", approved: "ok", active: "ok", passed: "ok",
  exploring: "warn", running: "warn", needs_review: "warn", quarantine: "warn",
  defect_candidate: "warn", candidate: "warn", proposed: "warn", applied: "ok", flaky: "warn", quarantined: "warn",
  error: "bad", rejected: "bad", confirmed: "bad", failed: "bad",
};

function badge(text, cls = "") {
  return el("span", { class: `tag ${cls}` }, text);
}
function statusBadge(s) {
  return badge(STATUS_LABEL[s] ?? s, STATUS_CLS[s] ?? "");
}
function isBusy(status) {
  return status === "exploring" || status === "running";
}

function table(headers, rows, onRowClick) {
  return el("table", {},
    el("thead", {}, el("tr", {}, headers.map((h) => el("th", {}, h)))),
    el("tbody", {}, rows.map((cells, i) => el("tr", {
      class: onRowClick ? "click" : "",
      onclick: onRowClick ? () => onRowClick(i) : null,
    }, cells.map((c) => el("td", {}, c))))),
  );
}

// Convert mixed children (nodes, strings, null/false) to DOM nodes. Passing a null
// straight to replaceChildren/append inserts the text "null" into the page.
function toNodes(children) {
  return children.flat()
    .filter((c) => c !== null && c !== undefined && c !== false)
    .map((c) => (c instanceof Node ? c : document.createTextNode(String(c))));
}

function appendAll(node, ...children) {
  node.append(...toNodes(children));
  return node;
}

function card(label, value) {
  return el("div", { class: "card" }, el("div", { class: "num" }, String(value)),
    el("div", { class: "label" }, label));
}

function errorBox(err) {
  const prefix = err.status === 409 ? "被拒绝：" : err.status === 400 ? "输入有误：" : "出错：";
  return el("div", { class: "error" }, prefix + err.message);
}

function setView(...nodes) {
  $view.replaceChildren(...toNodes(nodes));
}

function setCrumbs(...parts) {
  // parts: [label, href?]
  const nodes = [];
  parts.forEach(([label, href], i) => {
    if (i > 0) nodes.push(el("span", { class: "muted" }, " / "));
    nodes.push(href ? el("a", { href }, label) : el("span", {}, label));
  });
  $crumbs.replaceChildren(...toNodes(nodes));
}

// Run an async action; show errors inline in `msgBox`, re-render on success.
function action(msgBox, fn, { rerender = true } = {}) {
  return async () => {
    msgBox.replaceChildren();
    try {
      await fn();
      if (rerender) route();
    } catch (err) {
      msgBox.append(errorBox(err));
    }
  };
}

// ----------------------------------------------------------------- projects

async function viewProjects() {
  setCrumbs(["项目"]);
  const projects = await api("/api/projects");
  const msg = el("div");
  const name = el("input", { placeholder: "新项目名称", size: 30 });
  setView(
    el("h2", {}, "项目"),
    el("div", { class: "panel" },
      el("h3", {}, "新建项目"),
      el("div", { class: "toolbar" }, name,
        el("button", {
          class: "primary",
          onclick: action(msg, async () => {
            const p = await api("/api/projects", { method: "POST", body: { name: name.value } });
            location.hash = `#/p/${p.id}`;
          }, { rerender: false }),
        }, "创建")),
      msg),
    projects.length === 0
      ? el("div", { class: "banner" }, "还没有项目。创建一个项目，然后在其中添加站点。")
      : table(["项目", "站点数", "创建时间"],
        projects.map((p) => [p.name, p.sites, (p.created_at || "").replace("T", " ")]),
        (i) => { location.hash = `#/p/${projects[i].id}`; }),
  );
}

async function viewProject(pid) {
  const project = await api(`/api/projects/${pid}`);
  setCrumbs(["项目", "#/"], [project.name]);
  const sites = await api(`/api/projects/${pid}/sites`);
  const msg = el("div");
  setView(
    el("h2", {}, project.name),
    el("div", { class: "toolbar" },
      el("button", {
        class: "danger",
        onclick: async () => {
          if (!confirm(`删除项目「${project.name}」及其全部站点、案例集？此操作不可撤销。`)) return;
          await api(`/api/projects/${pid}`, { method: "DELETE" });
          location.hash = "#/";
        },
      }, "删除项目")),
    el("h3", {}, `站点（${sites.length}）`),
    sites.length === 0
      ? el("div", { class: "banner" }, "还没有站点。下方添加一个要测试的网站。")
      : table(["站点", "URL", "角色", "案例集"],
        sites.map((s) => [s.name, s.base_url, (s.roles || []).length || "无", s.suites]),
        (i) => { location.hash = `#/p/${pid}/s/${sites[i].id}`; }),
    siteForm(pid, msg),
    msg,
  );
}

function parseRoles(text) {
  // one role per line: name | username | PASSWORD_ENV | landing
  return text.split("\n").map((l) => l.trim()).filter(Boolean).map((line) => {
    const [name = "", username = "", password_env = "", landing = "/"] = line.split("|").map((s) => s.trim());
    return { name, username, password_env, landing };
  });
}
function formatRoles(roles) {
  return (roles || []).map((r) => [r.name, r.username, r.password_env, r.landing].join(" | ")).join("\n");
}

function siteForm(pid, msg) {
  const name = el("input", { placeholder: "站点名称，如：电商后台", size: 30 });
  const url = el("input", { placeholder: "https://example.com", size: 40 });
  const roles = el("textarea", { placeholder: "可选，每行一个角色：name | username | 密码环境变量名 | 落地页\n例：admin | admin@shop.test | SHOP_ADMIN_PASSWORD | /admin" });
  return el("div", { class: "panel" },
    el("h3", {}, "添加站点"),
    el("div", { class: "grid2" },
      el("div", {}, el("label", {}, "名称"), name),
      el("div", {}, el("label", {}, "URL"), url)),
    el("div", {}, el("label", {}, "登录角色（可选，密码不落盘，只填环境变量名）"), roles),
    el("div", { class: "toolbar" },
      el("button", {
        class: "primary",
        onclick: action(msg, async () => {
          const s = await api(`/api/projects/${pid}/sites`, {
            method: "POST",
            body: { name: name.value, base_url: url.value, roles: parseRoles(roles.value) },
          });
          location.hash = `#/p/${pid}/s/${s.id}`;
        }, { rerender: false }),
      }, "添加站点")));
}

// -------------------------------------------------------------------- sites

function environmentsPanel(pid, sid, envs) {
  const base = `/api/projects/${pid}/sites/${sid}`;
  const msg = el("div");
  const rows = envs.map((e) => [
    e.name, e.base_url,
    e.read_only ? badge("只读", "warn") : badge("可写"),
    e.name === "default" ? "—" : el("button", {
      class: "danger",
      onclick: action(msg, () => api(`${base}/environments/${encodeURIComponent(e.name)}`, { method: "DELETE" })),
    }, "删除"),
  ]);
  const name = el("input", { placeholder: "环境名，如 staging", size: 14 });
  const url = el("input", { placeholder: "https://staging.example.com", size: 34 });
  const ro = el("input", { type: "checkbox" });
  return el("div", { class: "panel" },
    el("h3", {}, "环境"),
    el("p", { class: "muted" }, "只读环境下，任何非 GET 请求都会被拦截，适合生产环境。"),
    table(["环境", "地址", "模式", ""], rows),
    el("h3", {}, "添加环境"),
    el("div", { class: "toolbar" }, name, url,
      el("label", { style: "display:inline;margin:0" }, ro, " 只读"),
      el("button", {
        class: "primary",
        onclick: action(msg, () => api(`${base}/environments`, {
          method: "POST",
          body: { name: name.value, base_url: url.value, read_only: ro.checked },
        })),
      }, "添加")),
    msg);
}

async function viewSite(pid, sid) {
  const [project, site, suites, envs] = await Promise.all([
    api(`/api/projects/${pid}`),
    api(`/api/projects/${pid}/sites/${sid}`),
    api(`/api/projects/${pid}/sites/${sid}/suites`),
    api(`/api/projects/${pid}/sites/${sid}/environments`),
  ]);
  setCrumbs(["项目", "#/"], [project.name, `#/p/${pid}`], [site.name]);
  const msg = el("div");

  const name = el("input", { value: site.name, size: 30 });
  const url = el("input", { value: site.base_url, size: 40 });
  const roles = el("textarea", { value: formatRoles(site.roles) });
  roles.value = formatRoles(site.roles);

  const suiteName = el("input", { placeholder: "案例集名称，如：下单流程", size: 30 });
  const instructions = el("textarea", {
    placeholder: "描述要测试什么，每行一条，例如：\n用户可以搜索商品并进入详情页\n购物车数量不能为负数\n普通用户访问 /admin 应被拒绝",
  });

  setView(
    el("h2", {}, site.name, " ", el("span", { class: "muted" }, site.base_url)),
    environmentsPanel(pid, sid, envs),
    el("div", { class: "panel" },
      el("h3", {}, "站点设置"),
      el("div", { class: "grid2" },
        el("div", {}, el("label", {}, "名称"), name),
        el("div", {}, el("label", {}, "URL"), url)),
      el("div", {}, el("label", {}, "登录角色"), roles),
      el("div", { class: "toolbar" },
        el("button", {
          onclick: action(msg, () => api(`/api/projects/${pid}/sites/${sid}`, {
            method: "PATCH",
            body: { name: name.value, base_url: url.value, roles: parseRoles(roles.value) },
          }), { rerender: false }),
        }, "保存设置"),
        el("button", {
          class: "danger",
          onclick: async () => {
            if (!confirm(`删除站点「${site.name}」及其全部案例集？`)) return;
            await api(`/api/projects/${pid}/sites/${sid}`, { method: "DELETE" });
            location.hash = `#/p/${pid}`;
          },
        }, "删除站点")),
      msg),
    el("h3", {}, `案例集（${suites.length}）`),
    suites.length === 0
      ? el("div", { class: "banner" }, "还没有案例集。写一段测试说明，让 AI 探索并生成用例。")
      : table(["案例集", "状态", "说明", "更新时间"],
        suites.map((s) => [s.name, statusBadge(s.status), s.message || "—",
          (s.updated_at || "").replace("T", " ")]),
        (i) => { location.hash = `#/p/${pid}/s/${sid}/c/${suites[i].id}`; }),
    el("div", { class: "panel" },
      el("h3", {}, "新建案例集"),
      el("div", {}, el("label", {}, "名称"), suiteName),
      el("div", {}, el("label", {}, "测试说明（每行一条，AI 会据此探索并生成用例）"), instructions),
      el("div", { class: "toolbar" },
        el("button", {
          class: "primary",
          onclick: action(msg, async () => {
            const s = await api(`/api/projects/${pid}/sites/${sid}/suites`, {
              method: "POST", body: { name: suiteName.value, instructions: instructions.value },
            });
            location.hash = `#/p/${pid}/s/${sid}/c/${s.id}`;
          }, { rerender: false }),
        }, "创建并保存"))),
  );
}

// ------------------------------------------------------------------- suites

const SUITE_TABS = [["cases", "案例"], ["defects", "缺陷"], ["heal", "自愈提案"], ["runs", "运行"], ["instructions", "测试说明"]];

async function viewSuite(pid, sid, suid, tab = "cases") {
  const base = `/api/projects/${pid}/sites/${sid}/suites/${suid}`;
  const [project, site, suite, envs] = await Promise.all([
    api(`/api/projects/${pid}`),
    api(`/api/projects/${pid}/sites/${sid}`),
    api(base),
    api(`/api/projects/${pid}/sites/${sid}/environments`),
  ]);
  suite.environments = envs;
  setCrumbs(["项目", "#/"], [project.name, `#/p/${pid}`],
    [site.name, `#/p/${pid}/s/${sid}`], [suite.name]);

  const header = el("div", { class: "panel" },
    el("div", { class: "toolbar" },
      el("strong", {}, suite.name), statusBadge(suite.status),
      el("span", { class: "muted" }, suite.message || "")),
    suiteSummary(suite),
    suiteActions(pid, sid, suid, suite),
  );
  const tabBar = el("nav", { class: "tabs" }, SUITE_TABS.map(([key, label]) =>
    el("a", {
      href: `#/p/${pid}/s/${sid}/c/${suid}/${key === "cases" ? "" : key}`,
      class: key === tab ? "active" : "",
    }, label)));

  let progressPanel = null;
  if (isBusy(suite.status)) {
    const events = await api(`${base}/events?limit=30`);
    progressPanel = el("div", { class: "panel" }, el("h3", {}, "进度"),
      el("pre", {}, events.map((e) => `${(e.at || "").slice(11, 19)}  ${e.message}`).join("\n")
        || "等待开始…"));
  }

  const body = el("div");
  setView(el("h2", {}, "案例集"), header, progressPanel, tabBar, body);

  if (tab === "defects") await renderDefects(body, base, suite);
  else if (tab === "heal") await renderHeal(body, base);
  else if (tab === "runs") await renderRuns(body, pid, sid, suid);
  else if (tab === "instructions") renderInstructions(body, base, suite);
  else await renderCases(body, pid, sid, suid, base, suite);

  if (isBusy(suite.status)) {
    pollTimer = setTimeout(route, 2500);
  }
}

function suiteSummary(suite) {
  const q = suite.review_quality || {};
  const cov = suite.coverage || { covered: 0, total: 0 };
  return el("div", { class: "cards" },
    card("用例", q.specs_total ?? 0),
    card("已通过", q.specs_approved ?? 0),
    card("待填期望值", q.specs_pending_expectation ?? 0),
    card("待裁决缺陷", suite.defects_pending ?? 0),
    card("测试说明覆盖", `${cov.covered} / ${cov.total}`),
    card("页面节点", suite.model?.nodes ?? "—"),
    suite.latest_run
      ? card("最近运行", `✓${suite.latest_run.passed} ✗${suite.latest_run.failed}`)
      : card("最近运行", "—"),
  );
}

function suiteActions(pid, sid, suid, suite) {
  const base = `/api/projects/${pid}/sites/${sid}/suites/${suid}`;
  const msg = el("div");
  const busy = isBusy(suite.status);
  const hasApproved = (suite.cases_by_status?.approved ?? 0) + (suite.cases_by_status?.active ?? 0) > 0;
  const firstRun = !suite.model;
  const envSel = el("select", {}, (suite.environments || [{ name: suite.environment }]).map((e) =>
    el("option", { value: e.name, selected: e.name === suite.environment },
      `${e.name}${e.read_only ? "（只读）" : ""}`)));
  const withEnv = () => ({ environment: envSel.value });
  return el("div", {},
    el("div", { class: "toolbar" },
      el("label", { style: "display:inline;margin:0" }, "环境 "), envSel,
      isBusy(suite.status)
        ? el("button", { class: "danger", onclick: action(msg, () => api(`${base}/cancel`, { method: "POST" })) },
          suite.status === "running" ? "取消运行" : "取消探索")
        : null,
      el("button", {
        class: "primary", disabled: busy,
        onclick: action(msg, () => api(`${base}/explore`, { method: "POST", body: withEnv() })),
      }, firstRun ? "开始探索并生成用例" : "重新探索"),
      el("button", {
        disabled: busy || !hasApproved,
        title: hasApproved ? "" : "先在“案例”中通过至少一条用例",
        onclick: action(msg, () => api(`${base}/run`, { method: "POST", body: withEnv() })),
      }, "运行已通过用例"),
      busy ? el("span", { class: "muted" }, "任务进行中，页面会自动刷新…") : null),
    msg);
}

async function renderCases(body, pid, sid, suid, base, suite) {
  const status = sessionStorage.getItem("caseStatus") || "";
  const lane = sessionStorage.getItem("caseLane") || "";
  const q = new URLSearchParams();
  if (status) q.set("status", status);
  if (lane) q.set("lane", lane);
  const msg = el("div");
  const cases = await api(`${base}/cases?${q}`);
  const defectsPending = suite.defects_pending ?? 0;

  const statusSel = el("select", {
    onchange: (e) => { sessionStorage.setItem("caseStatus", e.target.value); route(); },
  }, ["", "draft", "approved", "rejected", "defect_candidate", "needs_review", "active"]
    .map((s) => el("option", { value: s, selected: s === status }, s ? STATUS_LABEL[s] : "全部状态")));
  const laneSel = el("select", {
    onchange: (e) => { sessionStorage.setItem("caseLane", e.target.value); route(); },
  }, [["", "全部泳道"], ["A", "A · 可批量通过"], ["B", "B · 需填期望值"], ["C", "C · 需人工判断"]]
    .map(([v, t]) => el("option", { value: v, selected: v === lane }, t)));

  appendAll(body, 
    defectsPending > 0
      ? el("div", { class: "banner" },
        `缺陷队列未清空（${defectsPending} 条）。用例评审已锁定，请先到“缺陷”裁决。`)
      : null,
    el("div", { class: "toolbar" }, statusSel, laneSel,
      el("button", {
        class: "primary", disabled: defectsPending > 0,
        onclick: action(msg, () => api(`${base}/cases/batch-approve`, {
          method: "POST", body: { by: "ui-batch" },
        })),
      }, "批量通过泳道 A")),
    msg,
    cases.length === 0
      ? el("div", { class: "banner" }, suite.model
        ? "没有符合条件的用例。"
        : "还没有用例。点击上方“开始探索并生成用例”。")
      : table(["ID", "标题", "状态", "泳道", "期望值", "优先级", "风险", "需求"],
        cases.map((c) => [
          c.id, c.title, statusBadge(c.status), c.lane,
          `${c.observed_filled} / ${c.observed_total}`, c.priority, c.risk,
          (c.requirements || []).join(", ") || "—",
        ]),
        (i) => { location.hash = `#/p/${pid}/s/${sid}/c/${suid}/k/${cases[i].id}`; }),
  );
}

async function renderDefects(body, base, suite) {
  const defects = await api(`${base}/defects`);
  const msg = el("div");
  appendAll(body, msg);
  if (defects.length === 0) {
    appendAll(body, el("div", { class: "banner" }, "没有缺陷候选。"));
    return;
  }
  for (const d of defects) {
    const reason = el("input", { placeholder: "裁决理由", size: 40 });
    const resolve = (a) => action(msg, () => api(`${base}/defects/${encodeURIComponent(d.id)}/resolve`, {
      method: "POST", body: { action: a, reason: reason.value, by: "ui" },
    }));
    appendAll(body, el("div", { class: "panel" },
      el("div", {}, el("strong", {}, d.title), " ", statusBadge(d.status), " ", badge(d.source)),
      el("div", { class: "muted" }, [d.url, d.spec_id ? `用例 ${d.spec_id}` : null].filter(Boolean).join(" · ")),
      d.detail ? el("div", {}, d.detail) : null,
      d.evidence ? el("pre", {}, d.evidence) : null,
      d.repro_steps?.length ? el("ol", {}, d.repro_steps.map((r) => el("li", {}, r))) : null,
      d.status === "candidate"
        ? el("div", { class: "toolbar" }, reason,
          el("button", { class: "primary", onclick: resolve("confirm") }, "确认为缺陷"),
          el("button", { onclick: resolve("wont-fix") }, "暂不修复"),
          el("button", { onclick: resolve("false-positive") }, "误报"))
        : el("div", { class: "muted" }, `裁决理由：${d.resolution_reason || "—"}`)));
  }
}

async function renderHeal(body, base) {
  const proposals = await api(`${base}/heal`);
  const msg = el("div");
  appendAll(body, el("p", { class: "muted" },
    "选择器漂移时，系统提出的定位器修改。只有你接受后才会写入测试文件；接受后需要重新运行才能确认修复有效。"));
  appendAll(body, msg);
  if (proposals.length === 0) {
    appendAll(body, el("div", { class: "banner" }, "没有自愈提案。"));
    return;
  }
  for (const p of proposals) {
    const reason = el("input", { placeholder: "拒绝理由", size: 40 });
    const decide = (kind, payload) => action(msg, () => api(
      `${base}/heal/${encodeURIComponent(p.id)}/${kind}`, { method: "POST", body: payload }));
    appendAll(body, el("div", { class: "panel" },
      el("div", {}, el("strong", {}, p.id), " ", p.spec_id, " ", statusBadge(p.status),
        " ", el("span", { class: "muted" }, p.element_ref)),
      el("pre", {}, `- ${p.old_locator}\n+ ${p.new_locator}`),
      p.reason ? el("div", { class: "muted" }, `拒绝理由：${p.reason}`) : null,
      p.status === "proposed"
        ? el("div", { class: "toolbar" }, reason,
          el("button", { class: "primary", onclick: decide("accept", { by: "ui" }) }, "接受并应用"),
          el("button", { onclick: decide("reject", { reason: reason.value }) }, "拒绝"))
        : null));
  }
}

async function renderRuns(body, pid, sid, suid) {
  const runs = await api(`/api/projects/${pid}/sites/${sid}/suites/${suid}/runs`);
  if (runs.length === 0) {
    appendAll(body, el("div", { class: "banner" }, "还没有运行记录。通过用例后点击“运行已通过用例”。"));
    return;
  }
  appendAll(body, table(["运行", "通过", "失败", "Flaky", "总数", "耗时(s)", "报告"],
    runs.map((r) => [
      r.run_id, r.passed ?? "—", r.failed ? badge(String(r.failed), "bad") : "0",
      r.flaky ?? "—", r.total ?? "—", r.duration_s?.toFixed?.(1) ?? "—",
      r.has_report ? "✓" : "—",
    ]),
    (i) => { location.hash = `#/p/${pid}/s/${sid}/c/${suid}/r/${runs[i].run_id}`; }));
}

function renderInstructions(body, base, suite) {
  const msg = el("div");
  const text = el("textarea", { value: suite.instructions, style: "min-height:180px" });
  text.value = suite.instructions;
  appendAll(body, 
    el("p", { class: "muted" }, "修改测试说明会更新需求编号（R-001…）。已生成用例的需求关联不会自动重算，需要时请重新探索。"),
    text,
    el("div", { class: "toolbar" },
      el("button", {
        class: "primary",
        onclick: action(msg, () => api(base, { method: "PATCH", body: { instructions: text.value } })),
      }, "保存测试说明")),
    msg,
  );
}

// -------------------------------------------------------------------- case

async function viewCase(pid, sid, suid, cid) {
  const base = `/api/projects/${pid}/sites/${sid}/suites/${suid}`;
  const [project, site, suite, c] = await Promise.all([
    api(`/api/projects/${pid}`),
    api(`/api/projects/${pid}/sites/${sid}`),
    api(base),
    api(`${base}/cases/${encodeURIComponent(cid)}`),
  ]);
  setCrumbs(["项目", "#/"], [project.name, `#/p/${pid}`], [site.name, `#/p/${pid}/s/${sid}`],
    [suite.name, `#/p/${pid}/s/${sid}/c/${suid}`], [c.id]);
  const msg = el("div");
  const caseUrl = `${base}/cases/${encodeURIComponent(c.id)}`;
  const editable = ["draft", "needs_review", "rejected", "defect_candidate"].includes(c.status);
  const reviewable = editable;

  const title = el("input", { value: c.title, size: 50 });
  const priority = el("select", {}, ["P0", "P1", "P2"].map((p) => el("option", { value: p, selected: p === c.priority }, p)));
  const risk = el("select", {}, ["green", "yellow", "red"].map((r) => el("option", { value: r, selected: r === c.risk }, r)));
  const reason = el("textarea", { placeholder: "拒绝理由（必填）" });

  const assertions = c.assertions.map((a) => {
    const observed = a.source === "observed";
    const input = el("input", { value: a.expect ?? "", placeholder: "期望值", size: 30 });
    const fillBtn = el("button", {
      disabled: !observed || a.is_frozen || !reviewable,
      onclick: action(msg, () => api(`${caseUrl}/assertions/${a.assertion_id}/fill`, {
        method: "POST", body: { expect: input.value, by: "ui" },
      })),
    }, "保存期望值");
    const acceptBtn = observed && a.suggested_expect && !a.is_frozen && reviewable
      ? el("button", {
        class: "primary",
        onclick: action(msg, () => api(`${caseUrl}/assertions/${a.assertion_id}/accept-suggestion`, {
          method: "POST", body: { by: "ui" },
        })),
      }, `采纳建议：${a.suggested_expect}`)
      : null;
    return [
      a.assertion_id, a.kind, a.source, a.target || "—",
      observed
        ? el("div", {}, el("div", { class: "muted" }, `观察值：${a.observed ?? "—"}`),
          el("div", { class: "muted" }, a.question ? `问题：${a.question}` : ""),
          acceptBtn ? el("div", { class: "muted" },
            `AI 建议依据：${a.suggestion_basis || "—"}（这只是记录应用当前行为，不代表行为正确）`) : null,
          acceptBtn, acceptBtn ? el("br") : null,
          input, " ", fillBtn)
        : (a.expect ?? a.expect_not ?? "—"),
      a.is_frozen ? badge("frozen", "warn") : "",
    ];
  });

  setView(
    el("h2", {}, c.id, " ", statusBadge(c.status)),
    el("div", { class: "panel" },
      c.status_reason ? el("div", { class: "muted" }, `状态说明：${c.status_reason}`) : null,
      el("div", { class: "grid2" },
        el("div", {}, el("label", {}, "标题"), title),
        el("div", {},
          el("label", {}, "优先级 / 风险"), el("div", { class: "toolbar" }, priority, risk))),
      el("div", { class: "muted" }, `需求：${(c.requirements || []).join(", ") || "—"}`),
      el("div", { class: "toolbar" },
        el("button", {
          onclick: action(msg, () => api(caseUrl, {
            method: "PATCH",
            body: { title: title.value, priority: priority.value, risk: risk.value },
          })),
        }, "保存信息"))),
    el("h3", {}, "步骤"),
    table(["#", "动作", "节点", "元素", "值"],
      c.steps.map((st, i) => [i + 1, st.action, st.node || "—", st.element || "—", st.value || "—"])),
    el("h3", {}, "断言"),
    table(["ID", "类型", "来源", "目标", "期望 / 观察", "冻结"], assertions),
    el("h3", {}, "评审"),
    el("div", { class: "toolbar" },
      el("button", {
        class: "primary", disabled: !reviewable,
        onclick: action(msg, () => api(`${caseUrl}/approve`, { method: "POST", body: { by: "ui" } })),
      }, "通过"),
      el("button", {
        disabled: !reviewable,
        onclick: action(msg, () => api(`${caseUrl}/reject`, { method: "POST", body: { reason: reason.value } })),
      }, "拒绝")),
    reason,
    el("div", { class: "toolbar", style: "margin-top:16px" },
      el("button", {
        class: "danger",
        onclick: async () => {
          if (!confirm(`删除用例 ${c.id}？`)) return;
          await api(caseUrl, { method: "DELETE" });
          location.hash = `#/p/${pid}/s/${sid}/c/${suid}`;
        },
      }, "删除用例")),
    msg,
  );
}

// --------------------------------------------------------------------- run

async function viewRun(pid, sid, suid, rid) {
  const base = `/api/projects/${pid}/sites/${sid}/suites/${suid}`;
  const [project, site, suite, run, report, cmp] = await Promise.all([
    api(`/api/projects/${pid}`),
    api(`/api/projects/${pid}/sites/${sid}`),
    api(base),
    api(`${base}/runs/${encodeURIComponent(rid)}`),
    api(`${base}/runs/${encodeURIComponent(rid)}/report`).catch(() => null),
    api(`${base}/runs/${encodeURIComponent(rid)}/compare`).catch(() => null),
  ]);
  const compareBlock = !cmp ? null : cmp.has_baseline === false
    ? el("div", { class: "banner" }, "没有更早的运行可供对比。")
    : el("div", { class: "panel" },
      el("h3", {}, `相对 ${cmp.baseline_run} 的变化`),
      el("div", { class: "cards" },
        card("新增失败（回归）", cmp.regressed.length),
        card("已修复", cmp.fixed.length),
        card("持续失败", cmp.still_failing.length),
        card("新增用例", cmp.added.length),
        card("已移除用例", cmp.removed.length)),
      cmp.regressed.length ? el("div", {}, el("strong", {}, "回归："), cmp.regressed.map((id) => badge(id, "bad"))) : null,
      cmp.fixed.length ? el("div", {}, el("strong", {}, "已修复："), cmp.fixed.map((id) => badge(id, "ok"))) : null,
      cmp.still_failing.length ? el("div", {}, el("strong", {}, "持续失败："), cmp.still_failing.map((id) => badge(id, "warn"))) : null);
  setCrumbs(["项目", "#/"], [project.name, `#/p/${pid}`], [site.name, `#/p/${pid}/s/${sid}`],
    [suite.name, `#/p/${pid}/s/${sid}/c/${suid}/runs`], [rid]);
  setView(
    el("h2", {}, rid),
    compareBlock,
    el("div", { class: "cards" },
      card("通过", run.outcomes.filter((o) => o.outcome === "passed").length),
      card("失败", run.outcomes.filter((o) => o.outcome === "failed").length),
      card("Flaky", run.outcomes.filter((o) => o.outcome === "flaky").length),
      card("耗时 (s)", run.duration_s.toFixed(1))),
    el("h3", {}, "用例结果"),
    table(["用例", "结果", "尝试", "信息"],
      run.outcomes.map((o) => [
        o.spec_id, statusBadge(o.outcome), o.attempts?.length ?? "—",
        el("span", { class: "muted" }, (o.message || "").slice(0, 200)),
      ])),
    report
      ? el("div", {}, el("h3", {}, "报告"), el("pre", {}, JSON.stringify(report, null, 2)))
      : el("div", { class: "banner" }, "没有 report.json。"),
  );
}

// ------------------------------------------------------------------ router

function parseHash() {
  const parts = (location.hash || "#/").slice(2).split("/").filter(Boolean).map(decodeURIComponent);
  // p/:pid [s/:sid [c/:suid [k/:cid | r/:rid | tab]]]
  const r = { };
  for (let i = 0; i < parts.length; i += 2) {
    const key = parts[i], val = parts[i + 1];
    if (key === "p") r.pid = val;
    else if (key === "s") r.sid = val;
    else if (key === "c") r.suid = val;
    else if (key === "k") r.cid = val;
    else if (key === "r") r.rid = val;
    else if (key === "tab") r.tab = val;
  }
  // bare tab segment after suite: #/p/x/s/y/c/z/defects
  const last = parts[parts.length - 1];
  if (r.suid && r.cid === undefined && r.rid === undefined && parts.length % 2 === 1 && last) {
    r.tab = last;
  }
  return r;
}

async function route() {
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  const r = parseHash();
  try {
    if (r.rid) await viewRun(r.pid, r.sid, r.suid, r.rid);
    else if (r.cid) await viewCase(r.pid, r.sid, r.suid, r.cid);
    else if (r.suid) await viewSuite(r.pid, r.sid, r.suid, r.tab || "cases");
    else if (r.sid) await viewSite(r.pid, r.sid);
    else if (r.pid) await viewProject(r.pid);
    else await viewProjects();
  } catch (err) {
    setView(el("h2", {}, "加载失败"), errorBox(err));
  }
}

window.addEventListener("hashchange", route);
route();

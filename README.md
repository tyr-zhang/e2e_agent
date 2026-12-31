# WebProbe

AI 驱动的端到端测试平台。给出一个 URL 和几段测试说明，AI 探索应用并提出测试用例；
你审核后，平台把用例编译成标准 Playwright（pytest）代码，执行、归因、出报告，并可作为 CI 门禁。

- **AI 提议，人决定**：用例、期望值建议、自愈补丁都是提案，未经你确认不会生效。
- **运行不依赖 LLM**：LLM 只在探索和生成时调用，执行是确定性的代码，每次运行零 token。
- **产物可导出**：生成的测试是普通 pytest-playwright 文件，可以进 Git。

## 快速开始

```bash
uv sync
uv run playwright install chromium
uv run webprobe ui                      # 管理界面，默认 http://127.0.0.1:8765，工作区 ./workspace
```

在界面里：**创建项目 → 添加站点（URL、登录角色）→ 新建案例集（每行一条测试说明）→ 开始探索 → 审核 → 运行**。

### 内置演示

```bash
uv run webprobe demo --project demo_out   # 对内置靶站跑完整流水线
uv run pytest                             # 单元测试 + 端到端测试
```

## 层级

```
工作区 ./workspace
 └─ 项目
     └─ 站点（URL、角色、环境）
         └─ 案例集（测试说明 → 探索 → 用例 → 运行 → 报告）
```

- **环境**：站点默认环境之外可以添加 staging、prod 等，选择环境后再探索或运行。
- **只读环境**：标记为只读后，除登录请求外的任何非 GET/HEAD/OPTIONS 请求都会被网络层拦截，黄色（会写数据）操作按红色处理。生产环境建议设为只读；登录放行路径可在 `danger_rules.yaml` 的 `read_only_exempt_paths` 中调整。
- **角色**：只填写密码的环境变量名（如 `SHOP_ADMIN_PASSWORD`），密码不落盘。

## 审核闸门

- observed（只能由观察得出的）断言必须由人填写期望值，或采纳 AI 给出的建议。建议只是记录应用当前行为，不代表行为正确。
- 缺陷候选未裁决时，用例不能通过。
- 规划器不能预填 observed 断言的期望值（schema 层强制）。

## 自愈提案

选择器漂移时，系统提出定位器修改，放在"自愈提案"标签页。接受后才写入测试文件，
且只改定位器那一行，不触碰断言。接受后需要重新运行才能确认修复有效。

## CI 门禁

```bash
uv run webprobe ci -w workspace \
  --project-id <pid> --site-id <sid> --suite-id <suid> \
  --environment staging \
  --junit results.xml --summary summary.md
```

| 退出码 | 含义 |
|---|---|
| `0` | 所有已通过用例都通过（已知问题不计入） |
| `1` | 有已通过用例失败或 flaky（`--allow-flaky` 可放过 flaky） |
| `2` | 无法判定：环境不存在、没有已通过用例、运行不完整或被取消 |

退出码 `2` 不会被当作通过，避免空跑的流水线变绿。

GitHub Actions 示例：

```yaml
- run: uv run webprobe ci -w workspace --project-id $PID --site-id $SID --suite-id $SUID \
        --junit results.xml --summary "$GITHUB_STEP_SUMMARY"
- uses: actions/upload-artifact@v4
  if: always()
  with: { name: webprobe-results, path: results.xml }
```

工作区需要随仓库或在 CI 中恢复；`workspace/` 默认被 `.gitignore` 忽略。

## 运行对比

每次运行与上一次运行逐条对比：**回归**（之前通过，现在失败）、**已修复**、**持续失败**、**新增 / 移除用例**。
回归应当优先看。

## 目录结构

```
webprobe/
  web/          管理界面（FastAPI + 原生 JS）
  workspace.py  项目 / 站点 / 案例集 的持久化
  jobs.py       后台探索与运行任务（可取消，写进度日志）
  explore/      AI 探索（BFS 由代码编排，模型只分析单页）
  plan/         用例规划
  review/       审核闸门（状态机与硬规则）
  codegen/      pytest-playwright 代码生成与 guardrail
  execute/      运行器（pytest 子进程）
  triage/       失败归因与自愈
  heal.py       自愈提案
  compare.py    运行对比
  ci.py         CI 门禁
  safety/       危险操作拦截
demo_target/    内置演示站点
tests/unit/     单元测试（不需要浏览器或网络）
tests/e2e/      端到端流水线测试（需要 Playwright）
```

## 推理后端

默认 `heuristic`（确定性规则，不调用模型，适合测试与离线开发）。设置 `WEBPROBE_REASONER=llm`
并提供 `OPENAI_API_KEY` 后使用真实模型探索与规划，会产生 API 费用。

## 已知限制

- **存储为 YAML 文件**，尚未迁移到数据库。同一工作区不适合多人同时编辑。
- **只生成 Python（pytest-playwright）代码**，没有 TypeScript 输出。
- **界面的视觉效果没有人工评估**：页面结构、标签切换、空值显示和控制台错误已用 Playwright 自动检查，但版式和配色仍需人看。
- **只读环境依赖浏览器层拦截**：写请求在浏览器中被中止并记为 critical 违规，测试因此失败。服务端仍应自己做权限控制，WebProbe 不替代它。
- **取消是协作式的**：探索在页面之间检查取消；运行会终止整个进程组（包括 Chromium），结果标记为"已中断"，不生成报告和自愈提案。

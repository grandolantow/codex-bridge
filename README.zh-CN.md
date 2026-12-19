<p align="center">
  <img src="assets/logo.svg" width="96" height="96" alt="Codex Bridge Logo" />
</p>

<h1 align="center">codex-bridge</h1>

<p align="center">
  <strong>带硬性预算熔断与热线程缓存复用的本地 MCP 桥接插件：让 Gemini（Antigravity / Gemini CLI）与 OpenAI Codex <code>app-server</code> 安全高效协同开发。</strong>
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a>
</p>

---

## 为什么需要 `codex-bridge`？

把 **Gemini**（长上下文全局架构、Diff 逐行把关、清晰的中文沟通）和 **OpenAI Codex**（跨多文件高速编码与连续自测闭环）组合起来效率极高——但如果直接用简单的 `codex exec` 壳子调，很容易因为冷启动丢缓存、内部套娃子代理或静默转扣点数，一夜把周额度打穿。

`codex-bridge` 基于零依赖 Python MCP 服务端直连 `codex app-server --stdio`，在协议层把所有防烧钱和提效能力做成硬机制：

- **热线程持久化（~95%–99% Prompt Cache 命中）**：复用常驻 `app-server` 线程而非每轮冷启；`codex_status` 自动提供 `reusable_threads` 的 50 分钟 KV 保鲜复用建议。
- **物理级硬熔断（发射前 + 执行中实时拦截）**：
  - 锁定 `service_tier="default"`（防止误继承 `priority` / `ultrafast` 高倍率档位）。
  - **周额度总红线**（默认 `80%`）+ **滚动 24 小时周额度增量上限**（默认 `+30%`）。
  - **零静默扣付费点数**：一旦遇到 100% 额度耗尽、`ordinaryUsageAllowed=false`、`spendControlReached=true` 或同窗口内 `credits.balance` 下降超过 `0.01`，立即硬停。
  - **软收尾提醒 → 幂等 `turn/interrupt`**：临近步数/工具/Token 上限时先发一次柔和 `turn/steer` 催促收尾，超线后精准中断并完整保留热线程缓存。
- **步数检查点 vs 额度硬红线分离**：区分防死循环的 `step_checkpoint`（Gemini 可检查进展、非死循环则自动续跑）与 `hard_budget_stop`（触及额度/积分/单轮 Token 红线，必须停下向用户确认）。
- **过期前自动热压缩 + 次日（24h）自动归档看门狗（0 LLM 调度开销）**：纯本地 Python 定时器，当单线程上下文 `>= 200K` 且闲置 `40–52 分钟` 时自动热压缩；对桥接创建的线程满 24h 后自动调用 `thread/archive` 保持 Codex Desktop 侧边栏清爽（跨重启持久化、永不碰用户自建会话），需要续聊或分叉审查时自动透明 `thread/unarchive` 恢复。
- **`/swarm` 单口 Coordinator 协同 + 一键预设口令**：内置 `hooks.json` + `scripts/pre_tool_guard.py` 物理拦截 Swarm Worker 直接调用 `codex_*`（需升级时在消息板 `@coordinator` 申请），把额度红线、逐波授权与共享资源锁收口到 Coordinator。支持一键口令 **`/swarm codex-bridge <任务>`**（或 **`/swarm @[plugin:codex-bridge] <任务>`**），首轮免追问同时拉起 Codex 长程主力与 `Gemini Helium (High)` 短程并行 Worker。
- **普通 HTML / 文档分工**：内置规则将日常普通 HTML（看板/可视化报告）与长文档编写/润色默认交给 `Gemini Helium (High)`（附数据/口径锁定护栏防数值漂移），PPT 类 HTML 仍由主力 Agent 制作初稿、定稿前可选交 `Helium High` 润色。
- **加固版 P1 事件桥（零轮询异步唤醒 + 完整不截断输出）**：
  - 通过原子事件文件（`<events_dir>/000001.json`）+ 内置 0-Token 后台监听脚本（`scripts/watch_codex_turn.py`），把 Codex 完成/需交互/触发护栏转化为原生异步唤醒，彻底消除反复轮询。
  - 完整不截断的 `agent_message` 与 `diff` 原子落盘至 `<events_dir>/result.json` 并附带 SHA-256 校验（`full_output_path`、`agent_message_truncated`）；内置终态白名单（未知状态 fail-closed 为 `protocol_error`）、支持 `request_id` 的事务化审批队列、后台 `interrupt_timeout` 定时器与死进程事件目录安全清理。
  - MCP stdio 服务端采用并发 `tools/call` 派发，运行中的 `codex_wait` 绝不阻塞 `codex_poll` / `codex_status` / `codex_steer` / `codex_interrupt`。
- **动态退避等待 `codex_wait`**：省略 `wait_seconds` 时按 `120s → 150s`（严格低于 180s MCP 硬超时）自动适配窗口，任务结束/需确认/触发护栏时毫秒级即时唤醒。
- **双向交互与只读分叉审查**：支持执行中插话纠偏（`codex_steer`）、转达审批/提问（`codex_respond`）以及从编码线程分叉出严格只读审查线程（`codex_fork_review`）。
- **可选 0-Token 本地集群监控（兼容 `npu-top` / 内置 GPU·NPU 缓存服务）**：默认关闭零干扰；开启 `fleet_monitor` 后自动对接本机 `npu-top` 或内置零依赖 [`scripts/fleet_monitor_server.py`](scripts/fleet_monitor_server.py)（`http://127.0.0.1:8788/api/agent/servers`，自动绕过企业 `HTTP_PROXY`），让 Gemini 与 Codex 0 Token 查卡，彻底杜绝 SSH 反复 `npu-smi`/`nvidia-smi` 轮询烧上下文。
- **零第三方依赖、全平台支持**：仅使用 Python 3.10+ 标准库，原生支持 **Windows**（内置 Win32 Job Object `KILL_ON_JOB_CLOSE` 防孤儿进程 + `unelevated` 沙箱 + npm shim 自动解析）、**macOS** 和 **Linux**。

---

## 整体架构

```text
用户  <--->  Gemini（Antigravity / Gemini CLI）
                │  架构统筹 · Diff 把关 · 预算闸门 · 沟通代理
                │  (MCP stdio JSON-RPC 2.0)
                ▼
        server/codex_bridge_mcp.py   (零外部依赖 · 并发 stdio 派发)
          ├── 周额度 / 24h 增量 / 付费点数硬熔断
          ├── 软收尾 steer + 执行中幂等 turn/interrupt
          ├── 加固版 P1 事件桥 (.codex_bridge_events/ + result.json)
          ├── 闲置 40–52m 热自动压缩看门狗 (0 LLM 开销)
          └── 本地账本 (.codex_bridge_ledger.jsonl)
                │  (JSON-RPC stdio)
                ▼
        codex app-server --stdio  (常驻热线程)
          ├── code 角色        (workspace-write，默认 medium)
          └── review/brainstorm (read-only，默认 high)
```

---

## 前置要求

1. **Python 3.10+**
2. 已安装并登录 **OpenAI Codex CLI**：
   ```bash
   npm install -g @openai/codex
   codex login
   codex --version
   ```
3. **Antigravity**（原生插件体验）或 **Gemini CLI**（或任意支持 MCP stdio 的客户端）。

---

## 快速安装（推荐运行交互式配置向导）

克隆仓库后运行安装脚本：脚本会自动检测本机 Python 和 Codex CLI，**先展示完整推荐配置，支持一键确认或逐项按需修改**（模型名、推理档位、周额度/24h 增量上限、自动压缩窗口等），然后自动安装到目标目录：

### Windows（PowerShell）
```powershell
git clone https://github.com/grandolantow/codex-bridge.git
cd codex-bridge
.\install.ps1
```

### macOS / Linux
```bash
git clone https://github.com/grandolantow/codex-bridge.git
cd codex-bridge
chmod +x install.sh
./install.sh
```

静默 / Agent 一键安装（直接采用全部推荐配置）：
```bash
python3 scripts/setup.py --yes --target antigravity-global
# 可选目标：antigravity-global / antigravity-workspace / gemini-cli / in-place

# Agent 一键安装并同时启用本地集群监控（自动探测已有 npu-top，无则自动配置内置零依赖 fleet_monitor_server.py 并生成启动脚本）：
python3 scripts/setup.py --yes --target antigravity-global --enable-fleet-monitor --fleet-url http://127.0.0.1:8788
```

### 手动安装方式

#### 方式 A：Antigravity 全局插件（推荐）
直接克隆到 `~/.gemini/config/plugins/codex-bridge`（或运行 `install.ps1` / `install.sh` 选 `1`）：
```bash
git clone https://github.com/grandolantow/codex-bridge.git ~/.gemini/config/plugins/codex-bridge
```
然后在 **Antigravity → Customizations → Plugins** 中确认 **Codex Bridge** 已开启即可。

> **Windows 提示**：仓库默认的 `mcp_config.json` 使用 `"command": "python3"`；在 Windows 上运行 `.\install.ps1` 会自动把你的真实 `python.exe` 路径与 Codex 启动命令写入已安装插件的 `mcp_config.json`。

#### 方式 B：Antigravity 项目级插件
运行 `python3 scripts/setup.py --target antigravity-workspace --workspace /你的项目路径`，将插件安装到 `<project>/.agents/plugins/codex-bridge/`。

#### 方式 C：Gemini CLI
运行 `python3 scripts/setup.py --target gemini-cli`，向导会自动把 `codex-bridge` 写入 `~/.gemini/settings.json`；也可以手动添加：
```json
{
  "mcpServers": {
    "codex-bridge": {
      "command": "python3",
      "args": ["-u", "/你的绝对路径/codex-bridge/server/codex_bridge_mcp.py"],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1"
      }
    }
  }
}
```
仓库根目录也附带了标准 `gemini-extension.json` 扩展清单。

### 0 Token 验收
安装完成后，在对话中直接问 Gemini：
> “用 `codex_status` 查一下当前 Codex 额度和桥接配置。”

---

## 推荐配置与自定义方式

配置生效优先级（从高到低）：
1. 单次 MCP 工具调用入参
2. 环境变量（`CODEX_BRIDGE_*`）
3. `codex_bridge.config.json`（依次查找 `$CODEX_BRIDGE_CONFIG` → `$PLUGIN_DATA/codex_bridge.config.json` → `<插件根目录>/codex_bridge.config.json`）
4. 内置推荐默认值（完整示例见 [`config.example.json`](config.example.json)）

| 配置项 | 推荐默认值 | 环境变量覆盖 | 说明 |
| :--- | :--- | :--- | :--- |
| `roles.code.model` / `effort` | `"latest"`（通过 `model/list` 自动解析最新模型） / `medium` | `CODEX_BRIDGE_CODE_MODEL` / `_EFFORT` | 主力编码角色（`workspace-write`），支持 `latest:<family>` 或指定模型 ID |
| `roles.review.model` / `effort` | `"latest"` / `high` | `CODEX_BRIDGE_REVIEW_MODEL` / `_EFFORT` | 分叉只读审查角色（`read-only`） |
| `roles.brainstorm.model` / `effort` | `"latest"` / `high` | `CODEX_BRIDGE_BRAINSTORM_MODEL` / `_EFFORT` | 疑难攻坚分析角色（`read-only`） |
| `limits.max_weekly_quota_pct` | `80.0` | `CODEX_BRIDGE_MAX_WEEKLY_QUOTA_PCT` | 周额度硬熔断线（%） |
| `limits.max_weekly_delta_24h_pct` | `20.0` | `CODEX_BRIDGE_MAX_WEEKLY_DELTA_24H_PCT` | 滚动 24 小时周额度增量上限（%） |
| `limits.max_turn_blended_tokens` | `500000` | `CODEX_BRIDGE_MAX_TURN_BLENDED_TOKENS` | 单轮未缓存输入+输出 Token 上限 |
| `limits.max_model_steps_by_role` | `code: 200`, `review/brainstorm: 120` | *(配置文件)* | 防死循环步数检查点 |
| `limits.max_tool_calls_by_role` | `code: 300`, `review/brainstorm: 200` | *(配置文件)* | 防死循环工具调用检查点 |
| `limits.review_auto_xhigh` | `true` | `CODEX_BRIDGE_REVIEW_AUTO_XHIGH` | 允许审查/攻坚角色在难题卡住时升级 `xhigh` |
| `disable_multi_agent` | `true` | `CODEX_BRIDGE_DISABLE_MULTI_AGENT` | 禁用 Codex 内部嵌套子代理，杜绝隐形暴耗 |
| `auto_compact.enabled` | `true`（`40–52m`, `>=200K`） | `CODEX_BRIDGE_AUTO_COMPACT` | 过期前热自动压缩看门狗 |
| `fleet_monitor.enabled` / `url` | `false` / `http://127.0.0.1:8788` | `CODEX_BRIDGE_FLEET_URL` / `_ENABLED` | 可选 0-Token 本地 `npu-top` / GPU 集群缓存监控（`GET /api/agent/servers`） |

#### 可选增强：Agent 一键部署 0-Token 本地集群监控（`npu-top` / 内置 NPU·GPU 缓存服务）

如果你在远程昇腾 NPU 或 NVIDIA GPU 集群上开发，开启 `fleet_monitor` 可彻底省掉主会话与 Codex 反复 SSH `npu-smi` / `nvidia-smi` 的 Token 开销：

1. 一键安装并生成启动器与接口配置：
   ```bash
   python3 scripts/setup.py --yes --target antigravity-global --enable-fleet-monitor
   ```
   - 若本机已安装 `npu-top`（例如 MindIE 环境），向导会自动生成指向 `npu-top serve` 的启动脚本；
   - 若未安装，向导会自动启用仓库内置的零依赖 [`scripts/fleet_monitor_server.py`](scripts/fleet_monitor_server.py)（协议与 `npu-top` 的 `/api/agent/servers` 完全兼容，支持昇腾 NPU 和 NVIDIA GPU，按 [`fleet_hosts.example.json`](fleet_hosts.example.json) 编辑 `fleet_hosts.json` 即可），并生成 `start_fleet_monitor.cmd` / `start_fleet_monitor.sh`。
2. 启动常驻监控脚本（`start_fleet_monitor.cmd` 或 `./start_fleet_monitor.sh`）。
3. 之后 `codex_status` 会自动附带 `fleet_monitor` 摘要（自带本地回环免代理，0 Token），且 Codex 线程会自动注入“优先查本地缓存监控、禁止 SSH 轮询”指令。

任何时候都可以重新运行 `python3 scripts/setup.py` 修改配置，或直接在聊天里对 Gemini 说“帮我调整一下 codex-bridge 的模型和额度配置”。

---

## 暴露的 9 个 MCP 工具

| 工具名 | 消耗 | 功能 |
| :--- | :--- | :--- |
| `codex_status` | **0 Token** | 查服务端实时周/短窗额度、付费点数余额、24h 增量、生效配置、活跃线程与 `reusable_threads` 复用建议。 |
| `codex_start` | Codex 轮次 | 新建或复用热线程执行 `code` / `review` / `brainstorm` 任务，全程带发射前与执行中硬熔断，返回 `watch_key`/`events_dir`。 |
| `codex_wait` | 0 Token | 等待运行中任务，采用动态退避窗口（`120s → 150s`，严格低于 180s MCP 硬超时），任务结束或需交互立即返回。 |
| `codex_poll` | **0 Token** | 非阻塞权威状态读取（`minimal` / `full`，支持 `turn_id` 过期校验与完整 `result.json` 路径 `full_output_path`）。 |
| `codex_steer` | 当前轮次 | 不重启线程，直接向运行中的 Codex 注入中途纠偏指令。 |
| `codex_respond` | 当前轮次 | 回传用户对 Codex 权限审批或提问（`requestUserInput`）的决定（支持 `request_id` 与事务化投递状态回报）。 |
| `codex_fork_review` | Codex 轮次 | 从编码热线程分叉出严格 `read-only` 审查线程，不污染主编码上下文。 |
| `codex_interrupt` | 0 Token | 幂等中断当前运行轮次，完整保留热线程与 Prompt Cache。 |
| `codex_close` | 0 Token | 任务彻底完成后取消订阅并释放 `app-server` 内存。 |

---

## 本地单测（0 Token）

```bash
python3 tests/test_codex_bridge.py -v
python3 tests/test_event_bridge.py -v
```

---

## 常见问题

- **`Codex CLI ('codex') was not found on PATH`**：确认已执行 `npm i -g @openai/codex`，或在 `mcp_config.json` 中设置 `CODEX_BRIDGE_CMD_JSON`。运行 `scripts/setup.py` 会自动处理 Windows 下的 `.cmd`/`.ps1` 启动包装脚本。
- **`BLOCKED (Quota Unknown / Fail-Closed)`**：先在终端运行 `codex login` 完成登录，再用 `codex_status` 验证。
- **账本数据存在哪里？**：默认存在本机 `$PLUGIN_DATA/codex_bridge_ledger.jsonl`（或插件目录内已加入 `.gitignore` 的 `.codex_bridge_ledger.jsonl`），不会上传到任何第三方服务。

---

## 开源协议

[MIT](LICENSE)

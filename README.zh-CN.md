# Patchwork-Use

> **面向 AI Agent 的通用计算机操作运行时 —— 探索 → 蒸馏 → 验证 → 重放（含故障恢复）。**

[![Version: 0.1.3](https://img.shields.io/badge/version-0.1.3-informational.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)
[![Topic: gemini](https://img.shields.io/badge/topic-gemini-4285F4.svg)](https://github.com/CPU00/Patchwork-Use)
[![Topic: gemini-api](https://img.shields.io/badge/topic-gemini--api-34A853.svg)](https://github.com/CPU00/Patchwork-Use)
[![Zero Local VRAM](https://img.shields.io/badge/本地显存-0%20GB-brightgreen.svg)](#核心理念)

[English](README.md) | **简体中文** | [GitHub 仓库](https://github.com/CPU00/Patchwork-Use)

*Patchwork-Use 是面向 AI Coding Agent、自动化 QA 流水线与桌面助手的通用 Computer-Use 中间层运行时。通过多模态 AI 探索陌生应用，将经验证的操作编译为可复用的 `$0` 本地确定性技能，并以代码级安全门禁、跨进程控制租约与崩溃恢复验证保障执行——让每一次昂贵的多模态探索，都永久降低未来操作计算机的成本。*

---

## 核心理念

传统 Computer-Use 代理普遍采用 **单体截图轮询循环（Monolithic Screenshot-Polling Loop）**：截一张图 → 送进重型 VLM → 解析脆弱的 JSON → 点一下 → 等待 → 循环。这套范式在复杂桌面软件、富交互 Web 应用或 3D/多媒体场景中会迅速暴露出高延迟、高显存、高费用与漏检瞬态画面的结构性瓶颈。

**Patchwork-Use** 采用 **异构专精编排（Heterogeneous Specialist Orchestration）** 取而代之：

| 维度 | 传统单体截图轮询 VLM | Patchwork-Use（异构五层编排） |
|---|---|---|
| **本地 GPU / 显存** | 本地跑 VLM 需占 4–24 GB 显存（与目标应用争抢资源） | 默认 **0 GB 本地显存**（全云端编排，按需开启本地 VLM 兜底） |
| **时序可见性** | 仅看单步静态截图，必然漏掉一闪而过的 Toast 报错、闪烁与卡顿 | **连续 720p@5fps 滚动录像** ＋ 持久 WebSocket 主动视频观察 |
| **路由与质检延迟** | 多秒自由文本生成 ＋ 脆弱的正则/JSON 解析 | **`~812 ms`** 强类型 `noul`/`choice`/`score` 路由 ＋ **单次 Prefill 批量视频断言** |
| **死循环检测** | 反复空点同一失效按钮直至烧光 Token 预算 | **原生 768 维视频向量**（`cosine >= 0.96` 触发）＋ MAD 帧差分去重 |
| **执行效率** | 连快捷键和固定流程都消耗 VLM 推理 | **确定性执行器优先**（Win32/UIA、Playwright、ADB、HTTP RPC）；仅对新奇动态 UI 调用空间定位 |
| **安全与成本控制** | 费用无上限；键鼠抢占冲突 | **默认 `dry_run_input=True`**、`InputMutex` 互斥锁、`KillSwitchMonitor` 急停、硬美元熔断 |

---

## 前置条件与全层可替换性

### 默认 Free-First 后端配置（仅需 1 个免费 API Key · 无供应商锁定）

Patchwork-Use 通过 `CapabilityRouter` 实现供应商无关路由（支持 Gemini、OpenAI 兼容本地/云端接口、Anthropic 及本地 VLM）。开箱即用的 **默认 Free-First 后端配置** 采用 4 模型 Gemini 云端组合，**最低只需 1 个 Google AI Studio 免费 API Key**（`GEMINI_API_KEY_FREE` 或 `GEMINI_API_KEY`），且 **0 GB 本地显存占用**：

- **全线 Free-First → Paid 自动回退**：在默认后端配置下，4 个云端层均优先走 `GEMINI_API_KEY_FREE`。当某层遇到 HTTP `429` / 配额耗尽 / 限流错误时，自动平滑回退到可选的 `GEMINI_API_KEY_PAID`（或已配置的 OpenAI 兼容 / 本地后端），并在用量日志中精确记录 `tier_used` 与 `fallback_reason`。
- **硬美元熔断器**：内置 `CostGuard` 实时累计各层 Token 账单，默认施加 **`$2.00/会话`** 与 **`$10.00/日`** 硬顶熔断，杜绝无人值守脚本超支。
- **零 Key 离线模式**：无需任何 API Key 即可离线运行状态机、干跑执行器、费用熔断与自定义适配器自检。

### 全层无缝替换矩阵（Drop-In Substitute Matrix）

每一层都解耦在清晰的 Python 接口之后。你可以开箱即用默认的 4 模型 Gemini 云端组合，也可以按需将任意一层替换为自己的云端或本地后端：

| 层级 | 职责 | 默认后端 | 免费配额 / 策略 | 可无缝替换方案 |
|---|---|---|---|---|
| **Layer 0** | 抓帧与时间切片编码 | `ffmpeg`（`h264_amf` / `h264_nvenc` / `libx264`）＋ `mss` / DPI 感知 HWND 抓帧 | 本地（`$0`） | `dxcam`（DXGI）、PipeWire/Wayland 抓帧、macOS `screencapture` |
| **Layer 1** | 快速强类型路由与批量视频 QA | `gemini-decision-2`（Mode A 单帧强类型 `noul`/`choice`/`score`；Mode B 单次 Prefill 15–100+ 视频断言） | Free **10K RPD** → Paid 回退 | 任意快速 VLM 或结构化输出分类器（Gemini Flash、Qwen-VL、本地分类器） |
| **Layer 2** | 持久主动视觉观察器 | `gemini-4-live`（单条持久 WebSocket、`Proactive Video`、滑动窗口压缩、`GoAway` 断点续传、`NON_BLOCKING` 工具） | Free **UNLIMITED RPD** → Paid 回退 | 定时帧轮询观察器、OpenAI Realtime API 驱动 |
| **Layer 3** | 多模态视频记忆与死循环检测 | `gemini-embedding-2`（原生 `<=120s` 视频 → 768 维 MRL 写入 SQLite `vector_memory.db`，`cosine >= 0.96` 告警） | Free **1K RPD** → Paid 回退 | CLIP / SigLIP / Jina-CLIP ＋ 关键帧抽样 |
| **Layer 4** | 多级 L4 空间定位阶梯 | Tier 4b `SoMGridGrounder`（`gemini-decision-2` 10K RPD / `gemini-4-live` UNLIMITED RPD，SoM 标注框选 ＋ 两段 `4×4` 网格缩放）→ Tier 5a `CapabilityRouter` 多模型免费池（`gemini-robotics-er-2-preview` 20 RPD → `gemini-4-hydrogen` 20 RPD → OpenAI 兼容 VLM） | Free-First 多级阶梯 → Paid 回退 | Tier 6 本地 VLM（经 `llama-server` 运行 `Deixis` / `UI-TARS` / `Qwen2.5-VL`）＋ 可选低频 `CliAgentProvider`（`tier="fallback"`） |
| **Layer 5** | 确定性执行织网（Actuation Fabric） | `Win32SendInputDriver`、`Win32DesktopAdapter`、`MaaFrameworkAdapter`、`PlaywrightAdapter`、`MacroGraph`、`HttpRpcAdapter` | 本地（`$0`） | 自定义 `SkillAdapter`、经 MaaFramework 接入 ADB / Linux / 手柄、外部 CV 守护进程 |

> **Layer 4 黄金铁律**：绝不要把空间定位配额浪费在快捷键、固定弹窗或确定性流程上；只把 Layer 4 留给真正动态、新奇或未校准的 UI 目标。

---

## 五层架构总览

```mermaid
flowchart LR
    subgraph L0["Layer 0: 抓帧与时间切片总线"]
        WIN["DPI 感知窗口抓帧"] --> FF["ffmpeg 1280x720@5fps (h264_amf / h264_nvenc / libx264)"]
        FF --> CLIP["滚动 15-60s 视频切片"]
        TEL["应用日志 + 遥测流 + 只读 SQLite Diff"] --> TSP["TimeSlicePacket"]
        CLIP --> TSP
    end

    subgraph AI["四层云端多模态内核 (0 GB 本地显存 · Free-First)"]
        L1A["Layer 1A: gemini-decision-2<br/>热连接强类型路由 (~812ms)"]
        L1B["Layer 1B: gemini-decision-2<br/>批量视频 QA (单次 Prefill 15-100+ 断言)"]
        L2["Layer 2: gemini-4-live<br/>持久 Proactive Video WS + NON_BLOCKING 工具"]
        L3["Layer 3: gemini-embedding-2<br/>768 维 MRL 视频记忆 (SQLite)"]
        L4["Layer 4: gemini-robotics-er-2-preview<br/>外科手术式 [y,x] 定位 (或本地 VLM)"]
    end

    subgraph L5["Layer 5: 仲裁器、执行器与证据包"]
        ARB["四态仲裁器 FSM + InputMutex + KillSwitch"]
        ACT["确定性执行器<br/>(Win32/UIA · HTTP RPC · Playwright · ADB)"]
        MEM["死循环检测器 (cosine >= 0.96)"]
        INC["patchwork.incident_bundle/v2"]
    end

    WIN --> L1A
    WIN --> L2
    TSP --> L1B
    TSP --> L3
    L1A --> ARB
    L2 --> ARB
    ARB --> L4
    L4 --> ACT
    ARB --> ACT
    L3 --> MEM
    MEM --> ARB
    L1B --> INC
    ARB --> INC
```

完整的四态仲裁器状态机、`gemini-4-live` 协议工程避坑、MAD 帧差分去重与 `patchwork.incident_bundle/v2` 四路证据包规范，请参见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## `v0.1.3` 沙漏型 Computer-Use 运行时

在 4 层异构云端大脑与 Layer-5 执行织网（[RFC-001](docs/RFC-001-ACTUATION-FABRIC.md)）之上，**`v0.1.3`** 交付了端到端闭环、供应商无关的 **沙漏型 Computer-Use 运行时（Hourglass Computer-Use Runtime）**：

- **默认闭环任务处理器与崩溃恢复对账（`runtime/`、`agents/`、`cli.py`）**：
  - `bind_default_task_handlers` 开箱即用地将 `TaskEngine ↔ ActionGateway ↔ MCP/CLI` 贯通，并内置基于 `OutcomeVerifier` 的 `external_write` 崩溃恢复对账器，防止中断后的副作用步骤静默重复执行（由 `examples/mcp_crash_resume_e2e.py` 进行真实子进程重启 E2E 验证）。
  - SQLite WAL `EventStore` + `TaskEngine`（`Mission → Task → Step → Attempt`）+ 统一 `BudgetController`。
  - **11 工具 stdio JSON-RPC 2.0 `PatchworkMcpServer`**（`patchwork-use mcp`），提供符合 Gemini CLI / Codex CLI 命名规范的下划线工具名（`computer_observe` .. `policy_inspect`，兼容旧版点号别名）+ `CodingAgentDelegate` + 机器可读 JSON CLI（`patchwork-use task|skill|incident ...`）。
- **跨进程桌面控制租约（`CrossProcessLeaseStore`）**：轻量级 SQLite WAL 租约存储，已接入 `ActionGateway` 与 `patchwork-use mcp`，防止并发 stdio MCP 客户端（`Codex` / `Gemini CLI` / `Claude Code`）争抢同一桌面的键鼠与前台窗口控制权。
- **轻量稳定 8 动词公开 Python SDK（`PatchworkRuntime`）**：面向宿主程序的简洁门面接口（`observe`、`inspect`、`execute`、`verify`、`run_skill`、`submit_task`、`resume_task`、`cancel`），详见下方 Python 快速上手片段。
- **统一窄腰与安全防火墙（`core/gateway.py`、`core/policy.py`）**：所有执行动作（`SkillAdapter`、`MacroRunner`、`PlaywrightAdapter`、`gemini-4-live`、CLI 与 MCP）统一收敛至 `ActionGateway` + `ControlLease` + `WorldStateStore`，强制 **8 道硬门禁（Gate 0 `SecurityPolicyEngine` + 7 道运行时门禁**：前台窗口陈旧检测、超时截止、租约吊销、线程取消、模式锁、干跑保护与预算熔断），配合 `PerceptionConflictGuard` 拦截 UIA/DOM 与实时像素/OCR 冲突时的盲目点击。
- **可验证技能编译器、4 层记忆与内置 [`skills_catalog/`](skills_catalog/README.md)（`skills/`、`memory/`）**：
  - 两阶段技能蒸馏（`Explore → Candidate → OutcomeVerifier → Verified → $0 Replay → Single-Step Drift Self-Healing`），原生双向导出 MaaFramework Pipeline v2。
  - 4 层 `MemoryManager`（Working + Episodic + Semantic FTS5 + Procedural）配合 5 信号 `MultiSignalStuckDetector`。
  - 内置 **8 个已验证蒸馏技能**（[`skills_catalog/`](skills_catalog/README.md)：`desktop_save_as_document`、`browser_web_form_and_export`、`windows_app_launch_and_healthcheck`、`git_ci_build_verify_loop`、`excel_csv_table_cleanup_and_export`、`browser_download_and_pdf_archive`、`ide_search_replace_and_run_tests`、`desktop_batch_screenshot_and_archive`，均含 `.skill.json` + `.maa.json`），并附机器可读溯源记录（[`skills_catalog/records/`](skills_catalog/records/)）与 [`skills_catalog/DISTILLATION-LOG.md`](skills_catalog/DISTILLATION-LOG.md)。
- **多级 L4 空间定位阶梯（`core/grounding.py`、`providers/`）**：通过 Tier 4b `SoMGridGrounder`（`gemini-decision-2` 10K RPD ＋ `gemini-4-live` UNLIMITED RPD，SoM 框选与两段 `4×4` 网格缩放）→ Tier 5a `CapabilityRouter` 多模型免费池（`gemini-robotics-er-2-preview` → `gemini-4-hydrogen` → `gemini-2.5-flash` → OpenAI 兼容 VLM）→ Tier 6 本地 `Deixis` → 可选低频 `CliAgentProvider`（`tier="fallback"`）突破单模型 20 RPD 天花板。
- **供应商无关路由与实时控制（`providers/`、`perception/`、`capabilities/`）**：
  - `CapabilityRouter` 统一路由 Gemini Free/Paid、OpenAI 兼容本地/云端接口与 Anthropic，支持 `local_only` 隐私模式、`429` 冷却退避及副作用不可重试保护。
  - `AdaptiveFrameRouter`（三路扇出 + 环形缓冲 + 突发采样）与三通道 `InterruptionController`（`stop_speaking` / `stop_thinking` / `stop_acting` + `observe`/`coach`/`copilot`/`autopilot`/`teach` 交互模式）。
  - 优先级排序的 `CapabilityRegistry`（`P0 API/CLI → P1 Browser → P2 UIA → P3 Verified Skill → P4 CV/OCR → P5 VLM → P6 SendInput`），内置 `CliCapabilityAdapter` 与 `DesktopUiaCapabilityAdapter`。
- **Layer-5 执行织网（`core/coords.py`、`core/grounding.py`、`core/distiller.py`、`adapters/`、`macros/`）**：六空间几何引擎、7 级 `AutoCoordinateResolver`、`LearnedAnchorCache`（`$0` `<5 ms` 本地 FFT NCC 复放）、现代 Win32 `SendInput` HAL、双向 `MaaFramework` 桥接、零依赖 `MacroGraph` 引擎与 `PlaywrightAdapter`。

---

## 实测配额与延迟基准（默认 Gemini Free-First 后端配置）

> 以下延迟为 **默认 Gemini Free-First 后端配置** 在本机 **720p@5fps** 滚动视频切片与硬件 H.264 编码下的实测参考值，实际数值会随网络环境、区域及替换后的后端而变化。

| 层级 | 模型 / 组件 | 路由策略 | 免费配额 / 参考单价 | 本机实测延迟 |
|---|---|---|---|---|
| **Layer 0** | `ffmpeg`（`h264_amf` / `h264_nvenc` / `libx264`） | Local | 无限 / `$0` | 本地实时编码（`720p@5fps`） |
| **Layer 1A** | `gemini-decision-2`（单帧图像） | Free → Paid | Free 10K RPD / Paid 140K RPD（`$0.10/1M in`，`$0 out`） | **`~812 ms`**（热连接强类型路由） |
| **Layer 1B** | `gemini-decision-2`（分段视频） | Free → Paid | 同上（单次 Prefill 15–100+ 断言） | **`~2,510 ms`**（批量视频质检） |
| **Layer 2** | `gemini-4-live`（Proactive Video） | Free → Paid | **Free 每日无限额（UNLIMITED）** | **`~2,352 ms`**（首次握手，后续长连接复用） |
| **Layer 3** | `gemini-embedding-2`（原生视频） | Free → Paid | Free 1K RPD（`<=120s` 原生视频 → 768 维 MRL） | **`~1,356 ms`**（视频向量化） |
| **Layer 4** | `gemini-robotics-er-2-preview` | Free → Paid | Free **20 RPD** → Paid 回退（或本地 VLM） | **`1,881–2,984 ms`**（空间点选定位） |

---

## 快速上手

### 1. 安装

推荐使用 [`uv`](https://docs.astral.sh/uv/) 或标准 `pip`：

```bash
git clone https://github.com/CPU00/Patchwork-Use.git
cd Patchwork-Use

# 使用 uv（核心 + 开发依赖）
uv venv && uv pip install -e ".[dev]"

# 或使用 pip（按需加装可选扩展：maa, cv, browser, ocr, capture, desktop-win）
python -m venv .venv
pip install -e ".[dev]"
# 示例：安装全部可选执行器扩展
# pip install -e ".[maa,cv,browser,ocr]"
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env.local`（已加入 `.gitignore`），填入你的 Google AI Studio 免费 API Key：

```bash
cp .env.example .env.local
```

```dotenv
# 跑通全部 4 层云端模型的最低必需配置（Free-first）
GEMINI_API_KEY_FREE=your-free-ai-studio-key

# 可选：当 Free 层触发 429 / 配额耗尽时自动回退
# GEMINI_API_KEY_PAID=your-paid-ai-studio-key

# 可选：Layer 4 的 OpenAI 兼容本地 VLM 回退地址
# PATCHWORK_LOCAL_VLM_BASE_URL=http://127.0.0.1:8080/v1
```

### 3. 零 Key 离线验证

无需任何 API Key、无需触发真实键鼠输入，即可验证安装、仲裁器状态机、安全熔断与自定义适配器：

```bash
# 内置离线 CLI 检查与技能目录
patchwork-use dry-run
patchwork-use selftest
patchwork-use skill list
patchwork-use mcp  # 11 工具 stdio JSON-RPC 2.0 MCP 服务器

# 运行离线、技能蒸馏与 MCP 闭环探测示例
python examples/minimal_dry_run.py
python examples/custom_adapter_demo.py
python examples/actuation_fabric_demo.py
python examples/distill_01_explore_to_verified_skill.py
python examples/distill_02_web_form_and_csv_export.py
python examples/distill_03_mcp_agent_skill_workflow.py
python examples/distill_catalog_suite.py
python examples/mcp_closed_loop_live_probe.py
python examples/mcp_crash_resume_e2e.py
```

### 4. Python SDK 快速上手（`PatchworkRuntime` 8 动词门面）

```python
from patchwork_use import PatchworkRuntime

rt = PatchworkRuntime(dry_run=True)  # 默认安全干跑；内置 SQLite WAL 租约与 TaskEngine
state = rt.observe()                 # 采集 WorldState 快照（窗口、焦点、模式）
policy = rt.inspect()                # 检查 SecurityPolicyEngine 与当前租约状态
res = rt.execute("click", x=640, y=360, reason="open_menu")
check = rt.verify(conditions=[{"kind": "window_title_contains", "value": "Editor"}])
skill_out = rt.run_skill("desktop_save_as_document", params={"filename": "report.txt"})
task = rt.submit_task(goal="Export summary report", steps=[{"action": "save_as"}])
resumed = rt.resume_task(task.task_id)  # 崩溃重启后自动对账 external_write 步骤
rt.cancel(task.task_id)
```

### 5. 接入本地 Coding Agent（MCP）

一行命令将 `patchwork-use mcp` 注册到 Gemini CLI 或 Codex CLI：

```bash
# Gemini CLI
gemini mcp add -s user patchwork-use python -B -X utf8 -m patchwork_use.cli mcp

# Codex CLI
codex mcp add patchwork-use -- python -B -X utf8 -m patchwork_use.cli mcp
```

### 6. 检测云端 API 连通性（Free 层）

```bash
patchwork-use check-api --tier free
```

---

## 安全优先设计

Patchwork-Use 将安全与可审计性内置为默认行为：

- **`SecurityPolicyEngine`（Gate 0 代码级强制策略）**：在 `ActionGateway` 与 `CliCapabilityAdapter` 入口以代码强制执行 5 条源自 `OS-Harm` 的安全规则——工作区路径边界约束、敏感凭证/系统路径黑名单、高危 Shell 命令拦截、不可信来源污点阻断（`external_write` / `shell_exec` / `credential_access`）与提示注入清洗。
- **`PerceptionConflictGuard`（感知冲突守卫）**：当 UIA/DOM 状态与实时像素/OCR 发生冲突（如弹窗遮挡但旧 UIA 树仍报可点）时自动阻断盲点，转交视觉重定位处理。
- **默认 `dry_run_input=True`**：除非显式开启实盘输入，所有键鼠动作默认仅模拟并记录日志，绝不误触宿主机窗口。
- **`InputMutex` 单令牌互斥**：任意时刻最多只有 1 个子系统（确定性 `SkillAdapter` 或实时观察器）持有输入令牌，彻底消除抢鼠标冲突。
- **`KillSwitchMonitor` 物理急停**：600 ms 内连按 **`Esc×2`** 或物理移动鼠标超过安全阈值，仲裁器立即切入 `MODE_HUMAN` 并冻结一切合成输入，直至人工显式恢复。
- **`CostGuard` 硬美元熔断**：实时统计各账单层 Token 消耗，达到 **`$2.00/会话`** 或 **`$10.00/日`**（可配置）立即停流止损。
- **只读遥测（`?mode=ro`）**：`ReadOnlySqliteObserver` 等数据库观察器严格以 SQLite 只读 URI 模式打开目标库，绝不篡改业务数据。

---

## 文档导航

- [**更新日志（CHANGELOG.md）**](CHANGELOG.md) — `v0.1.0` 至 `v0.1.3` 完整版本演进记录。
- [**架构与协议规格（ARCHITECTURE.md）**](docs/ARCHITECTURE.md) — 沙漏型 `ActionGateway` 窄腰、五层管线、持久化 SQLite WAL `TaskEngine`、`CapabilityRouter`、`AdaptiveFrameRouter`、三通道 `InterruptionController`、四态仲裁器 FSM、`gemini-4-live` 协议避坑与 `patchwork.incident_bundle/v2` 结构。
- [**适配器、能力包与遥测插件指南（ADAPTERS.md）**](docs/ADAPTERS.md) — 优先级 `CapabilityRegistry`（`P0 → P6`）、`CliCapabilityAdapter`、`DesktopUiaCapabilityAdapter`、`Win32SendInputDriver`、`MaaFrameworkAdapter`、`PlaywrightAdapter`、`MacroSkillAdapter`、`HttpRpcAdapter` 与 `TelemetryProvider`。
- [**内置蒸馏技能目录（skills_catalog/）**](skills_catalog/README.md) 与 [**蒸馏溯源日志（DISTILLATION-LOG.md）**](skills_catalog/DISTILLATION-LOG.md) — 8 个已验证的参数化技能（`.skill.json` + MaaFramework `.maa.json`）、机器可读溯源记录（`skills_catalog/records/`）及 CLI / MCP 用法。
- [**行业定位与竞品全景（LANDSCAPE-AND-POSITIONING.md）**](docs/LANDSCAPE-AND-POSITIONING.md) — 跨 Computer-Use 代理、定位专模与持久化运行时的生态位分析。
- [**评测基准设计（BENCHMARK-DESIGN.md）**](docs/BENCHMARK-DESIGN.md) — **待实测（仅设计，尚未执行跑分）**（`PatchworkBench v1` 评测规格与测试框架蓝图）。
- [**`v0.1.2` 架构评审复盘（REVIEW-RETROSPECTIVE-v0.1.2.md）**](docs/REVIEW-RETROSPECTIVE-v0.1.2.md) — 对照 Astra Low 与 Astra Ultra 双评审意见的逐项诚实核验清单（已交付 / 部分交付 / 主动延后）。
- [**RFC-001：执行织网与技能蒸馏**](docs/RFC-001-ACTUATION-FABRIC.md) — Layer-5 执行织网架构规格。
- [**可复用代理技能（SKILL.md）**](docs/SKILL.md) — 供 AI Coding Agent 直接挂载的 Computer-Use 质检、MCP 工作流与根因排障标准作业程序（SOP）。
- **社区与治理**：[**贡献指南（CONTRIBUTING.md）**](CONTRIBUTING.md) · [**安全策略（SECURITY.md）**](SECURITY.md) · [**行为准则（CODE_OF_CONDUCT.md）**](CODE_OF_CONDUCT.md) · [**CI 工作流**](.github/workflows/ci.yml) · [**开源协议（MIT）**](LICENSE)。

---

## 致谢开源生态

Patchwork-Use 的诞生得益于众多优秀开源项目与多模态 AI 生态的启发与支撑：

- **[Google GenAI Python SDK](https://github.com/googleapis/python-genai)** 与 **Google AI Studio** — 驱动四层异构云端大脑（`gemini-decision-2`、`gemini-4-live`、`gemini-embedding-2`、`gemini-robotics-er-2-preview`）。
- **[MaaFramework](https://github.com/MaaXYZ/MaaFramework)**（`MaaXYZ/MaaFramework`）— 跨平台 CV 识别、控制器抽象与 Pipeline v2 架构，深刻启发了我们的双向桥接（`adapters/maa_bridge.py`）与声明式宏图谱。
- **[ok-script](https://github.com/ok-oldking/ok-script)**（`ok-oldking/ok-script`）— 面向确定性领域技能的 MCP 与后台抓帧/执行范式。
- **[llama.cpp](https://github.com/ggml-org/llama.cpp)** 及本地 GUI 定位 VLM 生态（`Deixis` / `UI-TARS` / `Qwen2.5-VL`）— 提供可选的零云端 Layer-4 本地定位回退。
- 核心编解码、图像、校验、OCR、浏览器与虚拟显示基石：**[FFmpeg](https://github.com/FFmpeg/FFmpeg)**、**[Pillow](https://github.com/python-pillow/Pillow)**、**[NumPy](https://github.com/numpy/numpy)**、**[Pydantic](https://github.com/pydantic/pydantic)**、**[Playwright Python](https://github.com/microsoft/playwright-python)**、**[OpenCV](https://github.com/opencv/opencv)**、**[RapidOCR](https://github.com/RapidAI/RapidOCR)** 与 **[Parsec VDD](https://github.com/nomi-san/parsec-vdd)**。
- 社区多模态 Computer-Use 灵感来源：**[OpenSky](https://github.com/saadkamal/opensky)** 与 **[FreeFall](https://github.com/walidboulanouar/freefall)**。

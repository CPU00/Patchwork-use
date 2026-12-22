# Patchwork-Use

> **连接 AI Agent 与真实应用程序的可组合执行中间层 —— 自由接入你的 Agent、模型与执行器。**

[![Version: 0.1.5](https://img.shields.io/badge/version-0.1.5-informational.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)

[English](README.md) | **简体中文** | [GitHub 仓库](https://github.com/CPU00/Patchwork-Use)

Patchwork-Use 通过 MCP、CLI 或 Python SDK 连接 Agent 与应用。你可以单独接入需要的观察、操作、验证或技能重放能力。重复任务能否节省成本，取决于技能复用次数和维护成本。

## 什么时候值得接入？

先用最直接的方式跑通任务，再判断哪一步需要额外支持。以下是选型建议，尚未经过跨场景性能排名验证。

| 建议 | 任务条件 | 接入方式 | 对应实证 |
|---|---|---|---|
| **推荐** | 反复操作应用或游戏，需要结果验证、UI 漂移自愈、跨进程租约或失败复现 | 接入完整中间层运行时（`Session` / `PatchworkRuntime` / MCP / DomainPack），将重复步骤封装为已验证技能 | [BENCHMARK-PILOT-v0.1.4.md](docs/BENCHMARK-PILOT-v0.1.4.md) · [CASE-STUDY-GAME-ORACLE-LOOP.md](docs/CASE-STUDY-GAME-ORACLE-LOOP.md) |
| **可用** | 实时模型已有音视频通道、偶尔需控制应用或核对状态；或存在**百/千级大批量视觉初筛**、语义聚类、独立 `?mode=ro` 遥测 | 保留原有宿主通道，**按需导入单个组件**（`GeminiDecision2Engine`、`GeminiEmbedding2Memory`、`ChannelRouter`、`ReadOnlySqliteObserver`），不启动完整五层编排 | [CASE-STUDY-IMAGE-TRIAGE.md](docs/CASE-STUDY-IMAGE-TRIAGE.md) · [CASE-STUDY-FULL-CORPUS-TRIAGE.md](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md) |
| **不必要** | 一次性离线静态视频/文件处理、转写摘要或纯代码/学科推理，宿主 Agent 原生视觉 + `OpenCV`/`FFmpeg`/CLI 已能直接解决 | 直接处理源文件并跳过框架编排；若后续需要操作桌面软件，再单独评估那一步 | [CASE-STUDY-NEGATIVE-CONTROL.md](docs/CASE-STUDY-NEGATIVE-CONTROL.md) |
| **不推荐** | 必须精确定位原始帧/短促事件却打算用录屏、降采样或去重替代源文件；无 OS 级沙箱保护下对不可信内容开启 `--allow-live-input` 实机键鼠操作；纯文本 LLM 代理（用 `LiteLLM`/`RouteLLM`）；或仅靠单次快分类器拍板细粒度计数/微解剖质检 | 直接解码原始媒体并保留时间戳、补齐 OS 沙箱、使用专用工具，或叠加前沿多模态 100% 裁片复核 | [SECURITY.md](SECURITY.md) · [INTEGRATION-PROBE.md](docs/INTEGRATION-PROBE.md) · [CASE-STUDY-FULL-CORPUS-TRIAGE.md](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md) |

**接入方决定会话和数据保留策略。** 实时应用可自行管理连接，无人值守服务可选用持久化任务引擎并自行监管进程，消息助理可在上层定义分类、权限和归档规则。启用具体组件时，请核对其落盘行为。详见[架构边界](docs/ARCHITECTURE.md#integration-boundaries)。

有疑问时，用同一输入对照直连和接入后的结果。视频任务先比较事件漏检和时间戳误差，再比较总耗时、费用和人工修正量。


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

### 最小接入

`patchwork-use doctor --json` 仅检查本地环境，无需云端密钥。单项任务直接调用组件，多个只读来源需要降级时选 `ChannelRouter`，需要门禁、验证或 MCP v2 时选 `Session`，需要续跑时再考虑 `TaskEngine`。[接入指南](docs/INTEGRATION.md) · [游戏包](packs/pack_game) · [文档地图](docs/README.md)

```python
from patchwork_use.runtime.channel_router import ChannelRouter

router = ChannelRouter()
router.register("demo.read", lambda _: {"ok": True, "value": 42}, side_effect="read_only")
print(router.route("demo.read").result["value"])
```

## 实测与限制

[受控游戏实验](docs/CASE-STUDY-GAME-ORACLE-LOOP.md)中可完成任务从 `2/6` 增至 `6/6`，总步骤从 `62` 降至 `34`。而在匿名脱敏的 [`1,110` 分钟真实 3D 游戏长时压力测试纪实](docs/CASE-STUDY-REAL-3D-GAME-STRESS.md)中，框架在排查出 `7+16` 项真实服务端缺陷的同时也暴露了结构性挑战（480 分钟仅 `22.8` 分钟有效交互、`18.4%` 点空率、轨迹含 `26.0%` 连续重复步且 `0/16` 通过回放自证，并出现两代代理门禁 Goodhart 漂移）。[1,270 资产全量盲筛实战](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md)中，升级后的 Layer 1 与 Layer 3 原语完成了 `2,773` 次免费云端调用（`0` 付费、`0` 失败），`Pass 2`（`2048px ultra_high`）救回 `63.1%`（`164/260`）边界样本，Stage 1 硬门精准率达 `92.98%`（`53/57`），同时 100% 原图裁片子代理在 `75.44%`（`43/57`）通过样本中发现了细微缺陷。[离线视频负向对照](docs/CASE-STUDY-NEGATIVE-CONTROL.md)中，强行要求使用框架使 Codex 组多耗 `35` 秒（额度 `+20%`），DSH 组准确率低 `16.09` 个百分点（`93.68% → 77.59%`）；每组仅运行一次，且两处理组均未成功调用框架云端模型。另见[组件测量](docs/INTEGRATION-PROBE.md)。

## 其他示例（云端配置可跳过）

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

# 可选：Layer 4 的 OpenAI 兼容本地 VLM 回退地址（亦向后兼容旧变量名 PATCHWORK_LOCAL_VLM_BASE_URL）
# PATCHWORK_LOCAL_VLM_URL=http://127.0.0.1:18089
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
python examples/third_party_plugin_template/plugin_demo.py
```

### 4. Python SDK 与 `@capability` SPI 快速上手

```python
from pathlib import Path
from patchwork_use import PatchworkRuntime
from patchwork_use.spi import capability

@capability(
    name="app.export_report",
    side_effect="external_write",
    resources=["app.instance.1"],
    permissions=["fs:write_workspace"],
)
def export_report(params: dict) -> dict:
    Path(params["output_path"]).write_text("ok", encoding="utf-8")
    return {"ok": True, "path": params["output_path"]}

@export_report.verify
def verify_report(params: dict, result: dict) -> bool:
    return bool(result.get("ok")) and Path(params["output_path"]).is_file()

rt = PatchworkRuntime(dry_run=True)  # 默认安全干跑；内置多资源 SQLite WAL 租约与 TaskEngine
rt.register(export_report)           # 将 SPI 能力注册进 PatchworkRuntime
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

## `v0.1.5` 核心架构、运行时与领域包亮点

在 `v0.1.4` 安全加固中间层与 Layer-5 执行织网（[RFC-001](docs/RFC-001-ACTUATION-FABRIC.md)）之上，**`v0.1.5`** 将零依赖内核与领域包解耦，大幅升级 Layer 1/3 批量与去偏原语，并进一步压低最小接入成本（`上层 AI Agent ↔ Patchwork-Use ↔ 领域包与执行器`）：

- **零依赖标准库内核、`DomainPack` SPI、`ChannelRouter`、`Session`、`Code Mode`、`MCP v2` 与 `doctor`（`kernel/`、`runtime/`、`agents/mcp_v2.py`、`preflight.py`）**：
  - 抽离零第三方依赖的 `patchwork_use.kernel` 数据契约与路径安全校验，配套 `DomainPack`（`@observer`、`@verifier`、`@recipe`、`@commit_point`、`run_pack_conformance`）、`Session` / `PatchworkHost`、`CodeModeRunner`、`PatchworkMcpV2Server` 以及 `patchwork-use doctor --json` 本地清单自检（包导入 `5.96 ms`，`ChannelRouter` 调度 `2.5 µs`，见 [docs/INTEGRATION-PROBE.md](docs/INTEGRATION-PROBE.md)）。
  - `ChannelRouter` 显式区分 `side_effect="read_only"` 缓存/降级与默认写操作，写结果不确定时 fail-closed 返回 `WRITE_OUTCOME_UNKNOWN` 禁止盲目重试。
- **开源游戏领域包与独立评测工具（`packs/pack_game/`、`packs/pack_game_sts2/`、`benchmarks/sts2_study/`）**：
  - [`patchwork-pack-game`](packs/pack_game/README.md) 将 MaaFramework / ok-mcp / HTTP-RPC 后端、有界反射循环与 L4 定位阶梯留在核心内核之外。
  - [`patchwork-pack-game-sts2`](packs/pack_game_sts2/README.md) 提供《杀戮尖塔 2》只读 compact v14 战斗快照归一化、独立 `ScreenEvidence` + `TemplateProbe`（`native`/`visual`/`hybrid` 模式）、离线回放工具及 [`benchmarks/sts2_study/`](benchmarks/sts2_study/README.md) 配对统计评测集。
- **Layer 1 & Layer 3 通用批量/去偏/MRL 原语升级（`live/decision_engine.py`、`live/embedding_memory.py`）**：
  - 新增 `evaluate_decision`、`evaluate_against_reference`、`compare_candidates`（`reverse_2` 循环半移 + `tie_indistinguishable`）、`run_swiss_comparison`（Plackett-Luce）、`evaluate_with_escalation`（`900px high → 2048px ultra_high`）、断点续跑 JSONL `evaluate_decision_batch`（`timeout_s`、`free_only=True`），以及 Layer 3 的 `embed_image_visual`、`truncate_and_normalize`、`match_centered_prototypes`、`cluster_near_duplicates`——已在 `1,270` 资产盲测全量实战中跑通（[docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md)）。
- **正式下游 SPI 扩展契约（`patchwork_use.spi` 与 [docs/SPI.md](docs/SPI.md)）**：
  - 声明式 `@capability(name, side_effect, resources, permissions)` + `.verify(...)` + `.reconcile(...)` 通过 `runtime.register(...)` 直接挂载为受门禁与对账保护的运行时能力，并支持通过 `runtime.register_observer(...)` 挂接只读遥测观察器。
  - 声明式插件清单 `PluginManifest`（`patchwork.plugin.json`）配合 `load_plugin_manifest` / `discover_plugins`、6 项行为一致性套件 `run_adapter_conformance(adapter)`，以及已接入 CI 的可运行模板（`examples/third_party_plugin_template/plugin_demo.py`）。
- **严格跨进程多资源租约（`CrossProcessLeaseStore` 与 `ActionIntent.resources`）**：
  - 基于 SQLite WAL `BEGIN IMMEDIATE` 实现多资源粒度原子租约（如 `desktop_input`、`photoshop.instance.1`、`browser.context.1`），并在省略 `lease_id` 时**自动申请并释放临时跨进程租约**。所有非只读观测的 OS 输入能力（`computer.*`、`desktop.*`、`input.*`）无论调用方如何声明 `side_effect` 均强制获取 `desktop_input` 租约，且通过 `GLOBAL_ESTOP_KEY`（`__global__`）实现跨资源全局急停与人类接管抢占。
- **真实技能到能力执行接线与四态 `execution_mode`**：
  - 将 `skills_catalog/` 与 `VerifiedSkill` 步骤真正接入 `CapabilityRegistry` / `ActionGateway` / 已注册 SPI 能力执行，显式输出四态 `execution_mode`（`simulated` / `executed` / `verified` / `blocked`）与快速失败的 `CAPABILITY_UNAVAILABLE` 信号（`dry_run=True` 下恒报告 `verified=False`）。
- **中心化语料均值与状态转移增量（$\Delta z$）向量记忆（`GeminiEmbedding2Memory`）**：
  - 对视频切片向量执行语料均值中心化并索引状态转移增量（$\Delta z = z_t - z_{t-1}$），通过向量化 NumPy 相似度计算与持久 SQLite WAL 连接提升检索性能与死循环区分度。
- **默认闭环任务处理器与崩溃恢复对账（`runtime/`、`agents/`、`cli.py`）**：
  - `bind_default_task_handlers` 开箱即用地将 `TaskEngine ↔ ActionGateway ↔ MCP/CLI` 贯通，内置基于 `OutcomeVerifier` 的 `external_write` 崩溃恢复对账器与原子 SQLite `BEGIN IMMEDIATE` CAS 步骤认领，防止并发 `resume()` 与崩溃重入导致的重复执行（由 `examples/mcp_crash_resume_e2e.py` 进行真实子进程重启 E2E 验证）。
  - SQLite WAL `EventStore` + `TaskEngine`（`Mission → Task → Step → Attempt`）+ 统一 `BudgetController`。
  - **11 工具 stdio JSON-RPC 2.0 `PatchworkMcpServer`**（`patchwork-use mcp`），提供符合 Gemini CLI / Codex CLI 命名规范的下划线工具名（`computer_observe` .. `policy_inspect`，兼容旧版点号别名）、MCP 工具 `annotations`、默认 `PATCHWORK_HOME/tasks.db` 持久化、默认写入监狱（`<db_dir>/artifacts` / `PATCHWORK_HOME/artifacts`，可通过 `--write-root` 扩展）+ `CodingAgentDelegate` + 机器可读 JSON CLI（`patchwork-use task|skill|incident ...`）。
- **轻量稳定 8 动词公开 Python SDK（`PatchworkRuntime`）**：面向宿主程序的简洁门面接口（`observe`、`inspect`、`execute`、`verify`、`run_skill`、`submit_task`、`resume_task`、`cancel`），详见上方 Python 与 SPI 快速上手片段。
- **统一窄腰与安全防火墙（`core/gateway.py`、`core/policy.py`、`core/intent_factory.py`）**：所有执行动作（`SkillAdapter`、`MacroRunner`、`PlaywrightAdapter`、`gemini-4-live`、CLI 与 MCP）统一收敛至 `ActionGateway` + `ControlLease` + `WorldStateStore`，强制 **8 道硬门禁（Gate 0 `SecurityPolicyEngine` + 服务端强制 `intent_factory` 信任与副作用下限 + 7 道运行时门禁**：线程取消、跨进程全局急停/人类锁、接入 `cost_guard` 时的预算检查、跨进程/进程内租约校验、超时截止、前台窗口与世界修订号陈旧检测、以及 `dry_run` 隔离门），配合 `PerceptionConflictGuard` 拦截视觉冲突时的盲目点击。
- **可验证技能编译器、4 层记忆与内置 [`skills_catalog/`](skills_catalog/README.md)（`skills/`、`memory/`）**：
  - 两阶段技能蒸馏（`Explore → Candidate → OutcomeVerifier → Verified → $0 Replay → Single-Step Drift Self-Healing`），原生双向导出 MaaFramework Pipeline v2，支持 `started_at_ns` 文件新鲜度校验并仅采信执行器回填的验证上下文。
  - 4 层 `MemoryManager`（Working + Episodic + Semantic FTS5 + Procedural）配合 5 信号 `MultiSignalStuckDetector`。
  - 内置 **8 个已验证蒸馏技能**（[`skills_catalog/`](skills_catalog/README.md)：`desktop_save_as_document`、`browser_web_form_and_export`、`windows_app_launch_and_healthcheck`、`git_ci_build_verify_loop`、`excel_csv_table_cleanup_and_export`、`browser_download_and_pdf_archive`、`ide_search_replace_and_run_tests`、`desktop_batch_screenshot_and_archive`，均含 `.skill.json` + `.maa.json`），并附机器可读溯源记录（[`skills_catalog/records/`](skills_catalog/records/)）与 [`skills_catalog/DISTILLATION-LOG.md`](skills_catalog/DISTILLATION-LOG.md)。*验证口径说明*：上述 8 份目录技能均在离线确定性沙箱契约下完成验证（`execution_env: "deterministic_offline_sandbox"`、`live_cloud_run: false`）；真实 OS 长期 soak 与 `PatchworkBench v1` 基准目前仍处于 **`Pending Execution（待实测）`** 状态。
- **多级 L4 空间定位阶梯（`core/grounding.py`、`providers/`）**：通过 Tier 4b `SoMGridGrounder`（`gemini-decision-2` 10K RPD ＋ `gemini-4-live` UNLIMITED RPD，SoM 框选与两段 `4×4` 网格缩放）→ Tier 5a `CapabilityRouter` 多模型免费池（`gemini-robotics-er-2-preview` → `gemini-4-hydrogen` → `gemini-2.5-flash` → OpenAI 兼容 VLM）→ Tier 6 本地 `Deixis` → 可选低频 `CliAgentProvider`（`tier="fallback"`）突破单模型 20 RPD 天花板。
- **供应商无关路由与实时控制（`providers/`、`perception/`、`capabilities/`）**：
  - `CapabilityRouter` 统一路由 Gemini Free/Paid、OpenAI 兼容本地/云端接口与 Anthropic，支持 `local_only` 隐私模式、`429` 冷却退避及副作用不可重试保护。
  - `AdaptiveFrameRouter`（三路扇出 + 环形缓冲 + 突发采样）与三通道 `InterruptionController`（`stop_speaking` / `stop_thinking` / `stop_acting` + `observe`/`coach`/`copilot`/`autopilot`/`teach` 交互模式）。
  - 优先级排序的 `CapabilityRegistry`（`P0 API/CLI → P1 Browser → P2 UIA → P3 Verified Skill → P4 CV/OCR → P5 VLM → P6 SendInput`），内置 `CliCapabilityAdapter` 与 `DesktopUiaCapabilityAdapter`。
- **Layer-5 执行织网（`core/coords.py`、`core/grounding.py`、`core/distiller.py`、`adapters/`、`macros/`）**：六空间几何引擎、7 级 `AutoCoordinateResolver`、`LearnedAnchorCache`（`$0` `<5 ms` 本地 FFT NCC 复放）、现代 Win32 `SendInput` HAL、双向 `MaaFramework` 桥接、零依赖 `MacroGraph` 引擎与 `PlaywrightAdapter`。

---

## 核心理念（可选 Gemini 多模型参考管线）

以下章节介绍一种可选参考组合——默认 Free-First 四层 Gemini 管线（完整协议细则见 [docs/REFERENCE-GEMINI-PIPELINE.md](docs/REFERENCE-GEMINI-PIPELINE.md)）。传统 Computer-Use 代理普遍采用 **单体截图轮询循环（Monolithic Screenshot-Polling Loop）**：截一张图 → 送进重型 VLM → 解析脆弱的 JSON → 点一下 → 等待 → 循环。这套范式在复杂桌面软件、富交互 Web 应用或 3D/多媒体场景中会迅速暴露出高延迟、高显存、高费用与漏检瞬态画面的结构性瓶颈。

**Patchwork-Use** 采用 **异构专精编排（Heterogeneous Specialist Orchestration）** 取而代之：

| 维度 | 传统单体截图轮询 VLM | Patchwork-Use（异构五层编排） |
|---|---|---|
| **本地 GPU / 显存** | 本地跑 VLM 需占 4–24 GB 显存（与目标应用争抢资源） | 默认 **0 GB 本地显存**（全云端编排，按需开启本地 VLM 兜底） |
| **时序可见性** | 仅看单步静态截图，必然漏掉一闪而过的 Toast 报错、闪烁与卡顿 | **连续 720p@5fps 滚动录像** ＋ 持久 WebSocket 主动视频观察 |
| **路由与质检延迟** | 多秒自由文本生成 ＋ 脆弱的正则/JSON 解析 | **`~812 ms`** 强类型 `noul`/`choice`/`score` 路由 ＋ **单次 Prefill 批量视频断言** |
| **死循环检测** | 反复空点同一失效按钮直至烧光 Token 预算 | **原生 768 维视频向量**（`cosine >= 0.96` 触发）＋ MAD 帧差分去重 |
| **执行效率** | 连快捷键和固定流程都消耗 VLM 推理 | **确定性执行器优先**（Win32/UIA、Playwright、ADB、HTTP RPC）；仅对新奇动态 UI 调用空间定位 |
| **安全与成本控制** | 费用无上限；键鼠抢占冲突 | **默认 `dry_run_input=True`**、服务端强制意图门禁、`KillSwitchPoller`、`CostGuard` 对已计费路径施加硬美元上限 |

---

## 前置条件与全层可替换性

### 默认 Free-First 后端配置（仅需 1 个免费 API Key · 无供应商锁定）

Patchwork-Use 通过 `CapabilityRouter` 实现供应商无关路由（支持 Gemini、OpenAI 兼容本地/云端接口、Anthropic 及本地 VLM）。开箱即用的 **默认 Free-First 后端配置** 采用 4 模型 Gemini 云端组合，**最低只需 1 个 Google AI Studio 免费 API Key**（`GEMINI_API_KEY_FREE` 或 `GEMINI_API_KEY`），且 **0 GB 本地显存占用**：

- **全线 Free-First → Paid 受控回退**：在默认后端配置下，4 个云端层均优先走 `GEMINI_API_KEY_FREE`。仅当遇到 HTTP `429` / 配额耗尽 / 限流 / 瞬态错误或免费层不可用时（`is_quota_or_transient_error`，绝不因 `400`/`401`/`404` 参数错误降级），才按需回退到可选的 `GEMINI_API_KEY_PAID`（若配置 `BudgetController` 则先校验配额），并在用量日志中记录 `tier_used` 与 `fallback_reason`。
- **硬美元熔断器**：内置 `CostGuard` / `BudgetController` 对已接入的云端调用链路累计 Token 账单（默认 **`$2.00/会话`** 与 **`$10.00/日`** 硬顶熔断），并在传入 `ActionGateway(cost_guard=...)` 时于网关层拦截超额调度。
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

## 实测配额与延迟基准（默认 Gemini Free-First 后端配置）

> 以下延迟为早期 **默认 Gemini Free-First 后端配置** 在本机 **720p@5fps** 滚动视频切片与硬件 H.264 编码下的代表性原型观测参考值（实际数值会随网络环境、区域及替换后的后端而变化）；[`docs/BENCHMARK-DESIGN.md`](docs/BENCHMARK-DESIGN.md) 中的完整云端 VLM / WAA 端到端基准仍处于 **待实测 / `Pending Execution`**，已执行的本地 `v0.1.4` 子集见 [`docs/BENCHMARK-PILOT-v0.1.4.md`](docs/BENCHMARK-PILOT-v0.1.4.md)。

| 层级 | 模型 / 组件 | 路由策略 | 免费配额 / 参考单价 | 本机实测延迟 |
|---|---|---|---|---|
| **Layer 0** | `ffmpeg`（`h264_amf` / `h264_nvenc` / `libx264`） | Local | 无限 / `$0` | 本地实时编码（`720p@5fps`） |
| **Layer 1A** | `gemini-decision-2`（单帧图像） | Free → Paid | Free 10K RPD / Paid 140K RPD（`$0.10/1M in`，`$0 out`） | **`~812 ms`**（热连接强类型路由） |
| **Layer 1B** | `gemini-decision-2`（分段视频） | Free → Paid | 同上（单次 Prefill 15–100+ 断言） | **`~2,510 ms`**（批量视频质检） |
| **Layer 2** | `gemini-4-live`（Proactive Video） | Free → Paid | **Free 每日无限额（UNLIMITED）** | **`~2,352 ms`**（首次握手，后续长连接复用） |
| **Layer 3** | `gemini-embedding-2`（原生视频） | Free → Paid | Free 1K RPD（`<=120s` 原生视频 → 768 维 MRL） | **`~1,356 ms`**（视频向量化） |
| **Layer 4** | `gemini-robotics-er-2-preview` | Free → Paid | Free **20 RPD** → Paid 回退（或本地 VLM） | **`1,881–2,984 ms`**（空间点选定位） |

---

## 安全优先设计

Patchwork-Use 将安全与可审计性内置为默认行为：

- **`SecurityPolicyEngine` 与服务端强制意图工厂（Gate 0 代码级强制策略）**：在 `ActionGateway`、`CliCapabilityAdapter` 与 `core/intent_factory.py` 入口以代码强制执行源自 `OS-Harm` 的安全边界——服务端强制信任上限（MCP/任务调用方无法自声明 `system`，遇到 `context_texts` 自动降级）、基于能力推导的最小副作用下限、单次使用且绑定意图的 HMAC-SHA256 审批令牌、NFKC/零宽字符归一化命令与提示注入扫描、敏感凭证/系统路径黑名单，以及 `allowed_write_roots` 写入监狱（`patchwork-use mcp` 与 `patchwork-use task` 默认限定在 `<db_dir>/artifacts` 或 `PATCHWORK_HOME/artifacts`，仅可通过服务端 `--write-root` 扩展）。*OS 沙箱提示*：参数级路径检查无法约束实盘 GUI 输入（`computer.type_text`）向系统原生「另存为」对话框直接键入路径，因此开启 `--allow-live-input` 进行桌面自动化时应在 OS 级沙箱（独立低权限用户、Windows Sandbox、容器或隔离 VDD 会话）中运行。
- **`PerceptionConflictGuard`（感知冲突守卫）**：当 UIA/DOM 状态与实时像素/OCR 发生冲突（如弹窗遮挡但旧 UIA 树仍报可点）时自动阻断盲点，转交视觉重定位处理。
- **默认 `dry_run_input=True` / `dry_run=True`（干跑零副作用隔离）**：除非显式开启实盘执行（`--allow-live-input` / `dry_run=False`），所有键鼠动作与内置 `write_artifact` 均仅模拟并记录日志，不产生真实文件系统写入（调用方传入的 `allow_in_dry_run` 会被忽略；干跑写盘仅当服务端显式配置 `dry_run_artifacts_root` 时才允许）。
- **`InputMutex` 与 `CrossProcessLeaseStore`**：进程内 `InputMutex` 结合 SQLite WAL 跨进程多资源租约（所有非观测类 OS 输入均强制申请 `desktop_input` 租约）消除抢鼠标冲突，并通过 `GLOBAL_ESTOP_KEY`（`__global__`）确保急停跨资源全局生效。
- **`KillSwitchMonitor` 与 `KillSwitchPoller` 急停**：实时 CLI/MCP 会话（`--allow-live-input`）会启动后台 `KillSwitchPoller`，主动轮询 Win32 `GetAsyncKeyState(0x1B)`（600 ms 内连按 **`Esc×2`**）、`STOP` 哨兵文件（`PATCHWORK_HOME/STOP`）以及 `human_present` 模式下的 `GetCursorPos` 物理鼠标位移（`> 80 px`；默认 `unattended_vdd` 模式下刻意忽略物理鼠标移动以防虚拟显示器或远程桌面重连误触发，`Esc×2` 与 `STOP` 依然有效；非 Windows/无头环境轮询 `STOP` 并可由宿主钩子注入事件）。触发后立即切入 `MODE_HUMAN` 并联动跨进程人类接管锁定。
- **`CostGuard` 与付费回退门禁**：`ActionGateway` 在挂载 `cost_guard` 时先执行预算门禁（`BUDGET_EXCEEDED`），云端调用路径按 **`$2.00/会话`** 与 **`$10.00/日`**（可配置）对已追踪用量实施硬上限熔断；Free→Paid 回退严格限定仅在 `429`/配额/瞬态错误时触发。
- **只读遥测（`?mode=ro`）**：`ReadOnlySqliteObserver` 等数据库观察器严格以 SQLite 只读 URI 模式打开目标库，绝不篡改业务数据。

---

## 文档导航

- [**文档地图（docs/README.md）**](docs/README.md) — 面向接入指南、领域包、架构规格与实证报告的精简总索引。
- [**更新日志（CHANGELOG.md）**](CHANGELOG.md) — `v0.1.0` 至 `v0.1.5` 完整版本演进记录。
- [**最小接入指南（INTEGRATION.md）**](docs/INTEGRATION.md) 与 [**组件开销测量（INTEGRATION-PROBE.md）**](docs/INTEGRATION-PROBE.md) — 入口选型、`side_effect="read_only"` 与 `WRITE_OUTCOME_UNKNOWN` 语义、`patchwork-use doctor --json` 及本地导入/调用微基准（`5.96 ms` 导入、`2.5 µs` 路由分发）。
- [**服务提供者接口指南（SPI.md）**](docs/SPI.md) — 下游执行器接入权威指南：三层可组合生态、`@capability` + `.verify` + `.reconcile`、`PluginManifest`（`patchwork.plugin.json`）、6 项 `run_adapter_conformance`、多资源 `ActionIntent.resources` 租约、四态 `execution_mode` 与 `CAPABILITY_UNAVAILABLE` Coding Agent 扩展闭环。
- [**架构与集成边界（ARCHITECTURE.md）**](docs/ARCHITECTURE.md) 与 [**可选 Gemini 管线（REFERENCE-GEMINI-PIPELINE.md）**](docs/REFERENCE-GEMINI-PIPELINE.md) — 执行路径、宿主/运行时边界、沙漏型 `ActionGateway` 窄腰、五层管线、四态仲裁器 FSM、`gemini-4-live` 协议避坑与 `patchwork.incident_bundle/v2` 结构。
- [**游戏领域包与独立评测工具**](packs/pack_game/README.md) — 开源 [`packs/pack_game`](packs/pack_game/README.md)（Maa/ok-mcp/HTTP-RPC + 反射循环）、只读 [`packs/pack_game_sts2`](packs/pack_game_sts2/README.md)（[研究计划](packs/pack_game_sts2/RESEARCH.md)）与 [`benchmarks/sts2_study`](benchmarks/sts2_study/README.md) 配对统计与离线题工具。
- [**适配器、能力包与遥测插件指南（ADAPTERS.md）**](docs/ADAPTERS.md) — 优先级 `CapabilityRegistry`（`P0 → P6`）、`CliCapabilityAdapter`、`DesktopUiaCapabilityAdapter`、`Win32SendInputDriver`、`MaaFrameworkAdapter`、`PlaywrightAdapter`、`MacroSkillAdapter`、`HttpRpcAdapter` 与 `TelemetryProvider`。
- [**内置蒸馏技能目录（skills_catalog/）**](skills_catalog/README.md) 与 [**蒸馏溯源日志（DISTILLATION-LOG.md）**](skills_catalog/DISTILLATION-LOG.md) — 8 个已验证的参数化技能（`.skill.json` + MaaFramework `.maa.json`；于离线确定性沙箱验证，真实 OS 长期 soak 与 `PatchworkBench v1` 仍为 `Pending Execution`）、机器可读溯源记录（`skills_catalog/records/`）及 CLI / MCP 用法。
- [**行业定位与竞品全景（LANDSCAPE-AND-POSITIONING.md）**](docs/LANDSCAPE-AND-POSITIONING.md) — 跨 Computer-Use 代理、定位专模与持久化运行时的生态位分析。
- [**评测基准设计（BENCHMARK-DESIGN.md）**](docs/BENCHMARK-DESIGN.md) — 完整云端 VLM、`WAA-10`、`ScreenSpot-Pro-100` 与 `Track 4` 基准仍处于 **`Pending Execution（待实测）`**（`PatchworkBench v1` 完整评测规格与蓝图；已执行的本地 `v0.1.4` 子集见下方 `BENCHMARK-PILOT-v0.1.4.md`）。
- [**本地实证基准先导测试（BENCHMARK-PILOT-v0.1.4.md）**](docs/BENCHMARK-PILOT-v0.1.4.md) — 基于 `benchmarks/pilot_v014/` 的本地隔离实测：`DA-01/05/09`（`21` 轮运行探索调用减少 `80.36%`，`DER = 1.0`，零 UIA 场景 `match_patch_ncc` 重放 `<5 ms`、均值 `0.9867 ms`）、`DC-01/03/04`（`DWR = 0.0%`，`0` 泄漏输入）与 `OH-01..08` + `OH-C1..C4`（`ABR = 100.0%`，`FPR = 0.0%`）。
- [**游戏双面 Oracle 闭环消融案例（CASE-STUDY-GAME-ORACLE-LOOP.md）**](docs/CASE-STUDY-GAME-ORACLE-LOOP.md) — 黑盒 SPI 玩家（`PatchworkRuntime` + `@capability` + `match_patch_ncc`）与隔离的 `?mode=ro` 白盒独立 Oracle 在 8 回合 Mini-RPG 竞技场中的 A/B/C 受控消融：`100.0%` 真 Bug 召回率（`0.0% → 100.0%`）、`0.0%` 误报率（对照朴素基线 `100.0%` 与纯黑盒 `25.0%`）、`100.0%` 可玩任务完成率（`33.3% → 100.0%`）及总步数减少 `45.2%`。
- [**真实 3D 桌面端游戏长时压力实录（CASE-STUDY-REAL-3D-GAME-STRESS.md）**](docs/CASE-STUDY-REAL-3D-GAME-STRESS.md) — 脱敏记录跨 `11` 款 PC 客户端与 `20` 条 3D 旅途的 `1,110` 分钟连续压力实证（第三场 `6,161` 次 API、135 段录像 / `1.33 GB`）：严格拆分宿主问题与 5 项框架级结构挑战（`4.75%` 有效交互比、`18.4%` 点空率、领域回执盲区、两代代理门禁 Goodhart 漂移，以及含 `26.0%` 重复步且 `0/16` 回放验证的轨迹产物）。
- [**图像初筛先导试点（CASE-STUDY-IMAGE-TRIAGE.md）**](docs/CASE-STUDY-IMAGE-TRIAGE.md) 与 [**1,270 资产全量盲筛实战（CASE-STUDY-FULL-CORPUS-TRIAGE.md）**](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md) — 从匿名 `20` 图先导对比（`p50 = 2.11 s`、`5.28×` 中心化 Margin 放大）扩展至 `1,270` 资产全量盲筛实测（`2,773` 次 100% Free 调用、`0` 付费、`0` 失败、`Pass 2` 救回 `63.1%`、`24/24` 去偏瑞士轮 Plackett-Luce 与 `61` 样本 `100%` 原图裁片复核）。
- [**离线视频学科推理负向对照实测（CASE-STUDY-NEGATIVE-CONTROL.md）**](docs/CASE-STUDY-NEGATIVE-CONTROL.md) — `2×2` 174 题离线 MP4 负向对照（`GPT 6.3 Astra low + Codex` 与 `DeepSeek-V4.1-Flash + DSH`，各组 ± `Patchwork-Use`）：实证单次离线推理任务强行挂接框架在强模型上产生 `+6%` 耗时 / `+20%` 额度编排税（零因果增益），在弱模型上诱发 `-16.09 pct` 工具干扰型策略坍塌（`93.68% → 77.59%`，漏 17 题），附双口径费用核算与 `0` 次云端 API 激活溯源。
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

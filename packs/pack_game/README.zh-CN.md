# patchwork-pack-game

面向 **Patchwork-Use** 的通用游戏自动化、本地高速反射循环与多信号 QA 验证领域包（Domain Pack）。

> **适用范围与合规声明**
>
> `patchwork-pack-game` 严格定位于**单机游戏、自托管测试服、本地沙盒环境及经授权的自动化 QA 测试**，不面向在线竞技多人反作弊环境或未经授权的线上服务。

## 核心能力

- **可插拔多后端抽象（`GameBackendProtocol`）**：
  - `MaaFrameworkBackend`：懒加载 `maafw` 任务与管线执行后端
  - `OkMcpBackend`：兼容 ok-script MCP Streamable HTTP / SSE 协议后端
  - `GenericRpcShimBackend`：轻量级 JSON-RPC / HTTP 适配后端
  - `Win32LocalBackend`：本地桌面输入（`Win32SendInputDriver`）与窗口截帧后端
  - `InMemoryMockBackend`：零外部依赖的确定性状态机仿真后端，内置故障注入模式（`silent_noop_mode`、`visual_conflict_mode`、`cold_restart_rollback_mode`、`curtain_ticks`）
- **三速执行架构**：
  - **本地高速反射循环（`<50 ms`）**：`ReflexLoopEngine` 纯本地运行，支持黑屏过场/意外弹窗优先级中断抢占、多帧投票防抖与 ROI-MAD 卡死检测，热路径零 LLM 调用
  - **Layer-4 多级定位阶梯（`GameGroundingBridge`）**：`LearnedAnchorCache` → UIA / 模板 / OCR / SoM → `SoMGridGrounder` → 预算受控兜底，并支持点击后 ROI-MAD 验证与锚点晋升
  - **Code Mode 与 MCP v2**：支持 `Session.run(...)` 单回合脚本执行与标准 8 工具 `PatchworkMcpV2Server` 协议面
- **四信号 QA 验证与防假通过门禁**：
  - 只读 SQLite（`?mode=ro`）/ 状态表变更比对（`game.state_mutated`，拦截静默空操作假通过）
  - 客户端/服务端增量日志错误扫描（`game.telemetry_clean`）
  - 冷重启持久化校验（`game.cold_restart_persisted`）
  - `EvidenceFusion` 视觉与语义冲突检测（`game.no_visual_telemetry_conflict`）
  - 五层架构合规检查（`game.architecture_compliant`）
  - 高危破坏性操作 `@commit_point` 显式确认门禁（`game.commit_destructive`）
- **内联技能蒸馏**：
  - 自动将执行轨迹经 `SkillCompiler` 编译为 `VerifiedSkill`，通过 `OutcomeVerifier` 负样本与正样本双门禁后落盘 `SkillRegistry` 并导出 MaaFramework Pipeline JSON。

## 快速开始

```bash
# 运行零依赖离线演示（验证 6/6 一致性、本地反射循环 P95 < 50ms、后端回退、Code Mode、MCP v2）
python -B -X utf8 packs/pack_game/examples/demo_game_pack.py
```

## 领域包接口总览

| 类别 | 名称 |
|---|---|
| **能力 Capabilities (10)** | `game.run_task`、`game.stop_task`、`game.click_target`、`game.send_key`、`game.input_sequence`、`game.wait_state`、`game.reflex_run`、`game.observe_telemetry`、`game.distill_skill`、`game.commit_destructive` |
| **观测器 Observers (4 域)** | `game.window`、`game.state`（含次级 `game_visual_cv`）、`game.telemetry`、`game.visual` |
| **验证器 Verifiers (5)** | `game.telemetry_clean`、`game.state_mutated`、`game.cold_restart_persisted`、`game.no_visual_telemetry_conflict`、`game.architecture_compliant` |
| **配方 Recipes (4)** | `game.dismiss_overlays`、`game.execute_journey`、`game.farming_loop`、`game.qa_wave` |

## 跨平台兼容性

所有可选操作系统与游戏运行时依赖（`maafw`、`mss`、`cv2`、`rapidocr`、`ctypes.WinDLL`）均采用懒加载机制，确保在 Windows 与 Linux CI 环境中均可零依赖导入并完整通过离线测试。

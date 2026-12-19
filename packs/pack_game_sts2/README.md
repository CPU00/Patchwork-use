# pack-game-sts2 · 《杀戮尖塔 2》只读观察与核对

[玩家对照、上下文与判负实验](../../benchmarks/sts2_study/README.md) 提供独立配对计分、公开结果复算和可穷举的离线题。

本包把一个战斗决策点送入 Patchwork Session。**没有出牌、结束回合、点击或重试写入能力**。控制者由宿主选择。若现成 Mod 直接打牌即可满足需求，可跳过此包。研究范围、取舍及下一阶段见[研究计划](RESEARCH.md)。

## 从仓库根目录运行

Python 3.12+，使用当前工作区的 Patchwork-Use。命令使用离线合成局面和像素，不访问游戏或模型服务。首次安装依赖可能联网。

~~~bash
python -m pip install -e ".[dev]" -e "./packs/pack_game_sts2[vision]"
python packs/pack_game_sts2/examples/inspect_game.py native
python packs/pack_game_sts2/examples/inspect_game.py visual
python packs/pack_game_sts2/examples/inspect_game.py hybrid
python packs/pack_game_sts2/examples/inspect_game.py hybrid --require-marker
python -m pytest packs/pack_game_sts2/tests
~~~

| 示例 | 输入 | Agent 能看到什么 | 宿主看到什么 |
|---|---|---|---|
| native | [合成快照](examples/decision.json) | 两个出牌候选，同名牌按实例区分 | 无视觉 |
| visual | 只有合成图像 | 遮挡标记、帧号、时间与像素距离，无候选 | 无桥、无内部手牌数据 |
| hybrid | 同一快照 + 遮挡 | 与 native 相同的决策内容 | 独立的 conflict |
| hybrid --require-marker | 同上 | 暂缓，候选清空，原因 visual_hold | 同一 conflict |

示例为便于人类对照同时打印 agent 和 host_only。**不要把整段 CLI 输出喂给模型。** 在真实接入中只传递下方的 agent_view。默认旁路可保留原生候选，不可当作实机动作放行依据。会话的 ok 代表成功取得检查报告，不能代替 reason 和候选检查。

## 已有本地桥或录制数据

- 在自己的单机测试档运行 CharTyr STS2-Agent 时，明确选择该实例的 HTTP 端口。下例的 8080 仅为示意。请核对健康信息中的 PID、游戏与 Mod 版本。命令只发送 GET /health 和 GET /decision-snapshot，限 IPv4 回环，不扫描端口、不跟随重定向。当前没有自动匹配游戏窗口的功能。
- 本地快照文件须为 /decision-snapshot 的完整响应，包含 ok、data.state 及 data.available_actions。支持 compact v14 战斗投影。其余界面保留屏幕和动作名，不推断参数。桥失败不切换到键鼠。

~~~bash
python packs/pack_game_sts2/examples/inspect_game.py native --port 8080
python packs/pack_game_sts2/examples/inspect_game.py native --snapshot my-snapshot.json
~~~

## 宿主接入

下例使用外部已绑定窗口的游戏帧。单个 ScreenEvidence 仅属于一个实例、一个窗口、一次采集会话。设备或窗口切换、分辨率改变、重新绑定或帧号重置时重新创建。source 是生产者标签，不能证明窗口身份，宿主需另行核对 PID/HWND。通用 Game Pack 的 [TimestampedFrame](../pack_game/src/patchwork_pack_game/capture.py) 可直接作为 frame。时间戳使用与 probe 同一时钟的纳秒值，默认 Unix 时间。

~~~python
from collections import deque
from patchwork_use.runtime.session import Session
from patchwork_pack_game_sts2 import LocalBridge, Probe, ScreenEvidence, TemplateProbe, create_sts2_pack

# host 配置：ready_crop、blocked_crop 是同一固定 HUD 区域的两份本地 PIL 图像
detector = TemplateProbe(viewport_size, roi_xyxy, ready_crop, blocked_crop)
screen = ScreenEvidence(source=frame_source_label)
audits = deque(maxlen=128)


# 在宿主已有帧回调中执行。保留采集时间，不用识别完成时间替代。
def on_frame(frame):
    screen.push(frame, detector(frame.image))


bridge = LocalBridge(port)
probe = Probe("hybrid", snapshot=bridge.snapshot, visual=screen)
with Session(packs=[create_sts2_pack(probe, audits=audits)]) as session:
    response = session.act("sts2.inspect")
    if response.ok:
        agent_view = response.data["result"]["observation"]
~~~

- **Native** 只传 snapshot。**Visual** 只传 visual，构造时拒绝额外传入 snapshot。**Hybrid** 必须同时传两者。需要强制检查时显式选择 policy="require_marker"。
- Probe.observe() 是宿主调试视图，含审计信息。只有经 create_sts2_pack 注册的 sts2.inspect 区分 Agent 与旁路。shadow 输出标为 native，表示给决策者的证据来源。实际采用的 policy 与观察结果保留在宿主 audits 中。未提供容器则不保存。
- 模型或 OCR 可在宿主侧生成 Signal，失败时应发布 unknown。禁止把原生字段伪装成视觉结果。模板探针只认识同一处局部标记，无法证明整幅画面可交互，也不能识别任意卡牌。图像不写盘、不自动上云。要保存原始片段供复核，由宿主单独选择。

## 用本地截图复核视觉

运行 `python -m patchwork_pack_game_sts2.replay recording/clip.json`。以下为清单格式示例，需提供自己的 PNG。size 是原图宽高，roi 是左上与右下坐标（右、下不含）。两张参考裁片尺寸应为 60×40，逐帧图片为完整 1280×720。ms 必须严格递增。不要用校准图本身作真实评估样本。

~~~json
{
  "size": [1280, 720],
  "roi": [1100, 560, 1160, 600],
  "ready": "marker.png",
  "blocked": "overlay.png",
  "frames": [
    {"ms": 0, "file": "000.png", "label": "ready_marker"},
    {"ms": 80, "file": "001.png", "label": "ready_marker"},
    {"ms": 130, "file": "002.png", "label": "blocker"},
    {"ms": 210, "file": "003.png", "label": "unknown"}
  ]
}
~~~

输出 confusion 按真值→判定计数，包含 unknown。blocker→ready_marker 是危险误放，ready_marker→blocker 是误拦。连续两帧策略使首帧也可能判为 unknown。工具只复核已给帧，不模拟网络和识别延迟，不计算未被采样的事件。

# ai-egress-guard

GPT 出口自愈守护：让走 Clash 代理的 ChatGPT/Codex 订阅链路（`chatgpt.com/backend-api`）在节点劣化、被风控封禁、机场整池抖动时**自动切换、自动恢复**，并带一个 macOS 菜单栏（SwiftBar）状态面板。

> 诞生背景：mihomo 的延迟探测可能将 403 风控页也记为「有延迟」。守护在故障切换时再对 ChatGPT 端点发起未认证请求，只接受 HTTP 401/200；这比单纯看延迟更严格，但仍不能证明账号或模型可用。

## 架构

```
DSH / ChatGPT App 的 GPT 请求
   → chatgpt.com/backend-api
   → Clash (127.0.0.1:7897)
   → 规则: chatgpt.com / openai.com / oaistatic.com / oaiusercontent.com → AI-AUTO 组
   → AI-AUTO 当前选中的节点 → 出口
                    ↑
        ai-egress-guard 每 30s 巡检一次；scout 每 60s 维护备胎与地区表
```

### 只自动选日本出口

节点名字（香港/日本/…）不等于实际出口。守护用 `node_probe.py` 为每个候选起一个**短命的隔离 mihomo 核心**（随机环回端口、不切业务组、不影响在途请求），真实请求 `chatgpt.com/cdn-cgi/trace` 取出口地区，再对日本出口无凭据请求 `/backend-api/me` 看 OpenAI 是否可达。两层证据分开记在 `~/.dsh/state/ai-egress-regions.json`：

- **第一层 地区**：AI-AUTO 全部成员首次普查一轮跑完（并发 2）；日本节点约每 3 小时复查；连续 3 次有效非日本降为每天一次；超时/解析失败等“未知”不算非日本，按 15min→3h 退避重试。
- **第二层 OpenAI 可达**：只对日本节点测，每天复查一次；非日本节点不发 OpenAI 请求。
- **备胎资格 = 日本地区记录有效（6h 内）且 OpenAI 可达**，两层缺一不可。故障恢复的自动切换同样只用合格节点；找不到时宁可中断（`no_japan_candidate`），不主动切到已知非日本或直连。手动应急跨区由用户在 Clash 里操作。

### 按需维护备用节点

健康时不主动换出口。后台维护最多两个备胎：约每 5 分钟隔离复测其出口地区和无凭据 OpenAI 可达性，并进行延迟粗测；地区未知、非日本或端点不可达时撤除备胎资格。不足时补位，优先用已有日本记录的节点，再按组成员顺序找新候选；备胎补充每 5 分钟最多检查 4 个新候选，首次普查与定期复查不计入此预算。每次自动切换候选之前，再隔离实测日本出口及端点可达性，未通过则跳过。定时任务可能因网络或其他工作推迟，并非严格保证每 5 分钟完成。全体候选不可用时程序可能恢复起始节点并进入冷静期；起始节点的地区未必仍是日本。

### 判定与切换流程

1. **探针**：每 30s 走代理请求 `GET https://chatgpt.com/backend-api/me`，只认 401/200；未认证的 401 不证明账号、模型或长连接可用。
2. **确认**：首次失败后间隔 2 秒重试，仍失败且基础网络正常才进入恢复流程；实际耗时取决于探测超时。
3. **两段式扫描**（切换过程不惊动在途连接的其它候选）：
   - 粗筛：对订阅内节点走 `GET /providers/proxies/{provider}/{node}/healthcheck`（旧版误用全局 `/proxies/{node}/delay`，对订阅节点一律 404，导致备胎始终为零），**完全不切组**，在途请求不受影响（注意 mihomo 把 403 也算有延迟，粗筛只当初筛）；
   - 终审：粗筛通过者切组做真探针，401/200 才算数，一轮典型只切 1 次组。
4. **不抢方向盘**：检测到用户在 Clash Verge 里手动选了节点，守护停止自动切换。
5. **全灭**：恢复起始节点，冷静期（120s）后自动重扫。

## 组成

| 文件 | 作用 |
|---|---|
| `ai-egress-guard.py` | 核心实现（纯标准库 Python3） |
| `region.py` | 地区表：两层记录（地区 / OpenAI 可达）与各自的复查节奏 |
| `node_probe.py` | 隔离逐节点探测：短命 mihomo 核心，真实取出口地区 + 无凭据 OpenAI 可达（依赖 PyYAML、lsof、Clash Verge 自带 mihomo） |
| `ai-egress-guard.sh` | 稳定入口壳（launchd / SwiftBar / 手动都调它） |
| `launchd/com.b612.ai-egress-guard.plist` | 30s 一轮巡检（跑完即退，无常驻内存） |
| `launchd/com.b612.ai-egress-scout.plist` | 60s 一轮后台待命侦察（维护备胎与地区表） |
| `swiftbar/status.30s.sh` | 紧凑菜单：打开时刷新，悬停查看完整节点名。「查看日志」分三类，「更多设置」含合盖开关和面板刷新。按住 ⌥ 点图标可显示 SwiftBar 管理项。 |
| `install.sh` | 一键部署 |

## 安装

前置：macOS + Clash Verge（mihomo 内核）+ SwiftBar（可选，仅面板）。

1. 在 Clash 配置里准备 `AI-AUTO` 选择组与分流规则（建议放订阅 profile 的增强层）。可选：创建 `~/.dsh/state/ai-egress-subscriptions.json`，写入节点名到订阅 ID 的 JSON 对象，例如 `{"节点 A":"订阅 1","节点 B":"订阅 2"}`。名称须与组成员完全一致；缺失、无效或未识别的归属不会猜测。此文件只用于备胎选择，不包含节点连接配置，也不会自动同步订阅。
2. 设置 Clash 外部控制器（unix socket）密钥，并通过环境变量告诉守护：
   ```bash
   export CLASH_API_SECRET='你的密钥'   # launchd 环境可在 plist 加 EnvironmentVariables
   ```
3. 部署：
   ```bash
   ./install.sh
   ```
4. 手动跑一轮验证（健康时静默、exit 0）：
   ```bash
   bash ~/.dsh/bin/ai-egress-guard.sh && echo OK
   ```

## 状态与日志

| 路径 | 内容 |
|---|---|
| `~/.dsh/state/ai-egress.json` | 当前状态：`status` / `node` / `checked_at` / `success_at` |
| `~/Library/Logs/ai-egress-guard.log` | 巡检与事件日志（fault_confirmed / candidate_* / unavailable / origin_restored / healthy …） |
| `~/Library/Logs/ai-egress-guard.launchd.log` | launchd 标准输出 |
| `~/.dsh/state/ai-egress-standbys.json` | 备用候选缓存（侦察产出） |
| `~/.dsh/state/ai-egress-regions.json` | 地区表：每个节点的地区记录与 OpenAI 可达记录、下次复查时间 |
| `~/.dsh/state/ai-egress-scout-budget.json` | 新候选滚动预算（每 5 分钟最多 4 个） |

## 探测流量统计

部署后可运行 `~/.dsh/bin/ai-egress-traffic-report.py` 查看当天统计。账本保存在本机 `~/.dsh/state/ai-egress-traffic-live.jsonl`，只从启用计量后开始记录，不记录节点、IP、账号或密钥。隔离内核的代理逻辑字节、守护请求的 HTTP 正文字节分别统计（请求头和响应头不可可靠区分，记为未知），不能直接相加当作机场账单；共享生产内核发出的延迟检查无法单独归因字节，单独记为未知次数。两类字节均不包括完整的外层隧道和链路开销，异常退出或记账失败可能产生缺口。

## 实测数据（2026-11，单用户 Mac）

- 历史日志中曾出现故障确认后 1–5 秒恢复的个例；并非速度保证，检测窗口、扫描及节点响应均影响耗时。
- 所有候选不可用时，恢复时间取决于网络和服务端恢复情况。

## 设计取舍

- **不用 Clash 原生 url-test/fallback**：健康检查语义不对（403 算健康），组内成员探测也无法表达「业务可用」。
- **粗筛 ≠ 终审**：`/delay` 探测快且不切组，但会被 403 骗；最终以带真实探针的切组验证为准。
- **一次探测 ≈ 44KB 流量**（含隔离核心启动、TLS、两个请求）；稳态每天估算 <50MB，首次普查 73 节点约 2 分钟、≈3MB。
- **不能保证每次业务请求都从日本出去**：同一节点短时间内出口 IP 也会变化；地区表只是「最近一次实测」的记录，不是承诺。
- **兜底节点是静态快照**：跨订阅节点定义注入增强层后不随那个订阅的更新变化，失效时守护自动跳过（无害），需要定期人工/脚本同步。

## License

MIT

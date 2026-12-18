# ai-egress-guard

macOS 上的 OpenAI 日本出口守护。对经过 Clash 规则分流的 ChatGPT、Codex 等请求，只在预先批准的日本线路之间切换；没有合格节点时选择 `REJECT`，继续尝试恢复。Gemini 等其他服务不进入这个组。

## 保护边界

```text
浏览器 / Codex / DSH → Clash 规则模式
  ├─ chatgpt.com、openai.com、oaistatic.com、oaiusercontent.com 及其子域名
  │    → OPENAI-JP（select）→ 白名单内的日本节点或 REJECT
  └─ 其他目的地 → 原有规则
```

这是代理层策略，不接管系统网络，不开启 TUN、不修改防火墙、不解密 HTTPS。绕过代理、全局模式、未覆盖的域名和已有连接不受这套分流保证。节点的上游落地可能在两次探测间变化；控制器不可用时也不能假定阻断已执行。**节点限制是静态的，实际地区是定时核验的，不是逐请求保证。**

## 一条主力，故障时并行选线

单个常驻守护订阅 Clash 的 `OPENAI-JP` 拨号失败告警和 macOS 网络变化通知，另每 30 秒兜底巡检。事件只触发复查，不直接换线。检查期间抑制自身告警，连续通知会合并；监听断开自动重连。不一定每次断流都有拨号告警。

1. **平时只查主力。** 经生产代理匿名检查 `https://chatgpt.com/cdn-cgi/trace` 的 `loc=JP`，再检查 `GET /backend-api/me` 返回 401 或 200。健康不换，不做热备刷新，也不因旧节点恢复切回。探针不验证账号、额度、模型或长连接。
2. **先排除本机故障。** 主力首次失败立即重试，同时对百度和腾讯两个独立站点并行发匿名 HTTPS HEAD，直连、不跟随跳转，任一有效 HTTP 响应即算有网。主力重试成功就保留。确认非日本不等重试，立即阻断；连续失败也先阻断并关闭该组旧流。
3. **本机网络检查未通过。** `scutil --nwi` 明确无网，或主力失败且两站均不通时，保持 `REJECT`，记录 `local_offline`，暂停换线。网络变化或约 5 秒后复查；恢复后先隔离复检原主力，不能靠历史结果放行。两站都不通不等于已查明本机故障原因。
4. **确认需要换线。** 主力故障且本机有网时，其余已批准线路（通常 6 条）同时用 `node_probe.py` 启动短命隔离 mihomo 进行双项验证。首条合格者复查白名单和订阅归属后接管，不等慢线路，不偏好某个订阅。仅主线程能切生产组；切后生产复核失败先重新阻断，再考虑其他结果。无合格线路保持 `REJECT`，约 120 秒后重试。

## 安装与验收

前置：macOS、Clash Verge（mihomo、Unix 控制套接字、本机混合端口 7897）、Python 3、PyYAML、lsof。SwiftBar 仅用于菜单栏。脚本入口为 `ai-egress-guard.sh`，核心为 `ai-egress-guard.py`。

1. 先备份本机配置与运行副本。确认没有不能中断的任务；分流热加载、切组可能中断在途连接。只在获得授权后操作。
2. 在本机准备 `~/.dsh/state/ai-egress-jp.json`，内容为 **完整节点名 → mihomo provider 名** 的 JSON 对象，例如 `{"🇯🇵 示例日本线路 01":"AI-SUB-A","🇯🇵 示例日本线路 02":"AI-SUB-B"}`。最多七条，名称须含 🇯🇵 和 `日本` 或 `Japan`，订阅名须以 `AI-SUB-` 开头。可用 `python3 jp_group.py ~/.dsh/state/ai-egress-jp.json` 在本机生成下一步的组定义（输出留在本机）。实际名称必须与运行中的订阅完全一致、无歧义。限制文件访问权限，不提交私有映射、订阅地址、连接配置或控制器密钥。
3. 在 Verge 持久增强层配置 `OPENAI-JP`，类型为 `select`，`proxies` 显式列出 `REJECT`，通过 `use` 引用批准的 provider，`filter` 用转义后的完整节点名做首尾锚定的精确匹配。不要放入宽泛关键词、其他组或 `DIRECT`。将上面四条 `DOMAIN-SUFFIX` 规则放在通用规则前，其他目的地沿用原分流。新增或更名线路必须显式审核并同步映射和过滤规则。
4. 先校验生成的 mihomo 配置，再热加载并核对实际组成员、来源和规则顺序。确认守护能通过本机 Unix 套接字访问控制器；`CLASH_API_SECRET` 需与控制器一致，使用本机安全配置，交互 shell 的环境变量不会自动传入 launchd。
5. 在本仓库运行 `./install.sh` 部署守护、隔离探测模块、流量工具及 SwiftBar 面板，安装前加锁并在 `~/.dsh/state/ai-egress-backup-*` 备份旧运行文件，退役原热备服务和缓存。忙时待本轮检查结束再试。核对运行状态（第二项应不存在）：

   ```bash
   launchctl print "gui/$(id -u)/com.b612.ai-egress-guard"
   launchctl print "gui/$(id -u)/com.b612.ai-egress-scout"
   bash ~/.dsh/bin/ai-egress-guard.sh --check-only
   ```

   确认守护持续运行，日志有 `listener_connected`（`warning` 和 `network`），状态时间自动更新，主力与实时组一致。`--check-only` 不改 Clash，但会写状态；锁忙可跳过，不以退出码代替验收。用 `python3 -B -m unittest discover` 离线验证阻断、竞速和回滚，不在生产环境注入故障。

## 状态与日志

| 路径 | 内容 |
|---|---|
| `~/.dsh/state/ai-egress.json` | 当前状态：`status` / `node` / `checked_at` / `success_at` |
| `~/Library/Logs/ai-egress-guard.log` | 监听状态、主力检测、联网结果和候选阶段、耗时；不记录原始告警 |
| `~/Library/Logs/ai-egress-guard.launchd.log` | 常驻守护的标准输出和错误 |

## 探测流量统计

部署后可运行 `~/.dsh/bin/ai-egress-traffic-report.py` 查看当天统计。账本保存在本机 `~/.dsh/state/ai-egress-traffic-live.jsonl`，只从启用计量后开始记录，不记录节点、IP、账号或密钥。隔离内核的代理逻辑字节、守护请求的 HTTP 正文字节分别统计，不能直接相加当作机场账单。两类字节均不包括完整的外层隧道和链路开销，异常退出或记账失败可能产生缺口。

## License

MIT

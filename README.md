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

## 主力、热备与冷备

目标为两个订阅的七条已批准线路，不按名字包含“日本”自动扩容。

| 角色 | 常态数量 | 行为 |
|---|---:|---|
| 主力 | 1 | 经生产代理匿名检查出口地区和端点响应。健康就不换，不因原节点恢复主动切回。 |
| 热备 | 2 | 尽量每个订阅各一个；一家不可用时允许另一家补足。约每 15 分钟刷新，缓存有效期 30 分钟。 |
| 冷备 | 4 | 平时不普查；缺少热备或故障恢复时按需验证。 |

地区依据 `https://chatgpt.com/cdn-cgi/trace` 的 `loc=JP`；可达性依据匿名 `GET /backend-api/me` 返回 401 或 200。地区未知、非日本、端点不通均不能作为合格候选。延迟、一次匿名 401 或 200 都不能证明账号、模型、额度或长连接正常。

恢复时并行隔离验证最多两条热备。两条均就绪时优先跨订阅；同订阅先返回时最多额外等 250 毫秒争取跨订阅结果。生产切换和复核始终串行，复核失败先阻断，再使用本轮另一条的验证结果。热备耗尽后按需串行验证冷备。切换前用 `node_probe.py` 启动短命的隔离 mihomo，通过指定订阅和节点重新核验，不拿缓存直接放行，也不把生产组轮流切到候选上试错。无合格线路时不恢复未验证的原节点，不走 `DIRECT` 或通用代理组。正常状态下不做全订阅地区普查、不维护探索预算。

## 本机断网与恢复

`scutil --nwi` 明确无网络或 IPv4、IPv6 均不可达时，完整巡检保持 `REJECT`，记录 `local_offline` 并清除节点重试冷却，暂停生产探测和候选扫描；热备也暂停。菜单仅在实时组为 `REJECT` 时显示“本机断网，已阻断”。`--check-only` 不切组、不等待。系统状态未知时沿用正常探测，不把有路由等同于互联网可用。

仅 launchd 使用 `monitor`：离线时释放锁，等待 macOS 网络变化通知，每 30 秒兜底复查。网络恢复即重新验证候选，绝不直接放行；有网络但无合格节点时仍按 120 秒冷却重试。

## 安装与验收

前置：macOS、Clash Verge（mihomo、Unix 控制套接字、本机混合端口 7897）、Python 3、PyYAML、lsof。SwiftBar 仅用于菜单栏。脚本入口为 `ai-egress-guard.sh`，核心为 `ai-egress-guard.py`。

1. 先备份本机配置与运行副本。确认没有不能中断的任务；分流热加载、切组可能中断在途连接。只在获得授权后操作。
2. 在本机准备 `~/.dsh/state/ai-egress-jp.json`，内容为 **完整节点名 → mihomo provider 名** 的 JSON 对象，例如 `{"🇯🇵 示例日本线路 01":"AI-SUB-A","🇯🇵 示例日本线路 02":"AI-SUB-B"}`。最多七条，名称须含 🇯🇵 和 `日本` 或 `Japan`，订阅名须以 `AI-SUB-` 开头。可用 `python3 jp_group.py ~/.dsh/state/ai-egress-jp.json` 在本机生成下一步的组定义（输出留在本机）。实际名称必须与运行中的订阅完全一致、无歧义。限制文件访问权限，不提交私有映射、订阅地址、连接配置或控制器密钥。
3. 在 Verge 持久增强层配置 `OPENAI-JP`，类型为 `select`，`proxies` 显式列出 `REJECT`，通过 `use` 引用批准的 provider，`filter` 用转义后的完整节点名做首尾锚定的精确匹配。不要放入宽泛关键词、其他组或 `DIRECT`。将上面四条 `DOMAIN-SUFFIX` 规则放在通用规则前，其他目的地沿用原分流。新增或更名线路必须显式审核并同步映射和过滤规则。
4. 先校验生成的 mihomo 配置，再热加载并核对实际组成员、来源和规则顺序。确认守护能通过本机 Unix 套接字访问控制器；`CLASH_API_SECRET` 需与控制器一致，使用本机安全配置，交互 shell 的环境变量不会自动传入 launchd。
5. 在本仓库运行 `./install.sh` 部署守护、隔离探测模块、流量工具及 SwiftBar 面板，重新加载两个 LaunchAgent。核对运行状态：

   ```bash
   launchctl print "gui/$(id -u)/com.b612.ai-egress-guard"
   launchctl print "gui/$(id -u)/com.b612.ai-egress-scout"
   bash ~/.dsh/bin/ai-egress-guard.sh --check-only
   ```

   `guard` 负责生产巡检和故障恢复；`scout` 负责热备维护，唤醒不等于每次重测。检查新一轮状态时间、主力、热备及实际组选择，不以退出码代替验收。阻断、跨订阅切换等场景优先用离线测试，不在生产环境擅自注入故障。

## 状态与日志

| 路径 | 内容 |
|---|---|
| `~/.dsh/state/ai-egress.json` | 当前状态：`status` / `node` / `checked_at` / `success_at` |
| `~/.dsh/state/ai-egress-standbys.json` | 热备缓存，不是白名单 |
| `~/Library/Logs/ai-egress-guard.log` | 巡检和故障恢复事件 |
| `~/Library/Logs/ai-egress-{guard,scout}.launchd.log` | 两个 LaunchAgent 的输出 |

## 探测流量统计

部署后可运行 `~/.dsh/bin/ai-egress-traffic-report.py` 查看当天统计。账本保存在本机 `~/.dsh/state/ai-egress-traffic-live.jsonl`，只从启用计量后开始记录，不记录节点、IP、账号或密钥。隔离内核的代理逻辑字节、守护请求的 HTTP 正文字节分别统计，不能直接相加当作机场账单。两类字节均不包括完整的外层隧道和链路开销，异常退出或记账失败可能产生缺口。

## License

MIT

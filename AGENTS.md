# ai-egress-guard — 给 AI Agent 的操作契约

用于排查 ChatGPT / Codex 出口异常。核心为 `ai-egress-guard.py`，稳定入口为 `ai-egress-guard.sh`。优先使用已有状态和探针，不自行发明带凭据的探测逻辑。

## 0. 保护原则

仅守护经过 Clash 分流到 `OPENAI-JP` 的请求。组内只有 `REJECT` 和通过 `use` 引用、按完整名称精确过滤的已批准日本节点。候选必须与本机白名单中的 provider 匹配。健康主力不换；故障优先跨订阅，切前隔离验证；无合格线路选择 `REJECT`，继续尝试恢复，不能回退原节点碰运气。

生产巡检使用匿名地区和端点探针；热备维护不切生产组。地区依据 `chatgpt.com/cdn-cgi/trace` 返回的 `loc=JP`，端点依据 `chatgpt.com/backend-api/me` 匿名 HTTP 401/200。**通过只说明采样时的地区和端点可达性**，不代表账号、模型、长流一定可用，也不能保证上游出口之后不变。

## 1. 先确认前提

优先读 `~/.dsh/state/ai-egress.json`，核对 `checked_at` 和 `success_at`，不要用文件 mtime 判断新鲜度。需要核实路由时只读检查：

- Clash Verge / mihomo 已运行，控制接口 Unix 套接字可达，混合代理为 `http://127.0.0.1:7897`。控制器密钥通过 `CLASH_API_SECRET` 提供，不回显、不提交。
- 使用规则模式，`chatgpt.com`、`openai.com`、`oaistatic.com`、`oaiusercontent.com` 四条域名后缀规则优先命中 `OPENAI-JP`，其他服务保持原路由。
- `~/.dsh/state/ai-egress-jp.json` 是必需的本机 JSON 对象，格式为 `{"完整节点名":"provider 名"}`。检查节点与订阅归属、组成员和 `REJECT`；禁止把私有映射、订阅链接或连接配置贴进对话或提交仓库。

前提不满足先报告，别继续切组。没有 Clash 或应用绕过代理时，本工具不能提供整机保护。

## 2. 入口

```sh
# 不切组的巡检；会更新本地状态，之后核对状态文件
bash ~/.dsh/bin/ai-egress-guard.sh --check-only

# 完整守护可能切组或阻断；只有用户明确要求恢复且已告知影响时才用
bash ~/.dsh/bin/ai-egress-guard.sh
```

`com.b612.ai-egress-guard` 负责生产巡检和恢复，`com.b612.ai-egress-scout` 负责热备。通常无须手动启动；不能只看退出码。部署和验收见 `README.md`，修改源码后须部署并检查两个 LaunchAgent 和新一轮状态。

## 3. 读状态，别靠日志猜

- `healthy`：报告当前节点和检查时间。若用户仍遇到断流、超时或 403，区分长连接、服务端、账号和额度问题，不因短探针正常就断言网络正常。
- `probe_failed`：巡检未通过，不能只凭此判断是地区、服务端还是网络故障。
- `scanning`：正在恢复，不重复启动。没有合格候选时核对组的实际选择是否为 `REJECT`，不要仅凭错误状态宣称已阻断。
- `control_error`：核对套接字、控制器认证、组和本地映射。控制接口失败时不能确认切换或阻断生效。
- `selection_changed`、旧版 `restore_failed`、中断或未知异常：停止自动操作，报告原始状态及已核实的事实，不反复重跑。

`~/.dsh/state/ai-egress-standbys.json` 是热备缓存，不是授权依据。常态 1 主力、2 热备、4 冷备；热备尽量每家一个，一家不可用时可由另一家补足。约每 900 秒刷新，缓存有效 1800 秒；冷备按需验证，不做全池普查。无论缓存多新，切换前仍须验证。事件日志 `~/Library/Logs/ai-egress-guard.log` 只用于必要的脱敏排查。

## 4. 硬约束

1. **只读优先**。询问“哪个节点能用”不等于授权切换。切组、热加载或故障注入可能中断在途请求，先告知并确认用户意图；优先离线模拟。
2. **常规排障不改用户配置**。守护只通过 Clash 的 `/proxies/OPENAI-JP` PUT 选组内目标，不写 `config.yaml`、不重启 Clash、不动 TUN 或系统防火墙。
3. **不并发跑**。尊重脚本的 fcntl 锁，不绕过；不要抢回外部变更的选择。
4. **不扩大授权**。节点名、订阅归属对不上时只报告，不猜、不自动放行新增节点；禁止用 `DIRECT`、其他地区或通用组兜底。
5. **不读取账号凭据**。不以真实账号请求做网络健康检查，不把敏感配置写入测试、日志或版本库。

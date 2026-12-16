#!/bin/bash
# SwiftBar 本机面板。按住 ⌥ 打开可见 SwiftBar 管理项。
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>true</swiftbar.hideSwiftBar>
# <swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>

# ---------- 合盖工作 ----------
AWAKE="$HOME/.local/bin/awake"
DAEMON="$HOME/.local/bin/dsh-awake-daemon"
KD_MARK="$HOME/.local/state/dsh-keepawake.off"
LID_MARK="$HOME/.local/state/lid-dim.off"

SLEEP_DISABLED=$(/usr/bin/pmset -g | awk '/SleepDisabled/{print $2}')
BATT_OUT=$(/usr/bin/pmset -g batt)
PCT=$(printf '%s\n' "$BATT_OUT" | sed -n '2p' | grep -o '[0-9][0-9]*%')
case "$BATT_OUT" in
  *"'AC Power'"*) SRC="外接电源" ;;
  *) SRC="电池供电" ;;
esac
STATUS=$("$DAEMON" --status 2>/dev/null)
LID=$(printf '%s\n' "$STATUS" | awk -F= '/^lid=/{print $2}')

KD_ON=false
if [ -f "$KD_MARK" ]; then KD="已暂停"
elif [ "$SLEEP_DISABLED" = "1" ]; then KD="已开启"; KD_ON=true
else KD="已关闭"
fi

LID_ON=true
[ -f "$LID_MARK" ] && LID_ON=false
if [ -z "$LID" ]; then LID_TXT="守护未运行"
elif [ "$LID_ON" = false ]; then LID_TXT="已暂停"
elif [ "$LID" = "closed" ]; then LID_TXT="已熄屏"
else LID_TXT="已开启"
fi

# ---------- GPT 出口：只读控制器与状态，不从日志推断健康度 ----------
SOCK=$(ls /var/folders/*/*/T/verge-mihomo.sock 2>/dev/null | head -1)
CH="Authorization: Bearer ${CLASH_API_SECRET:-set-your-secret}"
GROUP_JSON=""
if [ -n "$SOCK" ]; then
  GROUP_JSON=$(curl -q -fs --connect-timeout 1 -m 1 --noproxy '*' --unix-socket "$SOCK" \
    -H "$CH" "http://localhost/proxies/OPENAI-JP")
fi

# 用完整原名匹配探测记录；仅展示时去掉供应商和版本。fd 3 传入本地组信息。
RECORD=$(python3 - "$HOME/.dsh/state" 3<<<"$GROUP_JSON" <<'PY'
import json, re, sys, time, unicodedata
from pathlib import Path


def load(source):
    try:
        with open(source, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def node_labels(node):
    # 不允许节点名产生新的菜单行、SwiftBar 参数或转义序列。
    full = ' '.join(node.split()).translate(str.maketrans('|"\\', '｜”＼'))
    full = ''.join(c for c in full if not unicodedata.category(c).startswith('C')) or '—'
    short = re.sub(r'^\[[^]]+\]\s*|｜v\d+$', '', full).strip() or full
    # 限制中日韩文字、旗帜和拉丁字符的总宽度，优先保留末尾编号。
    width = lambda c: 2 if unicodedata.east_asian_width(c) in 'FW' else 1
    if sum(map(width, short)) > 14:
        suffix = re.search(r'\d{1,3}$', short)
        end = '…' + (suffix[0] if suffix else '')
        budget = 14 - len(end)
        for i, c in enumerate(short):
            budget -= width(c)
            if budget < 0:
                short = short[:i].rstrip() + end
                break
    return short, full


def standby_count(cache, group, allowed, now):
    # 仅统计有效热备。每 15 分钟刷新，缓存有效期 30 分钟。
    rows = cache.get('candidates')
    members = group.get('all')
    if not allowed or cache.get('version') != 4 or not isinstance(rows, list) or not isinstance(members, list):
        return '—'
    nodes = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name, at = row.get('node'), row.get('success_at')
        if (isinstance(name, str) and name in allowed and name in members
                and name not in ('', 'REJECT', group.get('now'))
                and type(at) in (int, float) and 0 <= now - at < 1800):
            nodes.add(name)
    return f'{len(nodes)} 个'


root = Path(sys.argv[1])
group = load(3)
cur = group.get('now')
d = load(root / 'ai-egress.json')
now = time.time()
checked, success = d.get('checked_at'), d.get('success_at')
kind, age = 'stale', '—'
if not isinstance(cur, str) or not cur.strip():
    kind, cur = 'offline', ''
elif (d.get('version') == 4 and isinstance(d.get('node'), str)
      and type(checked) in (int, float) and checked > 0 and 0 <= now - checked <= 180
      and type(success) in (int, float) and 0 <= success <= now and isinstance(d.get('status'), str)):
    kind = d['status'] if re.fullmatch('[a-z_]+', d['status']) else 'unknown'
    if d['node'] == cur:
        age = f'{int(now - checked)} 秒前'
    elif kind not in ('scanning', 'control_error'):
        kind = 'changed'
# 以控制器实时的阻断状态为准，即使守护心跳过期也不显示为健康。
allowed = load(root / 'ai-egress-jp.json')
if cur == 'REJECT':
    kind = 'offline_blocked' if kind == 'local_offline' else 'blocked'
elif kind == 'blocked':
    kind = 'changed'
elif kind == 'healthy' and cur not in allowed:
    kind = 'unapproved'
count = standby_count(load(root / 'ai-egress-standbys.json'), group, allowed, now) if cur else '—'
print(kind, age, count, *node_labels(cur), sep='\t')
PY
)
IFS=$'\t' read -r KIND AGE COUNT NODE FULL_NODE <<<"$RECORD"

TITLE="🟡"
case "$KIND" in
  healthy)
    G_STATE="正常"; TITLE="🟢"
    [ "$LID_ON" = false ] && TITLE="🌗"
    [ -f "$KD_MARK" ] && TITLE="💤"
    [ "$LID_ON" = true ] && [ "$LID" = closed ] && TITLE="⚫" ;;
  offline) G_STATE="Clash 未连接"; TITLE="⚪️" ;;
  control_error) G_STATE="控制接口异常"; TITLE="⚪️" ;;
  unapproved) G_STATE="未获准出口"; TITLE="🔴" ;;
  local_offline) G_STATE="本机断网" ;;
  offline_blocked) G_STATE="本机断网，已阻断"; TITLE="🔴" ;;
  blocked) G_STATE="已阻断"; TITLE="🔴" ;;
  scanning) G_STATE="复查中" ;;
  selection_changed|changed) G_STATE="已换节点" ;;
  probe_failed) G_STATE="探测未通过" ;;
  interrupted) G_STATE="探测中断" ;;
  *) G_STATE="等待探测" ;;
esac

# SwiftBar 2.1 的原生制表位对齐两列。点击状态仅刷新面板，不切换任何开关。
row() { printf '%s\t%s | refresh=true %s\n' "$1" "$2" "$3"; }
status_row() {
  local color
  case "$2" in
    已开启|正常) color='#248A3D,#30D158' ;;
    已阻断|未获准出口) color='#D70015,#FF453A' ;;
    已暂停|已关闭|已熄屏|Clash*|控制接口异常) color='#8E8E93' ;;
    *) color='#C77600,#FFB340' ;;
  esac
  row "$1" ":circle.fill:  $2" "sfsize=8 sfcolor=$color $3"
}

echo "$TITLE"
echo "---"
echo "合盖工作 | size=11"
status_row "合盖不睡" "$KD"
status_row "合盖熄屏" "$LID_TXT"
row "$SRC" "${PCT:-—}"
echo "---"
echo "GPT 出口 | size=11"
row "当前节点" "${NODE:-—}" "symbolize=false emojize=false tooltip=\"$FULL_NODE\""
status_row "出口探测" "$G_STATE" 'tooltip="检查日本出口与 OpenAI 可达性，不验证模型生成"'
row "备用节点" "${COUNT:-—}" 'tooltip="热备每 15 分钟复查，30 分钟过期；切换前再次验证"'
row "上次探测" "${AGE:-—}"
echo "---"
echo ":waveform.path.ecg:  立即探测 | bash=$HOME/.dsh/bin/ai-egress-guard.sh terminal=false refresh=true tooltip=\"运行一轮守护，故障时可能切换出口\""
echo ":doc.text:  查看日志"
echo "--合盖工作 | bash=/usr/bin/tail param1=-20 param2=$HOME/Library/Logs/dsh-keepawake.log terminal=true"
echo "--合盖熄屏 | bash=/usr/bin/tail param1=-20 param2=$HOME/Library/Logs/dsh-awake.log terminal=true"
echo "--GPT 出口 | bash=/usr/bin/tail param1=-30 param2=$HOME/Library/Logs/ai-egress-guard.log terminal=true"
echo ":gearshape:  更多设置"
echo "--合盖不睡 | checked=$KD_ON bash=$AWAKE param1=toggle terminal=false refresh=true"
echo "--合盖熄屏 | checked=$LID_ON bash=$AWAKE param1=lid param2=toggle terminal=false refresh=true"
echo "-----"
echo "--刷新面板 | refresh=true"

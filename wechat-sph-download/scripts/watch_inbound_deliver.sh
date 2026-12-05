#!/bin/bash
# watch_inbound_deliver.sh — 监听新入站消息，一旦用户再发消息就立刻投递视频。
#
# 背景（2026-12-02 确诊，2026-12-05 复核）：微信只允许在**入站消息后的短时间内**
# 回复出站消息，窗口外一律 ret=-2 prepare failed。
# 2026-12-05 09:22 受控 A/B 实测：窗口关闭时，**预热与否都同样 ret=-2**
# （有预热 ret=0/msgs=0/bufLen=0，无预热同样失败）→ 决定因素是入站窗口，不是预热。
# 所以「等用户再发一条」是唯一可靠的触发点，watcher 就是干这个的。
#
# 铁律（2026-12-05 用户要求）：**投递原文件，不压缩、不切片**。
# 投递交给 scripts/deliver_sph.sh（它自己按体积选「微信附件」或「原文件链接」）。
#
# 待投队列：cache/queue.txt，每行 `文件路径|说明`（`#` 开头为注释）。
#   ⚠️ 没有 queue.txt 就**什么都不做** —— 不会自动挑「最新下载的视频」，
#      否则任何一条无关入站都会把用户没要的视频发出去（2026-12-05 修）。
#
# 账号：动态选**刚刚收到入站的那个账号**（context-tokens.json mtime 最新），
#   并把 WX_ACCOUNT 传给投递脚本 —— 用错账号会拿到过期的 context token。
#   （旧版硬编码 41d05ab0a776，而当前活跃账号是 f5c10a5aeee6 → watcher 根本不会触发。）
#
# 判据：context-tokens.json 的 mtime 在每次入站时更新（插件 setContextToken → persistContextTokens）。
set -uo pipefail

SKILL=/root/.openclaw/workspace/skills/wechat-sph-download
LOG="$SKILL/logs/watch_deliver.log"
ACCOUNTS_DIR=/root/.openclaw/openclaw-weixin/accounts
NODE=/root/.nvm/versions/node/v26.12.1/bin/node
STAMP="$SKILL/logs/ct_stamp"
QUEUE_FILE="$SKILL/cache/queue.txt"
LOCK="$SKILL/logs/.deliver.lock"
POLL_SEC="${SPH_POLL_SEC:-5}"

# 独立进程不做 getUpdates 预热：实测无收益，且传空 get_updates_buf 有重置
# Gateway 同步游标的风险（2026-12-02 实测记录，见 references/投递历史缺陷.md）。
# 投递脚本现在**默认就不预热**，这个导出只是兼容旧版本、防止将来有人改回默认预热。
export WX_SKIP_WARMUP=1

# 找出 mtime 最新的 context-tokens.json，输出 "<epoch> <accountId>"
newest_ctx() {
  local best=0 best_file=""
  for f in "$ACCOUNTS_DIR"/*.context-tokens.json; do
    [ -f "$f" ] || continue
    local m; m=$(stat -c %Y "$f" 2>/dev/null || echo 0)
    if [ "$m" -gt "$best" ]; then best=$m; best_file=$f; fi
  done
  [ -n "$best_file" ] || return 1
  # 文件名形如 <accountId>.context-tokens.json
  local id; id=$(basename "$best_file" .context-tokens.json)
  echo "$best $id"
}

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

log "watcher 启动（每 ${POLL_SEC}s 检查入站；队列文件 $QUEUE_FILE）"

while true; do
  sleep "$POLL_SEC"

  cur_info="$(newest_ctx)" || continue
  cur=${cur_info%% *}
  cur_account=${cur_info##* }
  old=$(cat "$STAMP" 2>/dev/null || echo 0)
  # 首次运行只记录基线
  if [ "$old" = "0" ]; then echo "$cur" > "$STAMP"; continue; fi
  [ "$cur" -gt "$old" ] || continue
  echo "$cur" > "$STAMP"
  log "检测到新入站（账号 $cur_account），立即投递"

  # 队列必须显式存在
  if [ ! -f "$QUEUE_FILE" ]; then
    log "  无队列文件 $QUEUE_FILE → 不投递（不自动挑最新下载的视频）"
    continue
  fi

  # 一个窗口只发一个视频：微信每窗口只有约 3-4 次出站额度，
  # 连发多个会把额度耗光 → 后续全部 prepare failed。
  # flock 防并发：agent / 另一个 watcher 同时投递会重复发送并抢额度。
  exec 9>"$LOCK" || { log "  无法打开锁文件 $LOCK"; continue; }
  if ! flock -n 9; then
    log "  另一个投递正在进行，跳过本窗口"
    continue
  fi

  delivered=0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    SRC="${line%%|*}"
    CAPTION="${line#*|}"
    [ "$CAPTION" = "$line" ] && CAPTION=""     # 没有 | 分隔符
    [ -f "$SRC" ] || { log "  跳过（文件缺失）: $SRC"; continue; }
    if [ -f "$SKILL/logs/delivered.list" ] && grep -Fxq "$SRC" "$SKILL/logs/delivered.list"; then
      log "  跳过（已投递）: $(basename "$SRC")"
      continue
    fi
    log "  投递: $(basename "$SRC") ($(stat -c%s "$SRC") 字节，原文件不压缩)"
    ( cd "$SKILL" && WX_ACCOUNT="$cur_account" bash scripts/deliver_sph.sh \
        --channel openclaw-weixin --file "$SRC" --caption "${CAPTION:-视频}" ) >> "$LOG" 2>&1
    rc=$?
    log "  → rc=$rc"
    if [ "$rc" -eq 0 ]; then
      echo "$SRC" >> "$SKILL/logs/delivered.list"
      log "  ✓ 已送达，本窗口不再发下一个"
    else
      log "  ✗ 失败，保留队列下个窗口重试"
    fi
    delivered=1
    break   # ← 关键：一个窗口只发一个
  done < "$QUEUE_FILE"

  [ "$delivered" -eq 0 ] && log "  队列里没有待投递的文件"
  flock -u 9 2>/dev/null || true
  exec 9>&- 2>/dev/null || true
done

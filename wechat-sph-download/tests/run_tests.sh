#!/usr/bin/env bash
# tests/run_tests.sh — 视频号下载技能的最小回归测试。
#
# 全部**离线**运行：不联网、不发消息、不上传。真实投递/上传的验证走
# SPH_TEST_ONLINE=1 的可选套件（默认跳过）。
#
# 用法：
#   bash tests/run_tests.sh                 # 只跑离线套件
#   SPH_TEST_ONLINE=1 bash tests/run_tests.sh   # 额外跑联网套件（会下载 + 上传，不发送消息）
#
# 退出码：0 全部通过 / 1 有失败
set -uo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPTS="$SKILL_DIR/scripts"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

PASS=0
FAIL=0
FAILED_NAMES=()

ok()   { PASS=$((PASS+1)); printf '  \033[32m✓\033[0m %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); FAILED_NAMES+=("$1"); printf '  \033[31m✗\033[0m %s\n' "$1"; [ $# -gt 1 ] && printf '      %s\n' "$2"; }
check(){ # check <name> <condition-cmd...>
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi
}
section(){ printf '\n\033[1m%s\033[0m\n' "$1"; }

# 断言：命令输出必须是合法 JSON，且包含期望字段
json_field() { # json_field <name> <json> <jq-ish python expr>
  local name="$1" json="$2" expr="$3"
  if printf '%s' "$json" | python3 -c "
import sys, json
d = json.load(sys.stdin)
sys.exit(0 if ($expr) else 1)
" 2>/dev/null; then ok "$name"; else bad "$name" "输出: $(printf '%s' "$json" | head -c 200)"; fi
}

# ── 准备测试素材 ────────────────────────────────────────────────────────
SMALL="$TMP/small.mp4"; BIG="$TMP/big.mp4"; MID="$TMP/mid.mp4"; HUGE="$TMP/huge.mp4"
head -c 1000000 /dev/urandom > "$SMALL"     # 1MB
head -c 7000000 /dev/urandom > "$BIG"       # 7MB
truncate -s 34000000 "$MID"                 # 34MB（≤50MB，应走微信附件）
truncate -s 52428801 "$HUGE"                # 50MB+1（>50MB，应走 gofile 链接）
WEIRD="$TMP/weird \"quote\" \\back.mp4"     # 含引号/反斜杠，测 JSON 转义
head -c 1000 /dev/urandom > "$WEIRD"

# ══════════════════════════════════════════════════════════════════════
section "1. 语法自检"
# ══════════════════════════════════════════════════════════════════════
for f in "$SCRIPTS"/*.sh "$SKILL_DIR"/tests/*.sh; do
  [ -f "$f" ] || continue
  if bash -n "$f" 2>/dev/null; then ok "bash -n $(basename "$f")"; else bad "bash -n $(basename "$f")"; fi
done
for f in "$SCRIPTS"/*.mjs; do
  [ -f "$f" ] || continue
  if node --check "$f" 2>/dev/null; then ok "node --check $(basename "$f")"; else bad "node --check $(basename "$f")"; fi
done

# ══════════════════════════════════════════════════════════════════════
section "2. 铁律：默认路径不许压缩 / 不许切片"
# ══════════════════════════════════════════════════════════════════════
# 投递链路上的脚本里不允许出现 ffmpeg / libx264 / 分片。
# 注意先剥掉注释行 —— 否则「本脚本里没有任何 ffmpeg 调用」这种注释会被误判。
no_compress() { # no_compress <file>
  local f="$1"
  local stripped
  case "$f" in
    *.mjs) stripped=$(grep -vE '^[[:space:]]*(//|\*|/\*)' "$f") ;;
    *)     stripped=$(grep -vE '^[[:space:]]*#' "$f") ;;
  esac
  if printf '%s' "$stripped" | grep -qE 'ffmpeg|libx264|segment_time|-b:v'; then
    return 1
  fi
  return 0
}
for f in deliver_sph.sh clawbot_upload.mjs wx_deliver_mp4_raw.mjs wx_send_link.mjs public_mirror.sh; do
  if no_compress "$SCRIPTS/$f"; then ok "$f 不含压缩/切片调用（剥注释后）"; else bad "$f 不含压缩/切片调用（剥注释后）"; fi
done

# ══════════════════════════════════════════════════════════════════════
section "3. deliver_sph.sh 路由分档（--dry-run，不联网不发送）"
# ══════════════════════════════════════════════════════════════════════
dr() { bash "$SCRIPTS/deliver_sph.sh" --dry-run "$@" 2>/dev/null; }

json_field "1MB → weixin-file, 6 轮, 120s" \
  "$(dr --channel openclaw-weixin --file "$SMALL")" \
  "d['mode']=='weixin-file' and d['attempts']==6 and d['timeoutMs']==120000"

json_field "默认兜底 = gofile 公开镜像" \
  "$(dr --channel openclaw-weixin --file "$SMALL")" \
  "d['fallback']=='public-mirror'"

json_field "--private 兜底 = LightClaw 私有链接" \
  "$(dr --private --channel openclaw-weixin --file "$SMALL")" \
  "d['fallback']=='lightclaw-private'"

json_field "7MB → weixin-file, 2 轮, 90s（分档预算不被默认值覆盖）" \
  "$(dr --channel openclaw-weixin --file "$BIG")" \
  "d['mode']=='weixin-file' and d['attempts']==2 and d['timeoutMs']==90000"

json_field "34MB → weixin-file（≤50MB 一律走微信附件）" \
  "$(dr --channel openclaw-weixin --file "$MID")" \
  "d['mode']=='weixin-file' and d['attempts']==2"

json_field "34MB 超时按体积放大（≥110s，不被自己的超时掐断）" \
  "$(dr --channel openclaw-weixin --file "$MID")" \
  "d['timeoutMs']>=110000"

json_field "50MB+1 → cloud-link（>50MB 改用 gofile 链接）" \
  "$(dr --channel openclaw-weixin --file "$HUGE")" \
  "d['mode']=='cloud-link' and d['attempts']==0 and d['fallback']=='public-mirror'"

EXACT50="$TMP/exact50.mp4"; truncate -s 52428800 "$EXACT50"   # 50MB 整
json_field "50MB 整仍走微信附件（分界含等号）" \
  "$(dr --channel openclaw-weixin --file "$EXACT50")" \
  "d['mode']=='weixin-file' and d['timeoutMs']>=170000"

json_field "显式 ATTEMPTS=4 覆盖分档" \
  "$(ATTEMPTS=4 dr --channel openclaw-weixin --file "$BIG")" \
  "d['attempts']==4"

json_field "SPH_WEIXIN_FILE_MAX=8MB 时 7MB 归入小文件档" \
  "$(SPH_WEIXIN_FILE_MAX=8388608 dr --channel openclaw-weixin --file "$BIG")" \
  "d['attempts']==6"

# ══════════════════════════════════════════════════════════════════════
section "4. 输入校验与错误信息"
# ══════════════════════════════════════════════════════════════════════
json_field "--compress 被明确拒绝（不静默降画质）" \
  "$(bash "$SCRIPTS/deliver_sph.sh" --compress --dry-run --file "$SMALL" 2>/dev/null)" \
  "d['ok'] is False and '压缩已禁用' in d['error']"

json_field "非法通道被拒" \
  "$(dr --channel telegram --file "$SMALL")" \
  "d['ok'] is False and '不支持的通道' in d['error']"

json_field "lightclawbot 缺 --target 被拒" \
  "$(dr --channel lightclawbot --file "$SMALL")" \
  "d['ok'] is False and 'target' in d['error']"

json_field "文件不存在被拒" \
  "$(dr --channel openclaw-weixin --file "$TMP/nope.mp4")" \
  "d['ok'] is False and '不存在' in d['error']"

# 路径含引号/反斜杠时输出仍是合法 JSON（历史上 printf 拼 JSON 会炸）
json_field "含引号/反斜杠的路径仍输出合法 JSON" \
  "$(dr --channel openclaw-weixin --file "$WEIRD")" \
  "d['ok'] is True and d['bytes']==1000"

# ══════════════════════════════════════════════════════════════════════
section "5. 送达校验与预热开关（静态断言）"
# ══════════════════════════════════════════════════════════════════════
check "wx_deliver_mp4_raw.mjs 抓取 sendmessage 响应体" \
  grep -q 'u.includes("sendmessage")' "$SCRIPTS/wx_deliver_mp4_raw.mjs"
check "wx_deliver_mp4_raw.mjs 校验服务端 message_id" \
  grep -q 'parsed.message_id' "$SCRIPTS/wx_deliver_mp4_raw.mjs"
check "wx_deliver_mp4_raw.mjs 无法确认时不自动重试" \
  grep -q 'needUserDecision: true' "$SCRIPTS/wx_deliver_mp4_raw.mjs"
check "wx_deliver_mp4_raw.mjs 不再复制整份文件" \
  bash -c "! grep -q copyFileSync '$SCRIPTS/wx_deliver_mp4_raw.mjs'"
check "wx_deliver_mp4_raw.mjs 默认不预热（WX_WARMUP 显式开启）" \
  grep -q 'DO_WARMUP = process.env.WX_WARMUP' "$SCRIPTS/wx_deliver_mp4_raw.mjs"
check "wx_send_link.mjs 校验 message_id" \
  grep -q 'resp.message_id' "$SCRIPTS/wx_send_link.mjs"
check "wx_send_link.mjs 也默认不预热（WX_WARMUP 显式开启）" \
  grep -q 'DO_WARMUP = process.env.WX_WARMUP' "$SCRIPTS/wx_send_link.mjs"
check "watcher 不再硬编码账号" \
  bash -c "! grep -qE '^CT=.*accounts/' '$SCRIPTS/watch_inbound_deliver.sh'"
check "watcher 动态选账号（newest_ctx）" \
  grep -q 'newest_ctx' "$SCRIPTS/watch_inbound_deliver.sh"
check "watcher 只投递显式队列（不自动挑最新下载）" \
  grep -q '无队列文件' "$SCRIPTS/watch_inbound_deliver.sh"
check "watcher 用 flock 防并发" \
  grep -q 'flock -n' "$SCRIPTS/watch_inbound_deliver.sh"
check "clawbot_upload.mjs 有 sha256 去重" \
  grep -q 'dedup' "$SCRIPTS/clawbot_upload.mjs"
check "clawbot_upload.mjs 复用前 HEAD 校验" \
  grep -q "method: \"HEAD\"" "$SCRIPTS/clawbot_upload.mjs"
check "deliver_sph.sh 无死变量 SEND_SCRIPT/BIN_DELIVER" \
  bash -c "! grep -qE 'SEND_SCRIPT|BIN_DELIVER' '$SCRIPTS/deliver_sph.sh'"
check "public_mirror.sh 校验 md5（不符即失败，不报 ok:true）" \
  grep -q 'md5 不一致' "$SCRIPTS/public_mirror.sh"
check "public_mirror.sh 发出前预检页面可达" \
  grep -q 'page_ok' "$SCRIPTS/public_mirror.sh"
check "public_mirror.sh 用安全临时路径上传（规避 curl -F 的 ; 问题）" \
  grep -q 'SAFE_PATH' "$SCRIPTS/public_mirror.sh"
check "public_mirror.sh 有 sha256 去重记账" \
  grep -q 'public_mirror.json' "$SCRIPTS/public_mirror.sh"
check "public_mirror.sh 输出公开托管警告" \
  grep -q 'publicWarning' "$SCRIPTS/public_mirror.sh"
check "deliver_sph.sh 走 HTTP/1.1 结论已写入注释" \
  grep -q 'NGHTTP2_ENHANCE_YOUR_CALM' "$SCRIPTS/deliver_sph.sh"

# ══════════════════════════════════════════════════════════════════════
section "6. 原文件指纹（sha256 与 sha256sum 一致）"
# ══════════════════════════════════════════════════════════════════════
EXPECT=$(sha256sum "$SMALL" | cut -d' ' -f1)
GOT=$(python3 - "$SMALL" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as f:
    for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())
PY
)
if [ "$EXPECT" = "$GOT" ]; then ok "分块 sha256 与 sha256sum 一致"; else bad "分块 sha256 与 sha256sum 一致" "$EXPECT != $GOT"; fi

# ══════════════════════════════════════════════════════════════════════
section "7. 可选：联网套件（下载 + 上传，不发消息）"
# ══════════════════════════════════════════════════════════════════════
if [ "${SPH_TEST_ONLINE:-0}" != "1" ]; then
  printf '  \033[33m-\033[0m 跳过（设 SPH_TEST_ONLINE=1 开启；需要视频号链接与网络）\n'
else
  URL="${SPH_TEST_URL:-}"
  if [ -z "$URL" ]; then
    bad "联网套件缺少 SPH_TEST_URL"
  else
    OUT=$(bash "$SCRIPTS/sph_fetch.sh" "$URL" --force 2>/dev/null | tail -1)
    json_field "sph_fetch.sh 返回 ok + original + sha256" "$OUT" \
      "d['ok'] is True and d.get('original') is True and len(d.get('sha256',''))==64"
    P=$(printf '%s' "$OUT" | python3 -c "import sys,json;print(json.load(sys.stdin).get('path',''))" 2>/dev/null)
    if [ -n "$P" ] && [ -f "$P" ]; then
      REAL=$(sha256sum "$P" | cut -d' ' -f1)
      CLAIMED=$(printf '%s' "$OUT" | python3 -c "import sys,json;print(json.load(sys.stdin).get('sha256',''))" 2>/dev/null)
      if [ "$REAL" = "$CLAIMED" ]; then ok "sph_fetch 报告的 sha256 == 磁盘文件"; else bad "sph_fetch 报告的 sha256 == 磁盘文件"; fi
      UP=$(node "$SCRIPTS/clawbot_upload.mjs" "$P" "sph-test.mp4" 2>/dev/null | tail -1)
      json_field "上传成功且 sha256 与本地一致" "$UP" \
        "d['ok'] is True and d.get('sha256')=='$REAL'"
    else
      bad "下载文件落盘"
    fi
  fi
fi

# ══════════════════════════════════════════════════════════════════════
printf '\n\033[1m结果：%d 通过 / %d 失败\033[0m\n' "$PASS" "$FAIL"
if [ "$FAIL" -gt 0 ]; then
  printf '失败项：\n'
  for n in "${FAILED_NAMES[@]}"; do printf '  - %s\n' "$n"; done
  exit 1
fi
exit 0

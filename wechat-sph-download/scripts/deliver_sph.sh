#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# deliver_sph.sh — 把下载好的视频号原文件送回用户。
#
# 铁律（2026-12-05 用户要求）：**不论视频多大，一律不压缩，直发原画质**。
#   → 本脚本里**没有任何 ffmpeg 调用**，压缩分支已彻底删除。
#     传 --compress 会直接报错，不会静默改变行为。
#   → 也**不自动切片**。切片必须先得到用户同意。
#
# 实测依据（2026-12-01/02/05，本机微信 CDN）：
#   1. **VIDEO(2) 通道本机不可用**：同一负载、同一 CDN 端点，
#      media_type=3(FILE) → 200，media_type=2(VIDEO) → 500（恒定）。
#      → mp4 必须走 FILE(3) 通用附件通道。
#   2. **大文件上传失败的真正根因是 HTTP/2**（2026-12-05 确诊 + 独立复现）：
#      Node 内置 fetch（undici）与 novac2c.cdn.weixin.qq.com 协商到 h2 后，大体积 POST
#      被流控层掐掉 —— `fetch failed` / `NGHTTP2_ENHANCE_YOUR_CALM` / `ERR_HTTP2_STREAM_ERROR`。
#      受控对照（10.82MB 真实视频，同一上传 URL，只差传输层，**未发消息**）：
#        HTTP/2   → 2/2 失败（19.1s、11.3s，均 stream error）
#        HTTP/1.1 → 1/2 成功（200 / 6.6s，拿到 x-encrypted-param），另一次 47.0s 500
#      → **强制 HTTP/1.1 后大文件能上传**（wx_deliver_mp4_raw.mjs 已改）。
#      历史上「>4MB 恒 500 / 8MB 上限」的结论，是把这个确定性故障误判成了体积上限。
#   3. **间歇 500 依然存在**（`x-error-code: -5104001`），与传输层无关，靠重试越过。
#   4. 上传耗时随体积增长：100KB≈7s，1MB≈85s，2MB≈38s，4MB≈70s。
#   5. **别用 lightclaw 公网 URL 中转给插件**：插件下载远程 URL 时不带 auth 头，
#      落地的是 193 字节 NEED_UIN_AND_SKEY（假成功，用户拿不到视频）。
#   6. **LightClaw 的 /drive/preview 链接需要鉴权**：匿名 GET 返回 193 字节
#      `{"code":500,"message":"NEED_UIN_AND_SKEY"}`；扩展里只有 /drive/save 与
#      /drive/preview，**没有公开分享接口**。
#   7. **gofile 下载页匿名可用**（2026-12-05 用真实 Chromium、全新无 cookie context 验证：
#      页面列出文件、点 Download 取到的字节 sha256 与本地完全一致）。
#      但 API 侧列内容要 Premium，curl 带 guestToken 也回 error-notPremium，
#      所以**无法用 curl 做「文件还在且大小正确」的强预检**，只能验证页面 200。
#      保留期未验证（FAQ 提到 ephemeral/cold storage 与过期设置）→ 按「可能过期」处理。
#
# 因此两条投递路径：
#   lightclawbot   原文件 → LightClaw 链接 → 正文放链接。客户端自带凭据，任意大小都行。
#   openclaw-weixin
#       **≤50MB → 原文件作为微信附件直接发**（用户点开即播）。HTTP/1.1 修好后大文件也能发。
#       **>50MB → 改用 gofile 链接**（2026-12-05 用户定的分界）。
#       兜底 → 附件通道彻底失败时发链接，两种形态：
#           默认（公开）  gofile 下载页 —— 匿名可开，但**任何人拿到都能下载**
#           --private     LightClaw 链接 —— 需鉴权，只有本人客户端能开，零公开暴露
#       两者都做了「发出前预检」：链接不可达就 fail，绝不把死链当成功。
#
# 用法：
#   deliver_sph.sh <abs.mp4> [caption] [accountId]
#   deliver_sph.sh --channel lightclawbot --target user:xxx --file /abs/a.mp4 --caption "标题"
#   deliver_sph.sh --dry-run --channel openclaw-weixin --file /abs/a.mp4    # 只算路由，不联网不发送
#   deliver_sph.sh --private --channel openclaw-weixin --file /abs/a.mp4    # 兜底改用 LightClaw 私有链接
#
# 环境变量：
#   SPH_WEIXIN_FILE_MAX       小/大文件分档门槛，默认 4194304（4MB）
#   SPH_SMALL_FILE_ATTEMPTS   ≤门槛时的附件通道重试轮数，默认 6
#   SPH_BIG_FILE_ATTEMPTS     >门槛时的附件通道重试轮数，默认 2
#   SPH_SMALL_FILE_TIMEOUT_MS ≤门槛时单次 CDN 上传超时，默认 120000
#   SPH_BIG_FILE_TIMEOUT_MS   >门槛时单次 CDN 上传超时，默认 90000
#   SPH_SKIP_FILE_ABOVE       微信附件通道的体积上限，默认 52428800（50MB）
#                            **≤50MB 一律走微信附件直接发；>50MB 改用 gofile 链接**（2026-12-05 用户定）
#   SPH_PRIVATE_LINK=1        附件失败时用 LightClaw 私有链接（等价 --private）；默认用 gofile 公开链接
#   ATTEMPTS                  显式覆盖两个分档的轮数（不设则不覆盖）
#   RAW_CDN_TIMEOUT_MS        显式覆盖单次 CDN 超时（不设则不覆盖）
#
# 输出（stdout，永远是 JSON）：
#   {"ok":true,"mode":"weixin-file|cloud-link","sent":1,"bytes":123,"url":"...","messageId":"..."}
#   {"ok":false,"error":"...","stage":"upload|send"}
#
# 退出码：0 成功 / 1 投递失败
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

SKILL_DIR="/root/.openclaw/workspace/skills/wechat-sph-download"
UPLOAD_SCRIPT="$SKILL_DIR/scripts/clawbot_upload.mjs"
MIRROR_SCRIPT="$SKILL_DIR/scripts/public_mirror.sh"
RAW_DELIVER="$SKILL_DIR/scripts/wx_deliver_mp4_raw.mjs"
LINK_SCRIPT="$SKILL_DIR/scripts/wx_send_link.mjs"

WEIXIN_FILE_MAX="${SPH_WEIXIN_FILE_MAX:-4194304}"
SKIP_FILE_ABOVE="${SPH_SKIP_FILE_ABOVE:-52428800}"   # 50MB：≤50MB 走微信附件，>50MB 走 gofile 链接

# ── 参数解析（兼容旧的位置参数用法）────────────────────────────────────
CHANNEL="openclaw-weixin"
TARGET=""
VIDEO=""
CAPTION=""
ACCOUNT=""
COMPRESS=0
DRY_RUN=0
PRIVATE_LINK="${SPH_PRIVATE_LINK:-0}"
POSITIONAL=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --compress) COMPRESS=1; shift ;;
    --raw)      COMPRESS=0; shift ;;
    --dry-run)  DRY_RUN=1;   shift ;;
    --private)  PRIVATE_LINK=1; shift ;;
    --public)   PRIVATE_LINK=0; shift ;;
    --channel)  CHANNEL="${2:-}"; shift 2 ;;
    --target)   TARGET="${2:-}";  shift 2 ;;
    --file)     VIDEO="${2:-}";   shift 2 ;;
    --caption)  CAPTION="${2:-}"; shift 2 ;;
    --account)  ACCOUNT="${2:-}"; shift 2 ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done
[[ -n "$VIDEO"   ]] || VIDEO="${POSITIONAL[0]:-}"
[[ -n "$CAPTION" ]] || CAPTION="${POSITIONAL[1]:-}"
[[ -n "$ACCOUNT" ]] || ACCOUNT="${POSITIONAL[2]:-}"

# ── JSON 输出必须转义：标题/路径里可能有 " 或 \，不转义会产出非法 JSON ──
json_escape() {
  local s=${1-}
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  s=${s//$'\t'/\\t}
  printf '%s' "$s"
}

fail() {
  printf '{"ok":false,"error":"%s","stage":"%s"}\n' "$(json_escape "$1")" "$(json_escape "$2")"
  exit 1
}

# 压缩分支已从代码里彻底删除：用户要求「不论多大一律原画直发」。
# 保留这个开关只是为了让误用的人得到明确报错，而不是静默地改变了行为。
if [[ "$COMPRESS" -eq 1 ]]; then
  fail "压缩已禁用：用户要求一律原画直发（不转码、不降码率、不切片）" "input"
fi

[[ -n "$VIDEO" ]] || fail "缺少视频文件路径" "input"
[[ -f "$VIDEO" ]] || fail "视频文件不存在：$VIDEO" "input"

src_size=$(stat -c%s "$VIDEO")
[[ -n "$CAPTION" ]] || CAPTION="$(basename "$VIDEO" | sed -e 's/\.[^.]*$//')"
mb=$(awk -v b="$src_size" 'BEGIN{printf "%.2f", b/1048576}')

# ── 路由决策（单一事实来源：真实投递和 --dry-run 都走这里）──────────────
# 输出：<mode> <attempts> <timeoutMs>
#   mode = weixin-file | cloud-link
plan_route() {
  local size=$1
  if [[ "$size" -gt "$SKIP_FILE_ABOVE" ]]; then
    echo "cloud-link 0 0"; return
  fi
  local attempts timeout
  if [[ "$size" -le "$WEIXIN_FILE_MAX" ]]; then
    attempts="${SPH_SMALL_FILE_ATTEMPTS:-6}"; timeout="${SPH_SMALL_FILE_TIMEOUT_MS:-120000}"
  else
    attempts="${SPH_BIG_FILE_ATTEMPTS:-2}";   timeout="${SPH_BIG_FILE_TIMEOUT_MS:-90000}"
  fi
  # 只有调用方**显式**设了才覆盖。以前这里给 ATTEMPTS/RAW_CDN_TIMEOUT_MS 设了默认值，
  # 导致下面的非空判断恒真，分档预算被 8 轮 / 600s 覆盖掉（2026-12-05 修）。
  if [[ -n "${ATTEMPTS:-}" ]]; then attempts="$ATTEMPTS"; fi
  if [[ -n "${RAW_CDN_TIMEOUT_MS:-}" ]]; then timeout="$RAW_CDN_TIMEOUT_MS"; fi
  # 超时按体积兜底：按 300KB/s 估算，大文件不会被自己的 AbortController 掐断。
  # 50MB → 约 171s；封顶 600s。实测 10.82MB 走 HTTP/1.1 只要 6.6s（约 1.6MB/s），
  # 所以这个兜底很宽松，只是防慢上行。
  local floor_ms=$(( size / 307200 * 1000 ))
  [ "$floor_ms" -gt 600000 ] && floor_ms=600000
  if [ "$floor_ms" -gt "$timeout" ]; then timeout="$floor_ms"; fi
  echo "weixin-file $attempts $timeout"
}

read -r ROUTE_MODE ROUTE_ATTEMPTS ROUTE_TIMEOUT <<< "$(plan_route "$src_size")"

# 通道与 target 校验要在 --dry-run 之前做，否则 dry-run 会给非法输入报 ok:true，
# 测试就失去意义（2026-12-05 修）。
case "$CHANNEL" in
  lightclawbot)
    [[ -n "$TARGET" ]] || fail "lightclawbot 通道缺少 --target" "input" ;;
  openclaw-weixin) ;;
  *) fail "不支持的通道：${CHANNEL}（只能是 lightclawbot 或 openclaw-weixin）" "input" ;;
esac

FALLBACK="public-mirror"
[[ "$PRIVATE_LINK" == "1" ]] && FALLBACK="lightclaw-private"

if [[ "$DRY_RUN" -eq 1 ]]; then
  printf '{"ok":true,"dryRun":true,"mode":"%s","bytes":%s,"mb":"%s","attempts":%s,"timeoutMs":%s,"channel":"%s","fallback":"%s"}\n' \
    "$(json_escape "$ROUTE_MODE")" "$src_size" "$mb" "$ROUTE_ATTEMPTS" "$ROUTE_TIMEOUT" \
    "$(json_escape "$CHANNEL")" "$(json_escape "$FALLBACK")"
  exit 0
fi

# systemd 的 PATH 不含 nvm，node 会 "command not found" —— 显式定位
NODE_BIN="$(command -v node || true)"
if [[ -z "$NODE_BIN" ]]; then
  NODE_BIN="$(ls -1d /root/.nvm/versions/node/*/bin/node 2>/dev/null | sort -V | tail -1)"
fi
[[ -n "$NODE_BIN" && -x "$NODE_BIN" ]] || fail "未找到 node 可执行文件" "send"

if [[ -n "$ACCOUNT" ]]; then export WX_ACCOUNT="$ACCOUNT"; fi

# ── 通用：把原文件传 LightClaw，拿公网 URL ─────────────────────────────
# 上传的就是本地这份文件，一个字节都没改。
LAST_UPLOAD_ERR=""
upload_original() {
  local out url
  out=$("$NODE_BIN" "$UPLOAD_SCRIPT" "$VIDEO" "sph-video.mp4" 2>&1)
  if echo "$out" | grep -q '"ok":true'; then
    url=$(echo "$out" | grep -o '"url":"[^"]*"' | head -1 | cut -d'"' -f4)
    echo "$url"
    return 0
  fi
  LAST_UPLOAD_ERR=$(echo "$out" | grep -o '"error":"[^"]*"' | head -1 | cut -d'"' -f4)
  LAST_UPLOAD_ERR="${LAST_UPLOAD_ERR:-上传失败}"
  return 1
}

build_body_private() {  # <标题> <MB> <url>
  printf '%s\n\n原画质 MP4（未压缩，%s MB）\n\n微信附件通道失败，已改为下载链接。\n这条链接需要鉴权：请在 LightClaw 客户端里打开（微信内置浏览器打不开）。\n%s' "$1" "$2" "$3"
}
build_body_public() {   # <标题> <MB> <url>
  printf '%s\n\n原画质 MP4（未压缩，%s MB）\n\n微信附件通道失败，已改为公开下载链接（任何人都能下载，请勿转发给不相关的人）：\n%s\n\n链接可能过期，失效时让我重新生成。' "$1" "$2" "$3"
}

# ══════════════════════════════════════════════════════════════════════
# 路径 A：lightclawbot（链接投递，任意大小）
# ══════════════════════════════════════════════════════════════════════
if [[ "$CHANNEL" == "lightclawbot" ]]; then
  [[ -n "$TARGET" ]] || fail "缺少 --target" "input"
  URL="$(upload_original)" || fail "原文件上传失败：$LAST_UPLOAD_ERR" "upload"
  BODY="$(build_body "$CAPTION" "$mb" "$URL")"
  if command -v openclaw >/dev/null 2>&1; then
    SEND_OUT=$(timeout 120 openclaw message send \
        --channel lightclawbot --account 100016122689 \
        --target "$TARGET" --message "$BODY" --json 2>&1)
    if [[ $? -eq 0 ]]; then
      MID=$(echo "$SEND_OUT" | grep -o '"messageId":"[^"]*"' | head -1 | cut -d'"' -f4)
      printf '{"ok":true,"mode":"cloud-link","sent":1,"bytes":%s,"url":"%s","messageId":"%s"}\n' \
        "$src_size" "$(json_escape "$URL")" "$(json_escape "${MID:-}")"
      exit 0
    fi
    echo "$SEND_OUT" | tail -3 >&2
  fi
  # CLI 不可用/失败：把 URL 交给上层用 message 工具发（同一套账号）。
  printf '{"ok":true,"mode":"cloud-link","sent":0,"bytes":%s,"url":"%s","hint":"用 message 工具发 channel=lightclawbot accountId=100016122689，正文放这个 URL（不要放 media=，会匿名下载拿不到文件）"}\n' \
    "$src_size" "$(json_escape "$URL")"
  exit 0
fi

# ══════════════════════════════════════════════════════════════════════
# 路径 B：openclaw-weixin（原生微信）
# ══════════════════════════════════════════════════════════════════════
if [[ "$CHANNEL" != "openclaw-weixin" ]]; then
  fail "不支持的通道：${CHANNEL}（只能是 lightclawbot 或 openclaw-weixin）" "input"
fi

FILE_ERR=""

# ── B1：原文件作为微信附件直接发（不压缩）───────────────────────────
if [[ "$ROUTE_MODE" == "weixin-file" ]]; then
  if [[ -f "$RAW_DELIVER" ]]; then
    out=$(MAX_ATTEMPTS="$ROUTE_ATTEMPTS" WX_CDN_TIMEOUT_MS="$ROUTE_TIMEOUT" \
          "$NODE_BIN" "$RAW_DELIVER" "$VIDEO" "$CAPTION" 2>&1)
    if echo "$out" | grep -q '"ok":true'; then
      mid=$(echo "$out" | grep -o '"messageId":"[^"]*"' | head -1 | cut -d'"' -f4)
      printf '{"ok":true,"mode":"weixin-file","sent":1,"messageId":"%s","bytes":%s}\n' \
        "$(json_escape "${mid:-}")" "$src_size"
      exit 0
    fi
    FILE_ERR=$(echo "$out" | grep -o '"error":"[^"]*"' | head -1 | cut -d'"' -f4)
    FILE_ERR="${FILE_ERR:-微信附件通道投递失败}"
    # 无法确认送达（响应体解析失败）时不要重试，否则可能重复投递。
    if echo "$out" | grep -q '"needUserDecision":true'; then
      fail "微信附件投递结果无法确认，为避免重复发送已停止：${FILE_ERR}" "send"
    fi
  else
    FILE_ERR="缺少原画投递脚本 ${RAW_DELIVER}"
  fi
  echo "  微信附件通道失败（${FILE_ERR}），改走原文件链接投递" >&2
else
  FILE_ERR="文件 ${mb}MB 超过微信附件上限 ${SKIP_FILE_ABOVE} 字节（50MB），按规则改用 gofile 链接"
  echo "  $FILE_ERR" >&2
fi

# ── B2：兜底 → 发「标题 + 原文件链接」文本 ────────────────────────────
# 默认走 gofile 公开链接（匿名可开）；--private / SPH_PRIVATE_LINK=1 走 LightClaw 私有链接。
# 两者都在各自脚本内做了发出前预检，链接不可达就 fail，不发死链。
MIRROR_ERR=""
if [[ "$PRIVATE_LINK" == "1" ]]; then
  URL="$(upload_original)" || fail "原文件上传失败：$LAST_UPLOAD_ERR" "upload"
  BODY="$(build_body_private "$CAPTION" "$mb" "$URL")"
  LINK_KIND="private"
else
  URL=""
  if [[ -f "$MIRROR_SCRIPT" ]]; then
    MOUT=$(bash "$MIRROR_SCRIPT" "$VIDEO" "sph-video.mp4" 2>&1)
    if echo "$MOUT" | grep -q '"ok":true'; then
      URL=$(echo "$MOUT" | grep -o '"pageUrl":"[^"]*"' | head -1 | cut -d'"' -f4)
    else
      MIRROR_ERR=$(echo "$MOUT" | grep -o '"error":"[^"]*"' | head -1 | cut -d'"' -f4)
      MIRROR_ERR="${MIRROR_ERR:-公开镜像失败}"
    fi
  else
    MIRROR_ERR="缺少公开镜像脚本 $MIRROR_SCRIPT"
  fi
  # 公开镜像失败 → 退回私有链接（不公开也比什么都发不出去强）
  if [[ -z "$URL" ]]; then
    echo "  公开镜像失败（${MIRROR_ERR}），退回 LightClaw 私有链接" >&2
    URL="$(upload_original)" || fail "公开镜像失败（${MIRROR_ERR}）；私有链接上传也失败：$LAST_UPLOAD_ERR" "upload"
    BODY="$(build_body_private "$CAPTION" "$mb" "$URL")"
    LINK_KIND="private-fallback"
  else
    BODY="$(build_body_public "$CAPTION" "$mb" "$URL")"
    LINK_KIND="public"
  fi
fi

if [[ -f "$LINK_SCRIPT" ]]; then
  OUT=$("$NODE_BIN" "$LINK_SCRIPT" "$URL" "$BODY" "$ACCOUNT" 2>&1)
  if echo "$OUT" | grep -q '"ok":true'; then
    MID=$(echo "$OUT" | grep -o '"messageId":"\{0,1\}[^",}]*' | head -1 | sed -e 's/"messageId":"\{0,1\}//' -e 's/"$//')
    printf '{"ok":true,"mode":"cloud-link","linkKind":"%s","sent":1,"bytes":%s,"url":"%s","messageId":"%s","note":"微信附件通道不可用，已改为发原文件下载链接"}\n' \
      "$(json_escape "$LINK_KIND")" "$src_size" "$(json_escape "$URL")" "$(json_escape "${MID:-}")"
    exit 0
  fi
  LINK_ERR=$(echo "$OUT" | grep -o '"error":"[^"]*"' | head -1 | cut -d'"' -f4)
  echo "$OUT" | tail -3 >&2
  if [[ -n "$FILE_ERR" ]]; then
    fail "微信投递失败（附件通道：${FILE_ERR}；链接通道：${LINK_ERR:-未知}）" "send"
  fi
  fail "微信投递失败（链接通道：${LINK_ERR:-未知}）" "send"
fi
fail "缺少链接投递脚本 ${LINK_SCRIPT}" "send"

#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# public_mirror.sh — 把本地文件上传到 gofile.io，返回**匿名可打开**的下载页 URL。
#
# 为什么需要它（P0-1）：
#   微信附件通道对 >4MB 是间歇 500（7.15MB / 7.33MB 重试后成功过，≥8MB 从未成功）。
#   附件彻底失败时需要一条接收方真能打开的链接：
#     · LightClaw /drive/preview 需鉴权 → 匿名 GET 返回 193 字节 NEED_UIN_AND_SKEY
#     · gofile 下载页**匿名可用**（2026-12-05 用真实 Chromium 全新无 cookie context 验证：
#       页面列出文件、点 Download 取到的字节 sha256 与本地完全一致）
#
# ⚠️ 这是**公开托管**：拿到链接的任何人都能下载，没有鉴权、不可撤回、可能被缓存/索引。
#    只在接收方无法用 LightClaw 客户端时才用（deliver_sph.sh 默认走这条，
#    用 --private 可改回 LightClaw 私有链接）。
#
# 2026-12-05 实测要点：
#   · 上传匿名可用；响应 data.md5 与本地 md5 一致 → 完整性可校验
#   · **必须发页面 URL（/d/<code>），不要发直链**：直链 store*.gofile.io/download/web/...
#     在浏览器会话里能下，但匿名 curl 只拿到 302（网站用自建访客账号 + wt 令牌取内容）
#   · API 侧列内容需要 Premium（curl 带 guestToken 也回 error-notPremium），
#     所以**无法用 curl 做"文件还在且大小正确"的强预检**，只能验证页面 200；
#     强校验见 scripts/verify_public_link.mjs（用 Chromium 渲染）
#   · 保留期**未验证**（FAQ 提到 ephemeral / cold storage 与过期设置，答案读不到）
#     → 一律按"可能过期"处理，并在输出里写明
#   · gofile 有流量/频率限制（FAQ 有 429 条目），所以加了去重记账避免重复上传
#
# 用法：bash scripts/public_mirror.sh <abs-file> [display-name]
# 环境变量：
#   SPH_MIRROR_TTL_MS     去重有效期，默认 86400000（24h）
#   SPH_MIRROR_FORCE=1    忽略去重，强制重新上传
#   SPH_MIRROR_ATTEMPTS   上传尝试次数，默认 2
#
# 输出（stdout，永远是 JSON）：
#   {"ok":true,"provider":"gofile","pageUrl":"https://gofile.io/d/xxxx","bytes":123,
#    "sha256":"...","md5Match":true,"reused":false,
#    "publicWarning":"...","expiresNote":"..."}
#   {"ok":false,"error":"...","stage":"input|provider|upload|verify"}
#
# 退出码：0 成功 / 1 失败（md5 不符、页面不可达都算失败，绝不返回 ok:true）
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

SKILL_DIR="/root/.openclaw/workspace/skills/wechat-sph-download"
LEDGER="$SKILL_DIR/cache/public_mirror.json"
TTL_MS="${SPH_MIRROR_TTL_MS:-86400000}"
ATTEMPTS="${SPH_MIRROR_ATTEMPTS:-2}"
FORCE="${SPH_MIRROR_FORCE:-0}"

FILE="${1:-}"
NAME_ARG="${2:-}"

json_escape() {
  local s=${1-}
  s=${s//\\/\\\\}; s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}; s=${s//$'\r'/\\r}; s=${s//$'\t'/\\t}
  printf '%s' "$s"
}
fail() {
  printf '{"ok":false,"error":"%s","stage":"%s"}\n' "$(json_escape "$1")" "$(json_escape "$2")"
  exit 1
}

[[ -n "$FILE" ]] || fail "用法: public_mirror.sh <abs-file> [display-name]" "input"
[[ -f "$FILE" ]] || fail "文件不存在：$FILE" "input"

BYTES=$(stat -c%s "$FILE")
SHA=$(sha256sum "$FILE" | cut -d' ' -f1)
MD5=$(md5sum "$FILE" | cut -d' ' -f1)

# ── 文件名必须 ASCII 安全：curl -F 的 filename= 里出现 ; 或 " 会破坏表单 ──────
safe_name() {
  local n="${1:-}"
  [[ -n "$n" ]] || n="$(basename "$FILE")"
  n=$(printf '%s' "$n" | sed -e 's/[^[:print:]]/_/g' -e 's/[^A-Za-z0-9._-]/_/g')
  # 保留原扩展名（默认 .mp4）
  local ext="${n##*.}"
  if [[ "$ext" == "$n" || -z "$ext" ]]; then
    n="${n}.mp4"
  fi
  # 截断过长的名字
  if [ "${#n}" -gt 80 ]; then
    local base="${n%.*}" ext2="${n##*.}"
    n="${base:0:70}.${ext2}"
  fi
  printf '%s' "$n"
}
NAME="$(safe_name "$NAME_ARG")"

# ── 去重记账：同一文件不重复公开 ────────────────────────────────────────
read_ledger() {
  python3 - "$LEDGER" <<'PY' 2>/dev/null || echo '{}'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    print(json.dumps(d if isinstance(d, dict) else {}))
except Exception:
    print("{}")
PY
}
write_ledger() { # write_ledger <json-entry>
  python3 - "$LEDGER" "$1" "$TTL_MS" <<'PY' 2>/dev/null || true
import json, os, sys, time
path, entry, ttl = sys.argv[1], json.loads(sys.argv[2]), int(sys.argv[3])
try:
    d = json.load(open(path, encoding="utf-8"))
    if not isinstance(d, dict): d = {}
except Exception:
    d = {}
now = int(time.time() * 1000)
keep_ms = ttl * 7
d = {k: v for k, v in d.items() if isinstance(v, dict) and now - v.get("uploadedAt", 0) < keep_ms}
d[entry["sha256"]] = entry
os.makedirs(os.path.dirname(path), exist_ok=True)
json.dump(d, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
PY
}

# 页面是否匿名可达（弱预检：只能证明链接没被删）
page_ok() {
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 -L "$1" 2>/dev/null || echo 000)
  [[ "$code" == "200" ]]
}

PUBLIC_WARNING="公开托管：拿到链接的任何人都能下载，无鉴权、不可撤回、可能被缓存或索引"
EXPIRES_NOTE="保留期未验证（gofile FAQ 提到 ephemeral/cold storage 与过期设置），链接可能过期；失效时请重新生成"

if [[ "$FORCE" != "1" ]]; then
  HIT=$(read_ledger | python3 -c "
import json, sys, time
d = json.load(sys.stdin)
e = d.get('$SHA')
if isinstance(e, dict) and e.get('bytes') == $BYTES and time.time()*1000 - e.get('uploadedAt', 0) < $TTL_MS:
    print(json.dumps(e, ensure_ascii=False))
" 2>/dev/null || true)
  if [[ -n "$HIT" ]]; then
    PAGE=$(printf '%s' "$HIT" | python3 -c "import sys,json;print(json.load(sys.stdin).get('pageUrl',''))" 2>/dev/null)
    if [[ -n "$PAGE" ]] && page_ok "$PAGE"; then
      printf '{"ok":true,"provider":"gofile","pageUrl":"%s","bytes":%s,"sha256":"%s","md5Match":true,"reused":true,"publicWarning":"%s","expiresNote":"%s"}\n' \
        "$(json_escape "$PAGE")" "$BYTES" "$SHA" "$(json_escape "$PUBLIC_WARNING")" "$(json_escape "$EXPIRES_NOTE")"
      exit 0
    fi
    echo "[mirror] 记账里的链接已失效，重新上传" >&2
  fi
fi

# ── 1) 取上传服务器 ───────────────────────────────────────────────────
SRV=$(curl -s --max-time 20 https://api.gofile.io/servers \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["servers"][0]["name"])' 2>/dev/null || true)
[[ -n "$SRV" ]] || fail "gofile 取服务器列表失败" "provider"

# ── 2) 上传（带重试）──────────────────────────────────────────────────
# curl 的 -F "file=@<路径>;filename=..." 会把路径里的 ; 当成参数分隔符 ——
# 视频号标题可能含 ; 或 "，直接传原路径会静默失败（2026-12-05 实测）。
# 所以先在临时目录里建一个**安全名字**的软链接（失败则复制），从那里上传。
TMPDIR_UP="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_UP"' EXIT
SAFE_PATH="$TMPDIR_UP/$NAME"
if ! ln -s "$FILE" "$SAFE_PATH" 2>/dev/null; then
  cp -f "$FILE" "$SAFE_PATH" || fail "无法准备上传文件：$FILE" "input"
fi

RESP=""
for attempt in $(seq 1 "$ATTEMPTS"); do
  RESP=$(curl -s --max-time 900 -F "file=@${SAFE_PATH}" \
         "https://${SRV}.gofile.io/contents/uploadfile" 2>/dev/null || true)
  if printf '%s' "$RESP" | python3 -c 'import sys,json;d=json.load(sys.stdin);sys.exit(0 if d.get("status")=="ok" else 1)' 2>/dev/null; then
    break
  fi
  echo "[mirror] 上传第 ${attempt}/${ATTEMPTS} 次失败: $(printf '%s' "$RESP" | head -c 160)" >&2
  RESP=""
  [[ "$attempt" -lt "$ATTEMPTS" ]] && sleep $((attempt * 3))
done
[[ -n "$RESP" ]] || fail "gofile 上传失败（重试 ${ATTEMPTS} 次）" "upload"

# ── 3) 解析 + 完整性校验（md5 必须与本地一致）───────────────────────────
PARSED=$(printf '%s' "$RESP" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    print(json.dumps({"ok": False, "err": "响应不是 JSON"})); sys.exit(0)
data = d.get("data") or {}
print(json.dumps({
    "ok": d.get("status") == "ok",
    "err": str(d)[:200] if d.get("status") != "ok" else "",
    "pageUrl": data.get("downloadPage", ""),
    "id": data.get("id", ""),
    "md5": data.get("md5", ""),
    "size": data.get("size"),
    "name": data.get("name", ""),
    "server": (data.get("servers") or [""])[0],
}, ensure_ascii=False))
' 2>/dev/null || true)
[[ -n "$PARSED" ]] || fail "gofile 响应无法解析" "upload"

PAGE=$(printf '%s' "$PARSED" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("pageUrl",""))' 2>/dev/null)
RMD5=$(printf '%s' "$PARSED" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("md5",""))' 2>/dev/null)
RSIZE=$(printf '%s' "$PARSED" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("size") or 0)' 2>/dev/null)
RID=$(printf '%s' "$PARSED" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("id",""))' 2>/dev/null)
RNAME=$(printf '%s' "$PARSED" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("name",""))' 2>/dev/null)
RSRV=$(printf '%s' "$PARSED" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("server",""))' 2>/dev/null)

[[ -n "$PAGE" ]] || fail "gofile 未返回下载页 URL" "upload"

# md5 不符 = 文件传坏了，绝不能报 ok:true（这是旧版脚本的缺陷）
if [[ "$RMD5" != "$MD5" ]]; then
  fail "上传后 md5 不一致（本地 ${MD5} / 云端 ${RMD5}），文件可能损坏，已丢弃该链接" "verify"
fi
if [[ "$RSIZE" != "$BYTES" ]]; then
  fail "上传后大小不一致（本地 ${BYTES} / 云端 ${RSIZE}），已丢弃该链接" "verify"
fi

# ── 4) 页面可达性预检：发死链比不发更糟 ────────────────────────────────
if ! page_ok "$PAGE"; then
  fail "下载页匿名访问失败（${PAGE}），不返回该链接" "verify"
fi

DIRECT="https://${RSRV}.gofile.io/download/web/${RID}/${RNAME}"

ENTRY=$(python3 -c '
import json, sys, time
print(json.dumps({
    "pageUrl": sys.argv[1], "directUrl": sys.argv[2], "bytes": int(sys.argv[3]),
    "sha256": sys.argv[4], "uploadedAt": int(time.time() * 1000),
}, ensure_ascii=False))
' "$PAGE" "$DIRECT" "$BYTES" "$SHA")
write_ledger "$ENTRY"

printf '{"ok":true,"provider":"gofile","pageUrl":"%s","directUrl":"%s","bytes":%s,"sha256":"%s","md5Match":true,"reused":false,"publicWarning":"%s","expiresNote":"%s"}\n' \
  "$(json_escape "$PAGE")" "$(json_escape "$DIRECT")" "$BYTES" "$SHA" \
  "$(json_escape "$PUBLIC_WARNING")" "$(json_escape "$EXPIRES_NOTE")"
exit 0

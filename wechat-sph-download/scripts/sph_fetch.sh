#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# sph_fetch.sh — 下载一条视频号分享链接，输出归一化 JSON。
#
# 调用 QuickDownload 的 CLI（/usr/local/bin/quickdownload），解析它的 --json
# 输出，输出统一结构供上层决定「发文件」还是「报失败」。
#
# 用法：
#   sph_fetch.sh <分享链接> [--force]
#
# 输出（stdout，永远是 JSON）：
#   {"ok":true,"path":"/abs/path.mp4","title":"...","bytes":123,"taskId":"...","url":"..."}
#   {"ok":false,"error":"失败原因（用户可读）","stage":"parse|download|internal"}
#
# 退出码：0 成功 / 1 下载失败 / 2 用法错误 / 3 本机环境不满足
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

QD_BIN=""
for cand in /usr/local/bin/quickdownload \
            /root/QuickDownload/src-tauri/target/release/quickdownload; do
  [[ -x "$cand" ]] && { QD_BIN="$cand"; break; }
done

url="${1:-}"
# --force 允许出现在任意位置。以前只读 $2，而且拿到手也没传给 QuickDownload ——
# 结果同一条链接重复下载时会命中去重、返回旧文件，而不是重新拉原文件。
force=""
for a in "$@"; do
  [[ "$a" == "--force" ]] && force="--force"
done

if [[ -z "$url" ]]; then
  echo '{"ok":false,"error":"缺少分享链接","stage":"internal"}'
  exit 2
fi

# 用户消息里链接可能带尾随空格/引号/标点，先剥掉再判断
url="$(printf '%s' "$url" | sed -e 's/[[:space:]].*$//' -e 's/["'"'"']$//' -e 's/[，,。.]$//')"

if [[ ! "$url" == https://weixin.qq.com/sph/* ]]; then
  echo '{"ok":false,"error":"不是视频号分享链接（应以 https://weixin.qq.com/sph/ 开头）","stage":"parse"}'
  exit 2
fi
if [[ -z "$QD_BIN" ]]; then
  echo '{"ok":false,"error":"本机未安装 QuickDownload 可执行文件","stage":"internal"}'
  exit 3
fi

# 解析服务未就绪 → 先尝试拉起来（幂等），拉不起来才报错。
# 服务是独立进程，父 shell 退出就会被带走（日志里 "Shutting down downloader..."），
# ensure 用 setsid 重新拉起，让它脱离当前会话。
SVC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/wx_service.sh"
if [[ -x "$SVC" ]]; then
  bash "$SVC" ensure >/dev/null 2>&1 || true
fi
if ! "$QD_BIN" wechat status >/dev/null 2>&1; then
  echo '{"ok":false,"error":"本机视频号解析服务未就绪（端口 2022），无法解析视频号链接","stage":"parse"}'
  exit 3
fi

python3 - "$QD_BIN" "$url" "$force" <<'PYEOF'
import json, os, subprocess, sys, hashlib

QD_BIN, url, force = sys.argv[1], sys.argv[2], sys.argv[3]


def sha256_of(path):
    """原文件指纹 —— 用来证明投递出去的文件没被压缩/转码过。"""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def emit(ok, **kw):
    out = {"ok": ok}
    out.update(kw)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0 if ok else 1)


def run_qd(extra_args):
    """跑 quickdownload download --json，返回 (data, stderr, exit_code)。"""
    cmd = [QD_BIN, "download", url, "--json"] + list(extra_args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return None, "下载超时（超过 15 分钟）", 1
    try:
        return json.loads(p.stdout), p.stderr.strip(), p.returncode
    except Exception:
        return None, p.stderr.strip(), p.returncode


def history_rows():
    try:
        p = subprocess.run([QD_BIN, "history", "--json", "--limit", "100"],
                           capture_output=True, text=True, timeout=60)
        rows = json.loads(p.stdout)
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def ok_from_task(t):
    """t 是 outcome.tasks 里的一条。成功则 emit 并退出。"""
    path = t.get("outputPath") or ""
    if not path or not os.path.exists(path):
        emit(False, error="下载完成但文件不存在：" + path, stage="download")
    emit(True, path=path, title=(t.get("title") or "").strip(),
         bytes=os.path.getsize(path), taskId=t.get("id") or "", url=url,
         original=True, sha256=sha256_of(path))


# 首次下载就带上 --force（如果用户要求），避免命中去重拿到旧文件
extra = [force] if force else []
data, err, code = run_qd(extra)

# ── 失败分支：QuickDownload 用 failures[].message 说明原因 ──────────────
if isinstance(data, dict) and data.get("failures"):
    msgs = [(f.get("message") or "").strip() for f in data["failures"]]
    msgs = [m for m in msgs if m]
    reason = "；".join(msgs) if msgs else "未知原因"
    stage = "parse" if ("解析" in reason or "视频号" in reason) else "download"
    emit(False, error=reason, stage=stage)

# ── 成功分支 ───────────────────────────────────────────────────────────
if isinstance(data, dict):
    for t in (data.get("outcome") or {}).get("tasks") or []:
        if t.get("status") == "done" and t.get("outputPath"):
            ok_from_task(t)
        if t.get("status") == "failed":
            emit(False, error=(t.get("error") or "下载失败").strip(), stage="download")

    # ── 去重命中：enqueued.skipped 里有 existingTaskId ────────────────
    #    同一条链接之前下过 → 新任务没建。若历史成品还在，直接复用；
    #    成品已被清理（磁盘紧张时会被删）→ 用 --force 重下一次。
    for s in (data.get("enqueued") or {}).get("skipped") or []:
        tid = s.get("existingTaskId")
        if not tid:
            continue
        for row in history_rows():
            if row.get("id") == tid and row.get("outputPath") and os.path.exists(row["outputPath"]):
                emit(True, path=row["outputPath"], title=(row.get("title") or "").strip(),
                     bytes=os.path.getsize(row["outputPath"]), taskId=tid, url=url,
                     original=True, sha256=sha256_of(row["outputPath"]))
        data2, err2, code2 = run_qd(["--force"])
        if isinstance(data2, dict):
            for t in (data2.get("outcome") or {}).get("tasks") or []:
                if t.get("status") == "done" and t.get("outputPath"):
                    ok_from_task(t)
                if t.get("status") == "failed":
                    emit(False, error=(t.get("error") or "下载失败").strip(), stage="download")
        emit(False, error=(err2.splitlines()[-1] if err2 else "重新下载失败"), stage="download")

# ── 兜底 ────────────────────────────────────────────────────────────
if code == 130:
    emit(False, error="下载被中断", stage="download")
if code == 1:
    emit(False, error=(err.splitlines()[-1] if err else "下载失败（QuickDownload 未给出原因）"), stage="download")
emit(False, error=(err.splitlines()[-1] if err else "QuickDownload 无输出且未成功"), stage="internal")
PYEOF

#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# wx_service.sh — 保证本机视频号解析服务（端口 2022）在跑。
#
# 用法：
#   wx_service.sh ensure   # 不在跑就拉起来，在跑就什么都不做（幂等）
#   wx_service.sh status
#
# 输出（stdout，永远是 JSON）：
#   {"ok":true,"state":"running","port":2022}
#   {"ok":false,"error":"...","state":"down"}
#
# 退出码：0 服务就绪 / 1 拉不起来
#
# ── 为什么用 systemd 而不是 nohup/setsid（2026-12-01 踩坑）──────────────
# 1. setsid 只是脱离终端会话，进程仍是 exec 进程树的子节点。
#    OpenClaw kill 掉一个 exec session 时会连带杀掉整棵子树
#    → 解析服务跟着陪葬（实测：kill session "lucky-prairie" 后端口 2022 直接没了）。
# 2. systemd 管的进程挂在 init 下，不属于任何 exec 树，kill exec 不影响它。
#    配合 Restart=always，服务自己崩了也会被拉起来。
#
# unit: /etc/systemd/system/wx-video-downloader.service
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

UNIT="wx-video-downloader.service"
BIN="/root/wx_channels_download/dist/wx_video_download_linux"
WORKDIR="/root/wx_channels_download/dist"
LOG="/root/wx-config/logs/wxvd_server.log"
PORT=2022

port_open() {
  ss -lnt 2>/dev/null | grep -q ":$PORT "
}

has_unit() {
  systemctl list-unit-files "$UNIT" 2>/dev/null | grep -q "$UNIT"
}

start_fallback() {
  # 没有 systemd unit 时的兜底：setsid + nohup（至少能脱离终端会话）
  [[ -x "$BIN" ]] || return 1
  mkdir -p "$(dirname "$LOG")"
  (cd "$WORKDIR" && setsid nohup "$BIN" server >>"$LOG" 2>&1 </dev/null &)
  for _ in $(seq 1 20); do
    sleep 1
    port_open && return 0
  done
  return 1
}

case "${1:-ensure}" in
  status)
    if port_open; then
      echo '{"ok":true,"state":"running","port":2022}'
      exit 0
    fi
    echo '{"ok":false,"state":"down","error":"本机视频号解析服务未运行（端口 2022）"}'
    exit 1
    ;;
  ensure)
    if port_open; then
      echo '{"ok":true,"state":"running","port":2022}'
      exit 0
    fi
    if has_unit; then
      systemctl start "$UNIT" >/dev/null 2>&1 || true
      for _ in $(seq 1 20); do
        sleep 1
        port_open && { echo '{"ok":true,"state":"running","port":2022,"action":"started"}'; exit 0; }
      done
      # systemd 起不来 → 看状态给准确原因
      unit_state=$(systemctl is-active "$UNIT" 2>/dev/null || echo unknown)
      if [[ "$unit_state" != "active" ]]; then
        printf '{"ok":false,"state":"down","error":"解析服务 systemd 单元状态 %s（端口 2022 未监听）"}\n' "$unit_state"
        exit 1
      fi
    fi
    if start_fallback; then
      echo '{"ok":true,"state":"running","port":2022,"action":"started-fallback"}'
      exit 0
    fi
    echo '{"ok":false,"state":"down","error":"解析服务启动超时（20 秒内端口 2022 未监听）"}'
    exit 1
    ;;
  *)
    echo '{"ok":false,"error":"用法：wx_service.sh [ensure|status]"}'
    exit 2
    ;;
esac

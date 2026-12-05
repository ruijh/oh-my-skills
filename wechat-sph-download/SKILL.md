---
name: wechat-sph-download
description: "下载微信视频号分享链接并把原画质 MP4 发回用户。用户发来以 https://weixin.qq.com/sph/ 开头的链接时自动触发：调 QuickDownload 下载视频，原文件直发（不压缩不切片）；失败时回报具体原因。触发词：视频号链接、视频号下载、sph 链接、下载这个视频号"
---

# 视频号链接自动下载

收到以 `https://weixin.qq.com/sph/` 开头的分享链接时，调用本机 QuickDownload
把视频抓下来，再把**原画质** MP4 发回给用户。下载失败时**必须把具体原因说清楚**，
不能只回一句「下载失败」。

## 触发条件

用户消息**以** `https://weixin.qq.com/sph/` 开头（一条消息里多条链接则逐条处理）。

## ⛔ 铁律（2026-12-05 用户明确要求，最高优先级）

**1. 不许压缩。** 不论原视频多大，一律发原文件本身 —— 不转码、不降码率、不改分辨率。
`deliver_sph.sh` 里**没有任何 ffmpeg 调用**，压缩分支已彻底删除；
传 `--compress` 会直接报错（`压缩已禁用`），不会静默改变行为。

**2. 不许切片。** 任何情况下都不自动分段、不把一条视频拆成多个文件发。
文件太大、CDN 反复 500 时，做法是：**停下来，把失败原因和文件体积告诉用户**，
问用户是否同意切片；只有用户明确同意后才能切。

**3. 附件通道修好之后，压缩和切片都不再是选项；真发不出去时用「链接兜底」。**
大文件上传失败的历史结论（">4MB 恒 500"）**已被推翻** —— 真根因是 HTTP/2 流控
（见下文「CDN 上传的两个真根因」）。所以：附件通道能发就发（10.8MB 实测可发）。

附件通道彻底失败时才发链接，两种形态，**必须如实告诉用户是哪一种**：

| 形态 | 触发 | 接收方能否打开 | 代价 |
|---|---|---|---|
| **公开链接（默认）** gofile 下载页 | 默认 | ✅ 匿名可开（真实 Chromium 验证：能列出文件、点 Download 取到字节 sha256 与本地一致） | ⚠️ **任何人拿到都能下载**，无鉴权、不可撤回、可能被缓存/索引；保留期未验证 |
| **私有链接** LightClaw | `--private` / `SPH_PRIVATE_LINK=1` | 仅本人 LightClaw 客户端（微信内置浏览器打不开） | 零公开暴露 |

两条都在发出前做预检（公开链接验页面 200、私有链接复用前验大小），**链接不可达就报失败，绝不把死链当成功**。

## ⚠️ 先判断投递通道（2026-12-04 修正）

本技能有两条完全不同的投递路径，**不能混用**：

| 当前会话通道 | 投递方式 |
|---|---|
| `lightclawbot`（Clawbot） | 原文件 → LightClaw 公网 URL → 正文放链接（target = `user:100016122689`） |
| `openclaw-weixin`（原生微信 bot） | `scripts/deliver_sph.sh`（≤4MB 走微信附件，失败或更大走链接） |

`deliver_sph.sh` / `wx_deliver_mp4_raw.mjs` / `wx_send_link.mjs` 写死了
`openclaw-weixin` 的账号目录和 `novac2c.cdn.weixin.qq.com`，**在 Clawbot 会话里
用它一定发不出去**（没有对应的 context token / 入站窗口）。Clawbot 必须走
下面的上传 + 链接路径。

## ⚠️ 原生微信：每个入站窗口只有约 3-4 次出站额度（2026-12-02 确诊）

**这一节只适用于 `openclaw-weixin` 通道；Clawbot 没有这个限制。**

微信服务端对每个原生 bot 账号的**出站次数**有窗口限制。用完就 `ret=-2 prepare failed`，
和体积、通道、限流都无关。

实测：
- 08:04 入站 → 1 次 text OK
- 21:54 入站 → 21:56 1 次 text OK
- 22:01 入站 → 22:05 连发 3 次全部拿到真实 `message_id`
- 随后连发 6+ 次 → 全部 ret=-2

**排查时自己密集发消息，会把仅有的额度耗光**，导致后续测试全部失败 ——
看起来像"服务端坏了"，其实是额度用完。

### 预热不是关键，入站窗口才是（2026-12-05 受控 A/B）

旧文档写「独立进程不先 `getUpdates` 预热就一律 `ret=-2`」。实测推翻了一半：

| 条件 | 结果 |
|---|---|
| 窗口已关闭（最近入站 23 分钟前）+ **无预热** | `ret=-2 prepare failed` |
| 窗口已关闭 + **有预热**（`get_updates_buf:""`） | 同样 `ret=-2 prepare failed`；预热本身 `ret=0 msgs=0 bufLen=0` |

→ **两臂完全一致**，预热并不能打开窗口；`ret=-2 prepare failed` 的第一解释是
「入站窗口已关闭」，不是「没预热」。预热返回空 `get_updates_buf`，未观察到它推进/重置
Gateway 游标，但也没有证据证明无害，所以**默认不预热**（`WX_WARMUP=1` 才开）。

**正确做法**：挂 watcher 监听入站信号，用户一发消息就立即投递（1 文字 + 1 文件 = 2 次，够用）。
`scripts/watch_inbound_deliver.sh` 已实现（systemd 单元 `sph-watch-deliver.service` 常驻，5s 轮询）。

## 执行流程

### 1. 下载（拿到的就是原文件）

```bash
bash scripts/sph_fetch.sh "<分享链接>" --force
```

输出统一 JSON：

```json
{"ok":true,"path":"/abs/path.mp4","title":"...","bytes":123,"taskId":"...","url":"...","original":true,"sha256":"..."}
{"ok":false,"error":"失败原因","stage":"parse|download|internal"}
```

- `original:true` + `sha256` 是**原文件指纹**，用来证明发出去的文件没被动过。
- 失败时把 `error` 的**原文**转述给用户。

### 2. 投递（按通道二选一）

#### 2A. Clawbot（`channel=lightclawbot`）——默认路径

**投递必须发生在会话内**（用 `message` 工具发）。Clawbot 出站依赖 gateway 到
LightClaw 的 WS 长连接，而这条 WS 只在**刚收到一条入站消息时**才连上；
空闲时用 CLI 发会得到 `WS not connected and apiBaseUrl not configured`。
所以：**先上传拿 URL，再在同一轮会话里用 `message` 工具把链接发出去。**

一步上传（拿 URL）：

```bash
bash scripts/deliver_sph.sh --channel lightclawbot \
  --target "user:100016122689" \
  --file "<上一步的 path>" --caption "<视频标题>"
```

输出：

```json
{"ok":true,"mode":"cloud-link","sent":1,"bytes":123,"url":"https://lightai.cloud.tencent.com/drive/preview?filePath=...","messageId":"..."}
{"ok":true,"mode":"cloud-link","sent":0,"bytes":123,"url":"...","hint":"用 message 工具发 channel=lightclawbot…"}
{"ok":false,"error":"...","stage":"upload|send"}
```

脚本会自己尝试用 CLI 发（`openclaw message send --channel lightclawbot ...`）；
返回 `sent:1` 即成功。返回 `sent:0` 说明 WS 没连上（多半是不在会话内），
改用 `message` 工具发：
- `action=send`，`channel=lightclawbot`，`accountId=100016122689`
- `target=user:100016122689`（Clawbot 通道的用户 id；用当前会话的 target 也行）
- 正文只放 `<标题>` + `<url>` 纯文本，**不要用 Markdown 链接语法**（微信侧会原样显示）

⚠️ **不要传 `media=<url>`**：框架/CLI 可能先在发送前匿名下载这个 URL，
而 LightClaw 的 `/drive/preview` 需要 `Authorization`，匿名下载会拿到
`NEED_UIN_AND_SKEY`，表现为卡住或假成功。把 URL 放在正文里，客户端会用
自己的凭据打开。也不要把本地路径直接当 `media` 发（会变成 `localfile://`
Markdown，客户端在别的机器上打不开）。

#### 2B. 原生微信（`channel=openclaw-weixin`）

```bash
bash scripts/deliver_sph.sh --channel openclaw-weixin \
  --file "<上一步的 path>" --caption "<视频标题>"
```

脚本内部自动分派（**2026-12-05 用户定的规则：≤50MB 走微信通道直接发，>50MB 改用 gofile 链接**）：

| 文件大小 | 走哪条 | 结果 |
|---|---|---|
| ≤ 4MB | 微信附件通道，6 轮 × 内部 8 次新地址 | 文件直接出现在聊天里，点开即播 |
| 4MB – 50MB | 微信附件通道，2 轮 × 内部 8 次新地址；超时按体积放大（300KB/s 兜底，封顶 600s） | 同上（**原文件直接送达**） |
| > 50MB | **跳过微信附件**，直接发 gofile 公开链接 | 收到一条带下载链接的文本；公开链接任何人可下 |
| ≤50MB 但附件彻底失败 | 默认 → **gofile 公开链接**；`--private` → LightClaw 私有链接 | 同上 |

分界是 `SPH_SKIP_FILE_ABOVE`（默认 52428800 = 50MB，含等号）。想知道会走哪条路但不想真发：
`bash scripts/deliver_sph.sh --dry-run --file <mp4>`（输出 `mode` / `attempts` / `timeoutMs` / `fallback`）。

输出统一 JSON：

```json
{"ok":true,"mode":"weixin-file","sent":1,"messageId":"...","bytes":123}
{"ok":true,"mode":"cloud-link","sent":1,"url":"...","messageId":"...","note":"微信附件通道不可用，已改为发原文件下载链接"}
{"ok":false,"error":"...","stage":"upload|send"}
```

原画质走 `scripts/wx_deliver_mp4_raw.mjs`：直接调
`uploadFileAttachmentToWeixin`（`media_type` 硬编码 FILE）+ `sendFileMessageWeixin`，
绕过插件 `sendWeixinMediaFile` 按 MIME 把 `.mp4` 路由到 VIDEO(2) 通道（本机恒 500）的分支。
- `uploadFileAttachmentToWeixin` **只读 `filePath`、完全不看 `fileName`**（见 `cdn/upload.js:37`），
  所以显示名单独传给 `sendFileMessageWeixin` 即可，**不需要为改名复制整份文件**（已去掉）。
- 说明文字**单独先发**，失败只记 `textSent:false` —— 插件的 `sendMediaItems` 是「先 TEXT 后 FILE」，
  TEXT 失败会 throw，**文件就永远发不出去**。

链接兜底走 `scripts/wx_send_link.mjs`：发一条「标题 + 原文件下载链接」的**文本**消息
（默认不预热，见上文 A/B）。

⚠️ 这个脚本**不**用插件的 `sendMessageWeixin` —— 它调 `apiPostFetch` 后**丢弃响应体**，
`ret=-2` 会被当成成功吞掉。本脚本自己拼请求并读响应体：
成功时返回 `{"message_id":"7534781..."}`，失败时返回 `{"ret":-2,...}`。
**看 `messageId` 是不是空的就知道有没有真送达**（空 = 没送达，别当成功）。

**投递失败时不许切片。** 把 `error` 和文件大小转告用户，问是否同意切片，
得到同意才切。

### 3. 回复用户

成功：简述标题 + 大小，说明已发送（原文件，未压缩）。
失败：把 `error` 原文转述。

## 环境依赖

| 组件 | 位置 | 说明 |
|------|------|------|
| QuickDownload CLI | `/root/QuickDownload/src-tauri/target/release/quickdownload` | console 构建 |
| 视频号解析服务 | `127.0.0.1:2022` | systemd 托管 `wx-video-downloader.service` |
| Clawbot 上传 | `scripts/clawbot_upload.mjs` | 原文件流式上传 LightClaw（10 分钟超时 + 3 次重试） |
| 原生微信附件投递 | `scripts/wx_deliver_mp4_raw.mjs` | 原文件本体，显示名保留 .mp4，**校验服务端 message_id** |
| 原生微信链接投递 | `scripts/wx_send_link.mjs` | 标题 + 原文件下载链接，**校验响应体 ret/message_id** |
| 公开镜像（兜底） | `scripts/public_mirror.sh` | 上传 gofile 拿**匿名可开**下载页；md5 校验 + 页面预检 + sha256 去重 |
| 自动投递 watcher | `scripts/watch_inbound_deliver.sh` | systemd 常驻，5s 轮询；动态选账号 + flock 防并发 |
| 诊断工具 | `scripts/wx_quota_probe.mjs` | 只调 getConfig/getUploadUrl（**不发消息**），判断 token/配额/窗口 |
| 回归测试 | `tests/run_tests.sh` | 37 项离线断言；`SPH_TEST_ONLINE=1` 追加下载+上传校验 |
| 历史教训 | `references/投递历史缺陷.md` | 五个投递缺陷 + 诊断方法论（排查时先读） |

解析服务掉线时：`bash scripts/wx_service.sh ensure`（幂等，会拉起 systemd 单元）。

### watcher 队列（只投递显式入队的文件）

watcher **不会**自动挑「最新下载的视频」—— 任何一条无关入站都可能把用户没要的视频发出去。
要投递就把文件写进 `cache/queue.txt`（每行 `路径|说明`，`#` 开头为注释）：

```bash
printf '%s|%s\n' "/abs/path.mp4" "视频标题" >> cache/queue.txt
```

watcher 会：动态选**刚收到入站的那个账号**（并把 `WX_ACCOUNT` 传给投递脚本）、
用 `flock` 防并发、跳过 `logs/delivered.list` 里已投递的、**一个窗口只发一个**。

### 关键环境变量

| 变量 | 默认 | 作用 |
|------|------|------|
| `SPH_WEIXIN_FILE_MAX` | 4MB | 小/大文件分档门槛（决定重试轮数） |
| `SPH_SMALL_FILE_ATTEMPTS` | 6 | ≤门槛时的附件通道重试轮数（每轮内部还有 3 次） |
| `SPH_BIG_FILE_ATTEMPTS` | 2 | >门槛时的附件通道重试轮数 |
| `SPH_SMALL_FILE_TIMEOUT_MS` | 120000 | ≤门槛时单次 CDN 上传超时 |
| `SPH_BIG_FILE_TIMEOUT_MS` | 90000 | >门槛时单次 CDN 上传超时 |
| `SPH_SKIP_FILE_ABOVE` | **50MB** | **≤50MB 一律走微信附件直接发；>50MB 改用 gofile 链接**（2026-12-05 用户定） |
| `SPH_PRIVATE_LINK` | 0 | 置 1（或 `--private`）让附件失败时改用 LightClaw 私有链接，**不公开** |
| `ATTEMPTS` / `RAW_CDN_TIMEOUT_MS` | 未设 | **显式设置时**覆盖上面的分档值（不设则不覆盖） |
| `SPH_UPLOAD_TIMEOUT_MS` | 600000 | LightClaw 单次上传超时 |
| `SPH_UPLOAD_ATTEMPTS` | 3 | LightClaw 上传重试次数 |
| `SPH_UPLOAD_TTL_MS` | 86400000 | 上传去重有效期（同一 sha256 在 TTL 内复用旧链接） |
| `SPH_UPLOAD_FORCE` | 0 | 置 1 忽略去重，强制重新上传 |
| `WX_WARMUP` | 0 | 置 1 发送前先 `getUpdates` 预热（**默认关闭**，两个投递脚本一致，见 A/B） |
| `WX_SKIP_WARMUP` | — | 已废弃：现在默认就不预热，留着只兼容旧调用方 |
| `SPH_POLL_SEC` | 5 | watcher 轮询间隔 |

---

## ⚠️ CDN 上传的两个真根因（2026-12-05 确诊，别再误判成"体积上限/限流"）

历史上一堆失败都被记成"CDN 间歇 500 / 3MB 硬上限"，实际是两件事：

**A. HTTP/2 流控掐断大 POST —— 这是 `fetch failed` 的真身**

```
TypeError: fetch failed
cause: Error Stream closed with error code NGHTTP2_ENHANCE_YOUR_CALM ERR_HTTP2_STREAM_ERROR
```

Node 内置 fetch（undici）与 `novac2c.cdn.weixin.qq.com` 协商到 HTTP/2 后，
10MB 级 POST 直接被流控层拒绝。**改用 `node:https`（ALPN 只给 http/1.1）即可**：
同一份 11.3MB 原片 6.4 秒返回 200。已内建在 `wx_deliver_mp4_raw.mjs` 的
`http1Post()`，命中的是 `cdn.weixin.qq.com` 域名的 POST —— 不要改回内置 fetch。

**B. 重试必须换新上传地址 —— 否则 3 次全白费**

插件的 `uploadBufferToCdn` 重试 3 次，**复用同一个 `upload_full_url`**。
这个 URL 一旦返回 500 就作废了，再试多少次还是 500。
实测同一 8.65MB 文件连续 4 次「重新 getUploadUrl + 上传」：500 / 200 / 500 / 200，
单次成功率约 50%，累计 8 次必成。

所以 `wx_deliver_mp4_raw.mjs` 已改为**自建上传**（`uploadOwn()`）：
每轮重新申请 filekey + 上传地址，默认 8 次。不要改回 `uploadFileAttachmentToWeixin`。

**C. 上传成功后缓存复用**

成功结果按文件 sha256 缓存在 `cache/wx_uploaded.json`（6 小时），
重发时跳过上传只发消息 —— 入站窗口只有 3-4 次出站额度，别把额度浪费在重传上。
`WX_NO_UPLOAD_CACHE=1` 可强制重传。

---

## ⚠️ 重发前先查日志，别重复投递（2026-12-05 教训）

CDN 对 >3MB 的上传是**间歇 500**，不是硬上限。每次尝试要 30–300 秒，
盲目重发会烧掉一小时并刷一堆重复消息。

**规则**：
1. 用户说「重发」前，先 `grep 'sendFileMessageWeixin: success' /tmp/openclaw/openclaw-$(date +%F).log | tail -3` 看这条是否已经发过。
2. 重试轮数由 `deliver_sph.sh` 按体积分档（≤4MB 6 轮 / >4MB 2 轮，每轮内部 3 次），
   仍失败就走**链接投递**（自动兜底），不要无限重试。
3. 输出里出现 `"needUserDecision":true` = **无法确认是否送达**，不要自动重试
   （可能已经送达，重试会重复投递），把情况告诉用户。
4. **不要用切片绕开体积问题** —— 用户明确禁止。需要切片时先问用户。

# 失败原因对照

| 现象 | 含义 | 处理 |
|------|------|------|
| `本机服务未能解析这条视频号分享链接…` | 链接失效 / 作品不可访问 / 缺 Cookie | 原文转述给用户 |
| Clawbot 一直收不到 mp4 | 误用了 `deliver_sph.sh`（它只走原生微信） | 用 `--channel lightclawbot`，或 `clawbot_upload.mjs` + `message` 工具，URL 放正文 |
| `message --media <lightclaw-url>` 卡住 | 框架匿名下载 `/drive/preview`，缺 Authorization | 不要用 `media`，把 URL 放消息正文 |
| LightClaw URL 裸 curl 返回 `NEED_UIN_AND_SKEY` | 下载 URL 需要鉴权，不是上传失败 | Clawbot 客户端自带凭据可打开；**原生微信内置浏览器打不开**，别声称已送达原视频 |
| gofile 链接在微信里打不开 | 微信内置浏览器可能拦截第三方网盘域名（**未验证**） | 让用户在系统浏览器/LightClaw 打开；或改用 `--private` |
| `gofile 上传失败` / `下载页匿名访问失败` | 上传或预检没过 | 不发死链；改用 `--private` 私有链接 |
| `不是视频号分享链接（应以 https://weixin.qq.com/sph/ 开头）` | 前缀不匹配 | 检查链接 |
| `getUploadUrl ret=-2` | **漏了 filekey**（不是限流） | 补 `filekey` |
| `sendmessage rejected: ret=-2 errmsg=prepare failed` | **入站窗口已关闭**（最常见；预热与否都一样，2026-12-05 A/B 实测） | 等用户再发一条消息，或用 watcher 自动投递；不要盲目重试 |
| `CDN status 500`（同一 filekey 连挂） | 该上传地址已作废，重试无用 | **重新 getUploadUrl**（脚本已自动，8 次） |
| `fetch failed` + `NGHTTP2_ENHANCE_YOUR_CALM` | HTTP/2 流控拒绝大 POST | 走 `http1Post()`，不要用内置 fetch |
| `CDN status 500` / `x-error-code: -5104001` | 间歇性，单次约 50% 成功率 | 换新地址重试 |
| `CDN 上传超时（120000ms）` | 插件无超时保护，卡住了 | 调大 `WX_CDN_TIMEOUT_MS` |
| `CDN upload server error: status 500`（`message` 工具） | 用了 message 工具发文件（走 MIME 路由） | 改用 `deliver_sph.sh` |
| `node: command not found` | systemd 下 PATH 不含 nvm | 用 node 绝对路径 |
| `SyntaxError: Unexpected string` | 发送脚本被 node 执行但其实是 shell 脚本 | 检查脚本路径 |
| `sendMessageWeixin: contextToken missing` | 没带 context_token | 带 `opts.contextToken` |

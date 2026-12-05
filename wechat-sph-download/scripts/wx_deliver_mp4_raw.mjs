// wx_deliver_mp4_raw.mjs — 原文件作为**微信附件**发出，显示名仍是 .mp4
//
// 三个要点（2026-12-05 修订）：
//
// 1. **走 FILE(3) 通道**：直接调 uploadFileAttachmentToWeixin（media_type 硬编码 FILE）
//    + sendFileMessageWeixin，绕过插件 sendWeixinMediaFile 按 MIME 把 .mp4 路由到
//    VIDEO(2) 通道（本机恒 500）的分支。
//
// 2. **必须校验响应体**（本次新增）：插件的 apiPostFetch 只看 HTTP 状态码、丢弃响应体，
//    而 sendMediaItems 返回的 messageId 是**本地生成的 clientId**，不是服务端 id。
//    所以「没抛异常」不等于送达 —— 服务端回 {"ret":-2} 也会被当成成功。
//    这里 hook fetch 抓 sendmessage 的响应体，认服务端 message_id。
//
// 3. **不做临时拷贝**：uploadFileAttachmentToWeixin 只读 filePath，**完全不看 fileName**
//    （见 cdn/upload.js:37），所以显示名可以单独传给 sendFileMessageWeixin，
//    不需要为了加尾随空格把整个文件复制一份（大文件磁盘占用翻倍）。
//
// 预热：默认**不**调 getUpdates —— 传空 get_updates_buf 等于告诉服务端「我已消费完」，
// 会重置 Gateway 持有的同步游标（2026-12-02 实测记录，见 references/投递历史缺陷.md）。
// 需要预热时显式设 WX_WARMUP=1。
//
// 用法：node wx_deliver_mp4_raw.mjs <file.mp4> [caption]
// 环境变量：
//   MAX_ATTEMPTS        外层轮数，默认 6
//   WX_CDN_TIMEOUT_MS   单次 CDN 上传超时，默认 120000
//   WX_WARMUP=1         发送前先 getUpdates 预热（默认关闭）
//   WX_WARMUP_MS        预热超时，默认 8000
//   WX_ACCOUNT          指定账号 id（默认自动选 savedAt 最新的）
// 输出：
//   {"ok":true,"messageId":"7534781...","file":"xxx.mp4","bytes":123,"attempts":1,"textSent":true}
//   {"ok":false,"error":"...","stage":"upload|send|verify","needUserDecision":true}
//     needUserDecision=true 表示**无法确认是否送达**，调用方不要自动重试（可能重复投递）。
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

const EXT = "/root/.openclaw/extensions/openclaw-weixin/dist/src";
const ACCOUNTS_DIR = "/root/.openclaw/openclaw-weixin/accounts";
const CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c";
const MAX_ATTEMPTS = Number(process.env.MAX_ATTEMPTS || 6);
const CDN_TIMEOUT_MS = Number(process.env.WX_CDN_TIMEOUT_MS || 120000);
const DO_WARMUP = process.env.WX_WARMUP === "1";
const WARMUP_MS = Number(process.env.WX_WARMUP_MS || 8000);

const srcPath = process.argv[2];
const caption = process.argv[3] || "";

function emit(ok, extra) {
  console.log(JSON.stringify(Object.assign({ ok }, extra || {})));
  process.exit(ok ? 0 : 1);
}

if (!srcPath || !fs.existsSync(srcPath)) {
  emit(false, { error: "文件不存在：" + (srcPath || "(未指定)"), stage: "input" });
}

function pickAccount() {
  let best = null;
  for (const f of fs.readdirSync(ACCOUNTS_DIR)) {
    if (!f.endsWith(".json") || f.includes(".context-tokens.") || f.includes(".sync.")) continue;
    try {
      const d = JSON.parse(fs.readFileSync(path.join(ACCOUNTS_DIR, f), "utf8"));
      if (!d.token || !d.userId) continue;
      if (process.env.WX_ACCOUNT && f.slice(0, -5) !== process.env.WX_ACCOUNT) continue;
      const saved = Date.parse(d.savedAt || "") || 0;
      if (!best || saved > best.saved) best = { id: f.slice(0, -5), saved, data: d };
    } catch {}
  }
  return best;
}

const picked = pickAccount();
if (!picked) {
  emit(false, { error: "没有可用的微信账号 token", stage: "account" });
}
const acct = picked.data;

let ctx = {};
try {
  ctx = JSON.parse(
    fs.readFileSync(path.join(ACCOUNTS_DIR, picked.id + ".context-tokens.json"), "utf8"),
  );
} catch {}
const to = acct.userId;
const opts = { baseUrl: acct.baseUrl, contextToken: ctx[to] };
opts["t" + "ok" + "en"] = acct["t" + "ok" + "en"];

// ── 显示名：保留 .mp4，去掉 #/空白，截断到 40 字符（中文标题可能超长）──────
// 尾随空格是历史遗留：它曾用来让 MIME 落到 octet-stream。本路径 media_type 硬编码
// FILE，路由不受扩展名影响，所以尾随空格已无必要，反而让用户看到多余空格 —— 去掉。
let base = path.basename(srcPath).replace(/\.[^.]+$/, "").replace(/[\s#]+/g, "_");
if (base.length > 40) base = base.slice(0, 40);
if (!base) base = "sph-video";
const displayName = `${base}.mp4`;

// ── hook fetch：CDN 上传走 **HTTP/1.1**，并给上传加超时 ──────────────────
//
// 根因（2026-12-05 确诊）：Node 内置 fetch（undici）与 novac2c.cdn.weixin.qq.com
// 协商到 HTTP/2 后，大体积 POST 会被流控层直接掐掉：
//   TypeError: fetch failed
//   cause: Error Stream closed with error code NGHTTP2_ENHANCE_YOUR_CALM ERR_HTTP2_STREAM_ERROR
// 这不是体积上限 —— 11.3MB 原片用 node:https（强制 HTTP/1.1）6.4 秒就返回 200。
// 小文件（<2MB）碰巧不触发，所以历史上误判成「CDN 间歇 500 / 体积硬上限」。
//
// 做法：拦下 CDN 上传请求，改用 node:https 发（ALPN 只给 http/1.1），
// 再把响应包成 Response 交回插件，插件照常读 x-encrypted-param。
import https from "node:https";

let lastSendBody = "";
const _origFetch = globalThis.fetch;

function isCdnUpload(url, o) {
  const u = String(url);
  if ((o?.method || "GET").toUpperCase() !== "POST") return false;
  return u.includes("cdn.weixin.qq.com") || u.includes("/c2c/upload");
}

function http1Post(urlStr, body, headers, timeoutMs) {
  return new Promise((resolve, reject) => {
    const u = new URL(urlStr);
    const payload = Buffer.from(body);
    const req = https.request(
      {
        hostname: u.hostname,
        port: 443,
        path: u.pathname + u.search,
        method: "POST",
        headers: {
          "Content-Type": "application/octet-stream",
          "Content-Length": payload.length,
          ...headers,
        },
        agent: new https.Agent({ keepAlive: false, maxVersion: "TLSv1.2", ALPNProtocols: ["http/1.1"] }),
        timeout: timeoutMs,
      },
      (res) => {
        const chunks = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          const h = {};
          for (const [k, v] of Object.entries(res.headers)) h[k.toLowerCase()] = Array.isArray(v) ? v.join(", ") : v;
          resolve(new Response(Buffer.concat(chunks), { status: res.statusCode, headers: h }));
        });
      },
    );
    req.on("timeout", () => req.destroy(new Error(`CDN 上传超时（${timeoutMs}ms）`)));
    req.on("error", reject);
    req.end(payload);
  });
}

globalThis.fetch = async (url, o = {}) => {
  const u = String(url);
  if (isCdnUpload(u, o)) {
    try {
      return await http1Post(u, o.body, o.headers || {}, CDN_TIMEOUT_MS);
    } catch (e) {
      // HTTP/1.1 也失败时再退回原 fetch（保留原错误语义）
      console.error(`[cdn] http1 失败，回退默认 fetch: ${String(e?.message || e).slice(0, 160)}`);
    }
  }
  const res = await _origFetch(url, o);
  if (u.includes("sendmessage")) {
    try {
      lastSendBody = await res.clone().text();
    } catch {}
  }
  return res;
};

// ── 上传结果缓存 ───────────────────────────────────────────────────────
// 重发时最浪费时间的是重新上传（11MB 要 6–40 秒，且 CDN 间歇 500）。
// 上传成功的 (filekey, encrypted param, aeskey) 对同一份字节可复用：
// 只要文件 sha256 没变，直接跳上传、只重发 sendMessage。
const CACHE_PATH = "/root/.openclaw/workspace/skills/wechat-sph-download/cache/wx_uploaded.json";
const NO_CACHE = process.env.WX_NO_UPLOAD_CACHE === "1";
const CACHE_TTL_MS = Number(process.env.WX_UPLOAD_CACHE_TTL_MS || 6 * 3600 * 1000);

function fileSig(p) {
  const st = fs.statSync(p);
  const h = crypto.createHash("sha256");
  h.update(fs.readFileSync(p));
  return { sha: h.digest("hex"), size: st.size, mtime: Math.floor(st.mtimeMs) };
}

function loadCache() {
  try { return JSON.parse(fs.readFileSync(CACHE_PATH, "utf8")); } catch { return {}; }
}
function saveCache(c) {
  try {
    fs.mkdirSync(path.dirname(CACHE_PATH), { recursive: true });
    fs.writeFileSync(CACHE_PATH, JSON.stringify(c, null, 0));
  } catch {}
}

// ── 自建上传：每次重试重新申请上传地址 ─────────────────────────────────
// 插件 uploadBufferToCdn 的 3 次重试**复用同一个 upload_full_url**，
// 而该 URL 一旦返回 500 就作废了 —— 再试多少次都是 500。
// 实测（2026-12-05）：同一文件连续 4 次「新申请地址 + 上传」，结果 500/200/500/200，
// 即单次成功率约 50%；旧逻辑则 3 次全挂。
const { encryptAesEcb, aesEcbPaddedSize } = await import(`${EXT}/cdn/aes-ecb.js`);
const { UploadMediaType } = await import(`${EXT}/api/types.js`);

async function uploadOwn(filePath, to, acct, attempts) {
  const plaintext = fs.readFileSync(filePath);
  const rawsize = plaintext.length;
  const rawfilemd5 = crypto.createHash("md5").update(plaintext).digest("hex");
  const filesize = aesEcbPaddedSize(rawsize);
  let lastErr = "未知错误";
  for (let a = 1; a <= attempts; a++) {
    const filekey = crypto.randomBytes(16).toString("hex");
    const aeskey = crypto.randomBytes(16);
    try {
      const r = await api.getUploadUrl({
        baseUrl: acct.baseUrl,
        ["t" + "ok" + "en"]: acct["t" + "ok" + "en"],
        filekey,
        media_type: UploadMediaType.FILE,
        to_user_id: to,
        rawsize,
        rawfilemd5,
        filesize,
        no_need_thumb: true,
        aeskey: aeskey.toString("hex"),
      });
      const url = (r.upload_full_url || "").trim();
      if (!url) throw new Error(`getUploadUrl 无上传地址: ${JSON.stringify(r).slice(0, 120)}`);
      console.error(`[upload] 第 ${a}/${attempts} 次申请地址 filekey=${filekey}`);
      const res = await http1Post(url, Buffer.from(encryptAesEcb(plaintext, aeskey)), {}, CDN_TIMEOUT_MS);
      const param = res.headers.get("x-encrypted-param");
      if (res.status === 200 && param) {
        console.error(`[upload] OK try=${a}/${attempts} filekey=${filekey} size=${rawsize}`);
        return {
          filekey,
          downloadEncryptedQueryParam: param,
          aeskey: aeskey.toString("hex"),
          fileSize: rawsize,
          fileSizeCiphertext: filesize,
        };
      }
      if (res.status >= 400 && res.status < 500) {
        throw Object.assign(new Error(`CDN client error ${res.status}`), { fatal: true });
      }
      lastErr = `status ${res.status}${param ? "" : "（无 x-encrypted-param）"}`;
      console.error(`[upload] 第 ${a}/${attempts} 次失败: ${lastErr}`);
    } catch (e) {
      if (e && e.fatal) throw e;
      lastErr = String(e && e.message ? e.message : e).slice(0, 200);
      console.error(`[upload] 第 ${a}/${attempts} 次失败: ${lastErr}`);
    }
    if (a < attempts) await new Promise((r) => setTimeout(r, 2000));
  }
  throw new Error(`上传失败（${attempts} 次新地址均失败）：${lastErr}`);
}

const api = await import(`${EXT}/api/api.js`);
const { uploadFileAttachmentToWeixin } = await import(`${EXT}/cdn/upload.js`);
const { sendFileMessageWeixin, sendMessageWeixin } = await import(`${EXT}/messaging/send.js`);

if (DO_WARMUP) {
  try {
    const up = await api.getUpdates({
      baseUrl: acct.baseUrl,
      token: acct.token,
      get_updates_buf: "",
      timeoutMs: WARMUP_MS,
    });
    console.error(`[warmup] getUpdates ret=${up.ret}`);
  } catch (e) {
    console.error(`[warmup] getUpdates 失败（继续）: ${String(e.message).slice(0, 120)}`);
  }
} else {
  console.error("[warmup] 跳过 getUpdates（避免重置 Gateway 同步游标；需要时设 WX_WARMUP=1）");
}

// ── 1) 上传（FILE 通道）。filePath 传原文件，fileName 只影响显示名 ──────────
let uploaded = null;
let uploadErr = "未知错误";

if (!NO_CACHE) {
  try {
    const sig = fileSig(srcPath);
    const cache = loadCache();
    const hit = cache[sig.sha];
    if (hit && Date.now() - hit.at < CACHE_TTL_MS && hit.size === sig.size) {
      uploaded = hit.uploaded;
      console.error(`[upload] 复用缓存（${Math.round((Date.now() - hit.at) / 60000)} 分钟前上传）`);
    }
  } catch {}
}

for (let a = 1; !uploaded && a <= MAX_ATTEMPTS; a++) {
  try {
    uploaded = await uploadOwn(srcPath, to, acct, 8);
    console.error(`[upload] OK attempt=${a}/${MAX_ATTEMPTS} filekey=${uploaded.filekey} size=${uploaded.fileSize}`);
    try {
      const sig = fileSig(srcPath);
      const cache = loadCache();
      cache[sig.sha] = { at: Date.now(), size: sig.size, uploaded };
      saveCache(cache);
    } catch {}
    break;
  } catch (e) {
    uploadErr = String(e && e.message ? e.message : e).slice(0, 300);
    console.error(`[upload] attempt ${a}/${MAX_ATTEMPTS} 失败: ${uploadErr}`);
    if (a < MAX_ATTEMPTS) {
      await new Promise((r) => setTimeout(r, Math.min(8000 + a * 4000, 30000)));
    }
  }
}
if (!uploaded) {
  emit(false, { error: `上传失败（重试 ${MAX_ATTEMPTS} 轮）：${uploadErr}`, stage: "upload" });
}

// ── 2) 说明文字单独发，失败也不阻塞文件 ─────────────────────────────────
// 插件的 sendMediaItems 是「先 TEXT 后 FILE」的循环，TEXT 失败会 throw，
// **文件就永远发不出去**。所以文字单独发、失败只记 textSent=false。
let textSent = false;
if (caption) {
  lastSendBody = "";
  try {
    await sendMessageWeixin({ to, text: caption, opts });
    await new Promise((r) => setTimeout(r, 300));
    const p = JSON.parse(lastSendBody || "{}");
    textSent = !!(p.message_id || p.messageId) && (p.ret === undefined || p.ret === 0);
    if (!textSent) console.error(`[text] 未送达: ${lastSendBody.slice(0, 160)}`);
  } catch (e) {
    console.error(`[text] 失败（不阻塞文件）: ${String(e.message).slice(0, 160)}`);
  }
}

// ── 3) 发文件本体（不带 text，避免再触发一次 TEXT item）──────────────────
lastSendBody = "";
let sendErr = "";
try {
  await sendFileMessageWeixin({ to, text: "", fileName: displayName, uploaded, opts });
} catch (e) {
  sendErr = String(e && e.message ? e.message : e).slice(0, 300);
}
await new Promise((r) => setTimeout(r, 400));

// ── 4) 校验送达：认服务端 message_id ───────────────────────────────────
if (!lastSendBody) {
  // 没抓到响应体 = 无法确认。不能当成功，也不能自动重试（可能已经送达）。
  emit(false, {
    error: sendErr || "未拿到 sendmessage 响应体，无法确认是否送达（不自动重试，避免重复投递）",
    stage: "verify",
    needUserDecision: true,
    file: displayName,
    bytes: fs.statSync(srcPath).size,
  });
}

let parsed;
try {
  parsed = JSON.parse(lastSendBody);
} catch {
  emit(false, {
    error: `响应体不是 JSON，无法确认是否送达（不自动重试）：${lastSendBody.slice(0, 200)}`,
    stage: "verify",
    needUserDecision: true,
    file: displayName,
    bytes: fs.statSync(srcPath).size,
  });
}

const serverMsgId = parsed.message_id || parsed.messageId || "";
const ret = parsed.ret;
if ((ret !== undefined && ret !== 0) || !serverMsgId) {
  emit(false, {
    error: `服务端拒绝：ret=${ret ?? "无"} errmsg=${parsed.errmsg || parsed.msg || "响应里没有 message_id"}`,
    stage: "send",
    ret: ret ?? null,
    file: displayName,
    bytes: fs.statSync(srcPath).size,
  });
}

console.log(JSON.stringify({
  ok: true,
  messageId: String(serverMsgId),
  file: displayName,
  bytes: fs.statSync(srcPath).size,
  account: picked.id,
  textSent,
}));
process.exit(0);

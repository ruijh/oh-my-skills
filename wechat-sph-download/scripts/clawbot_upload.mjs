// clawbot_upload.mjs — 把本地文件**原样**上传到 LightClaw，拿下载 URL。
//
// 铁律（2026-12-05 用户要求）：**绝不压缩、绝不转码、绝不裁画质**。
// 上传的就是本地那个 mp4 的原始字节（云端 SHA256 与本地逐字节一致，已验证）。
//
// 为什么不直接用扩展的 uploadFileToServer：
//   1) 它把整个文件 readFileSync 进内存（大文件很伤内存）；
//   2) UPLOAD_TIMEOUT 写死 120s，大文件 / 慢上行会直接超时；
//   3) 没有重试，一次网络抖动就失败。
// 这里自己发 POST：用 fs.openAsBlob 从磁盘流式读取，超时和重试都可控。
//
// 去重（2026-12-05 新增）：
//   LightClaw **没有删除接口**（扩展里只有 /drive/save 与 /drive/preview），
//   而以前每次上传都用 `${Date.now()}/${fileName}` 新建一份 → 重复运行会无限堆积。
//   现在按文件 sha256 记账（cache/uploaded.json）：同一文件在 TTL 内直接复用旧 URL，
//   复用前用一次**带鉴权的 HEAD** 确认云端文件还在且大小一致，不一致就重新上传。
//   云端历史副本仍需在 LightClaw 网盘里手动清理（API 做不到）。
//
// ⚠️ 拿到的 URL 需要鉴权：匿名 GET 返回 193 字节 NEED_UIN_AND_SKEY。
//    只有带 LightClaw 凭据的客户端（Clawbot）能打开；微信内置浏览器多半打不开。
//
// 用法：node clawbot_upload.mjs <abs.mp4> [ascii-file-name.mp4]
// 环境变量：
//   LIGHTCLAW_API_KEY      直接给 apiKey（不读 openclaw.json）
//   SPH_UPLOAD_TIMEOUT_MS  单次上传超时，默认 600000（10 分钟）
//   SPH_UPLOAD_ATTEMPTS    尝试次数，默认 3
//   SPH_UPLOAD_TTL_MS      去重有效期，默认 86400000（24h）
//   SPH_UPLOAD_FORCE=1     忽略去重，强制重新上传
// 输出（stdout，永远是 JSON）：
//   {"ok":true,"url":"https://.../drive/preview?filePath=...","fileName":"sph-video.mp4","bytes":123,"reused":false}
//   {"ok":false,"error":"...","stage":"config|input|upload"}
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

const EXT = "/root/.openclaw/extensions/lightclawbot/dist/src";
const CONFIG_PATH = "/root/.openclaw/openclaw.json";
const ACCOUNT_ID = "100016122689";
const LEDGER = "/root/.openclaw/workspace/skills/wechat-sph-download/cache/uploaded.json";
const API_PATH_UPLOAD = "/drive/save";
const API_PATH_DOWNLOAD = "/drive/preview";
const TIMEOUT_MS = Number(process.env.SPH_UPLOAD_TIMEOUT_MS || 600000);
const ATTEMPTS = Number(process.env.SPH_UPLOAD_ATTEMPTS || 3);
const TTL_MS = Number(process.env.SPH_UPLOAD_TTL_MS || 86400000);
const FORCE = process.env.SPH_UPLOAD_FORCE === "1";
const LEDGER_KEEP_MS = TTL_MS * 7; // 记账条目保留 7 个 TTL，避免文件无限增长

function emit(ok, extra) {
  console.log(JSON.stringify(Object.assign({ ok }, extra || {})));
  process.exit(ok ? 0 : 1);
}

const srcPath = process.argv[2];
const requestedName = process.argv[3] || "sph-video.mp4";

if (!srcPath || !fs.existsSync(srcPath)) {
  emit(false, { error: "文件不存在：" + (srcPath || "(未指定)"), stage: "input" });
}
if (!fs.statSync(srcPath).isFile()) {
  emit(false, { error: "不是普通文件：" + srcPath, stage: "input" });
}

// 只允许 ASCII 文件名：下载 URL 是 /drive/preview?filePath=xxx，
// 中文/空格会让 URL 难处理（用户点开时容易丢参数）。
const fileName = requestedName.replace(/[^\x20-\x7E]/g, "_").replace(/[^\w.\-]+/g, "_");
if (!path.extname(fileName)) {
  emit(false, { error: "文件名需要扩展名：" + fileName, stage: "input" });
}

let apiKey = process.env.LIGHTCLAW_API_KEY || "";
let cfg = null;
try {
  cfg = JSON.parse(fs.readFileSync(CONFIG_PATH, "utf8"));
} catch {
  cfg = null;
}
if (!apiKey) {
  apiKey = cfg?.channels?.lightclawbot?.accounts?.[ACCOUNT_ID]?.apiKey || "";
}
if (!apiKey) {
  emit(false, { error: "没有找到 lightclawbot 账号 " + ACCOUNT_ID + " 的 apiKey", stage: "config" });
}

// 站点地址跟随扩展的持久化配置（channels.lightclawbot.site），别写死域名。
let BASE = "https://lightai.cloud.tencent.com";
try {
  const ext = await import(`${EXT}/config.js`);
  if (typeof ext.configureSiteUrls === "function") ext.configureSiteUrls(cfg);
  if (ext.SERVER_UPLOAD_BASE_URL) BASE = ext.SERVER_UPLOAD_BASE_URL;
} catch (e) {
  console.error("[warn] 读取扩展站点配置失败，用默认域名：" + String(e.message).slice(0, 120));
}

const { buildAuthHeaders } = await import(`${EXT}/utils/index.js`);
const headers = buildAuthHeaders(apiKey);

const bytes = fs.statSync(srcPath).size;

// ── sha256：去重键，也是「发出去的是原文件」的证据 ───────────────────────
const sha256 = await new Promise((resolve, reject) => {
  const h = crypto.createHash("sha256");
  const s = fs.createReadStream(srcPath);
  s.on("data", (c) => h.update(c));
  s.on("end", () => resolve(h.digest("hex")));
  s.on("error", reject);
});

// ── 记账：读 / 写 / 清理 ────────────────────────────────────────────────
function readLedger() {
  try {
    const d = JSON.parse(fs.readFileSync(LEDGER, "utf8"));
    return d && typeof d === "object" && !Array.isArray(d) ? d : {};
  } catch {
    return {};
  }
}
function writeLedger(ledger) {
  try {
    fs.mkdirSync(path.dirname(LEDGER), { recursive: true });
    const now = Date.now();
    for (const [k, v] of Object.entries(ledger)) {
      if (!v || typeof v.uploadedAt !== "number" || now - v.uploadedAt > LEDGER_KEEP_MS) {
        delete ledger[k];
      }
    }
    fs.writeFileSync(LEDGER, JSON.stringify(ledger, null, 1));
  } catch (e) {
    console.error("[warn] 写记账文件失败（不影响本次上传）: " + String(e.message).slice(0, 120));
  }
}

// 用带鉴权的 HEAD 确认云端文件还在且大小一致（HEAD 支持且廉价；Range 不生效）。
async function cloudStillHas(url, expectBytes) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 20000);
  try {
    const res = await fetch(url, { method: "HEAD", headers, signal: ctrl.signal });
    if (!res.ok) return false;
    const len = Number(res.headers.get("content-length") || -1);
    return len === expectBytes;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

// ── 去重命中就复用，不重复上传 ─────────────────────────────────────────
const ledger = readLedger();
const hit = ledger[sha256];
if (!FORCE && hit && hit.url && hit.bytes === bytes && Date.now() - hit.uploadedAt < TTL_MS) {
  if (await cloudStillHas(hit.url, bytes)) {
    console.error(`[dedup] 命中 sha256=${sha256.slice(0, 12)} → 复用 ${hit.filePath}（${Math.round((Date.now() - hit.uploadedAt) / 60000)} 分钟前上传）`);
    emit(true, {
      url: hit.url,
      filePath: hit.filePath,
      fileName,
      bytes,
      sha256,
      reused: true,
      uploadedAt: hit.uploadedAt,
    });
  }
  console.error("[dedup] 记账里的链接已失效，重新上传");
}

// 时间戳目录 + 原始文件名 —— 天然唯一，且不同任务不会互相覆盖。
const filePath = `${Date.now()}/${fileName}`;
const mime = fileName.toLowerCase().endsWith(".mp4") ? "video/mp4" : "application/octet-stream";

async function makeFormData() {
  // openAsBlob：Blob 直接引用磁盘文件，undici 发送时才流式读，不占内存。
  // 注意：它是 **async** 的（返回 Promise），必须 await。
  const blob = fs.openAsBlob
    ? await fs.openAsBlob(srcPath, { type: mime })
    : new Blob([fs.readFileSync(srcPath)], { type: mime });
  const formData = new FormData();
  formData.append("file", blob, fileName);
  formData.append("filePath", filePath);
  return formData;
}

let lastErr = "未知错误";
for (let attempt = 1; attempt <= ATTEMPTS; attempt++) {
  const t0 = Date.now();
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), TIMEOUT_MS);
  try {
    const res = await fetch(`${BASE}${API_PATH_UPLOAD}`, {
      method: "POST",
      body: await makeFormData(),
      headers,
      signal: ctrl.signal,
    });
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      throw new Error(`上传失败 HTTP ${res.status}: ${text.slice(0, 200)}`);
    }
    const result = await res.json();
    if (result?.code !== 0 || !result?.data?.uploaded) {
      throw new Error(`上传未生效: ${JSON.stringify(result?.data ?? result).slice(0, 200)}`);
    }
    const url = `${BASE}${API_PATH_DOWNLOAD}?filePath=${filePath}`;
    console.error(
      `[upload] OK attempt=${attempt}/${ATTEMPTS} bytes=${bytes} ${((Date.now() - t0) / 1000).toFixed(1)}s`,
    );
    ledger[sha256] = { url, filePath, bytes, uploadedAt: Date.now() };
    writeLedger(ledger);
    emit(true, { url, filePath, fileName, bytes, sha256, reused: false, attempts: attempt });
  } catch (e) {
    lastErr = e && e.name === "AbortError"
      ? `上传超时（${TIMEOUT_MS}ms）`
      : String(e && e.message ? e.message : e).slice(0, 300);
    console.error(`[upload] attempt ${attempt}/${ATTEMPTS} 失败: ${lastErr}`);
    if (attempt < ATTEMPTS) {
      await new Promise((r) => setTimeout(r, 2000 * attempt));
    }
  } finally {
    clearTimeout(timer);
  }
}

emit(false, { error: lastErr, stage: "upload" });

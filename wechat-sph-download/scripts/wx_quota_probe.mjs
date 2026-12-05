// ─────────────────────────────────────────────────────────────────────────────
// wx_quota_probe.mjs — 探测微信账号的发送配额是否恢复。
//
// 用法：node wx_quota_probe.mjs
// 输出：
//   {"ok":true,"ret":0,"state":"ready"}                 → 配额正常，可以投递
//   {"ok":false,"ret":-2,"state":"limited"}              → 账号级发送配额被限，等恢复
//   {"ok":false,"ret":-14,"state":"expired"}             → token 过期，需重新扫码
//
// 判据（2026-12-02 确诊）：
//   getConfig ret=0 但 getUploadUrl ret=-2 → 账号级发送配额被限（投递太频繁触发）
//   getConfig ret=-14 → token 过期
//   getUploadUrl 正常但 sendMessage ret=-2 → 会话层被拒（对端无活跃窗口）
//
// 注意：只调 getUploadUrl（申请上传地址但不真的上传），判断准确且开销极小。
// 但也别高频调用 —— 高频探测本身会加重限流。15 分钟一次足够。
//
// ⚠️ getUploadUrl **必须带 filekey**（16 字节 hex）。漏掉它服务端一律回 ret=-2，
// 看起来像「账号被限流」，其实是请求不完整 —— 2026-12-02 误判 7 小时的根因。
import fs from "node:fs";
import crypto from "node:crypto";

const EXT = "/root/.openclaw/extensions/openclaw-weixin/dist/src";
const ACCT_DIR = "/root/.openclaw/openclaw-weixin/accounts";

function emit(ok, extra) {
  const out = Object.assign({ ok: ok }, extra || {});
  console.log(JSON.stringify(out));
  process.exit(ok ? 0 : 1);
}

// 选 token 最新的账号（账号会轮换）
function pickAccount() {
  const files = fs.readdirSync(ACCT_DIR).filter(function (f) {
    return f.endsWith(".json") && !f.includes(".context-tokens.") && !f.includes(".sync.");
  });
  let best = null;
  for (const f of files) {
    try {
      const d = JSON.parse(fs.readFileSync(ACCT_DIR + "/" + f, "utf8"));
      if (!d.token) continue;
      const saved = Date.parse(d.savedAt || "") || 0;
      if (!best || saved > best.saved) best = { id: f.slice(0, -5), saved: saved, data: d };
    } catch (e) {}
  }
  return best;
}

const picked = pickAccount();
if (!picked) emit(false, { ret: null, state: "no-account", error: "没有可用的微信账号 token" });
const acct = picked.data;

const api = await import(EXT + "/api/api.js");
const aesmod = await import(EXT + "/cdn/aes-ecb.js");

// 1) token 有效性
try {
  const cfg = await api.getConfig({ baseUrl: acct.baseUrl, token: acct.token, ilinkUserId: acct.userId, timeoutMs: 15000 });
  if (cfg.ret === -14) emit(false, { ret: -14, state: "expired", error: "微信账号 token 已过期，需重新扫码登录" });
  if (cfg.ret !== 0) emit(false, { ret: cfg.ret, state: "unknown", error: "getConfig ret=" + cfg.ret + " " + (cfg.errmsg || "") });
} catch (e) {
  emit(false, { ret: null, state: "network", error: "getConfig 请求失败：" + String(e.message) });
}

// 2) 发送配额（只申请上传地址，不真的上传）
try {
  const raw = Buffer.alloc(1000);
  const r = await api.getUploadUrl({
    baseUrl: acct.baseUrl,
    token: acct.token,
    filekey: crypto.randomBytes(16).toString("hex"), // 必须！漏了服务端一律回 ret=-2
    media_type: 3,
    to_user_id: acct.userId,
    rawsize: raw.length,
    rawfilemd5: crypto.createHash("md5").update(raw).digest("hex"),
    filesize: aesmod.aesEcbPaddedSize(raw.length),
    no_need_thumb: true,
    aeskey: crypto.randomBytes(16).toString("hex"),
    timeoutMs: 15000,
  });
  if (r.ret === -2) emit(false, { ret: -2, state: "limited", error: "微信账号发送配额被限（投递过于频繁触发），需静默等待恢复" });
  if (r.ret !== undefined && r.ret !== 0) emit(false, { ret: r.ret, state: "unknown", error: "getUploadUrl ret=" + r.ret + " " + (r.errmsg || "") });
  if (!r.upload_full_url && !r.upload_param) emit(false, { ret: r.ret ?? null, state: "unknown", error: "getUploadUrl 未返回上传地址" });
  emit(true, { ret: r.ret ?? 0, state: "ready", account: picked.id });
} catch (e) {
  emit(false, { ret: null, state: "network", error: "getUploadUrl 请求失败：" + String(e.message) });
}

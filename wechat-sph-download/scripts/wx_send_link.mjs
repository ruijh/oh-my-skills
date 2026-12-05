// wx_send_link.mjs — 原生微信通道：把「标题 + 原画质文件下载链接」作为**一条文本**发出去。
//
// 为什么需要它（2026-12-05）：
//   微信自己的 CDN 对单个附件有体积门槛/间歇限流 —— 实测 ≤4MB 稳定，
//   7MB+ 时常 500、连接被断。但用户要的是**原画质、不许压缩**。
//   所以大文件不能走微信附件通道，改成：把原文件（一个字节都没动）传到 LightClaw，
//   再把下载链接发过去。用户点链接下载到的就是原文件本体。
//
// 与 wx_deliver_mp4_raw.mjs 的区别：那个发的是**微信附件**（≤4MB 时用，文件直接出现在聊天里）；
//   这个发的是**一条带链接的文本**（大文件时用）。
//
// ⚠️ 这里**不**用插件的 sendMessageWeixin：它调用 apiPostFetch 后**丢弃响应体**，
//   只看 HTTP 状态码 —— `ret=-2 prepare failed` 会被当成成功吞掉。
//   本脚本自己拼请求、直接读 `ret`，符合技能里的「送达要两层证据」。
//
// 用法：node wx_send_link.mjs <url> "<正文>" [accountId]
// 环境变量：
//   WX_WARMUP=1        发送前先 getUpdates 预热（**默认关闭**，见下）
//   WX_WARMUP_MS       预热超时，默认 8000
//   WX_SKIP_WARMUP     已废弃：现在默认就不预热，留着只是兼容旧调用方
// 输出：{"ok":true,"messageId":"...","ret":0} / {"ok":false,"error":"...","stage":"send"}
//
// 预热为什么默认关闭（2026-12-05 受控 A/B）：
//   入站窗口已关闭时，**预热与否都同样 ret=-2 prepare failed** —— 预热打不开窗口。
//   预热本身返回 ret=0 / msgs=0 / bufLen=0，没观察到它推进 Gateway 游标，
//   但也没有证据证明无害（传空 get_updates_buf 理论上会重置游标），所以默认不做。
import fs from "node:fs";
import path from "node:path";

const EXT = "/root/.openclaw/extensions/openclaw-weixin/dist/src";
const ACCOUNTS_DIR = "/root/.openclaw/openclaw-weixin/accounts";
const WARMUP_MS = Number(process.env.WX_WARMUP_MS || 8000);
const DO_WARMUP = process.env.WX_WARMUP === "1";

const url = process.argv[2];
const text = process.argv[3] || "";
const wantedAccount = process.argv[4] || process.env.WX_ACCOUNT || "";

if (!url) {
  console.log(JSON.stringify({ ok: false, error: "缺少下载链接", stage: "input" }));
  process.exit(1);
}
if (!/^https?:\/\//.test(url)) {
  console.log(JSON.stringify({ ok: false, error: "链接格式不对：" + url.slice(0, 120), stage: "input" }));
  process.exit(1);
}

function pickAccount() {
  let best = null;
  for (const f of fs.readdirSync(ACCOUNTS_DIR)) {
    if (!f.endsWith(".json") || f.includes(".context-tokens.") || f.includes(".sync.")) continue;
    try {
      const d = JSON.parse(fs.readFileSync(path.join(ACCOUNTS_DIR, f), "utf8"));
      if (!d.token || !d.userId) continue;
      if (wantedAccount && f.slice(0, -5) !== wantedAccount) continue;
      const saved = Date.parse(d.savedAt || "") || 0;
      if (!best || saved > best.saved) best = { id: f.slice(0, -5), saved, data: d };
    } catch {}
  }
  return best;
}

const picked = pickAccount();
if (!picked) {
  console.log(JSON.stringify({ ok: false, error: "没有可用的微信账号 token", stage: "account" }));
  process.exit(1);
}
const acct = picked.data;

let ctx = {};
try {
  ctx = JSON.parse(
    fs.readFileSync(path.join(ACCOUNTS_DIR, picked.id + ".context-tokens.json"), "utf8"),
  );
} catch {}
const contextToken = ctx[acct.userId];

const api = await import(`${EXT}/api/api.js`);
const types = await import(`${EXT}/api/types.js`);
const { generateId } = await import(`${EXT}/util/random.js`);

// 预热：默认不做（见文件头 A/B 结论），需要时显式设 WX_WARMUP=1。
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
  console.error("[warmup] 跳过 getUpdates（预热打不开入站窗口；需要时设 WX_WARMUP=1）");
}

const clientId = generateId("openclaw-weixin");
const body = {
  msg: {
    from_user_id: "",
    to_user_id: acct.userId,
    client_id: clientId,
    message_type: types.MessageType.BOT,
    message_state: types.MessageState.FINISH,
    item_list: [{ type: types.MessageItemType.TEXT, text_item: { text } }],
    context_token: contextToken ?? undefined,
  },
  base_info: api.buildBaseInfo(),
};

try {
  const rawText = await api.apiPostFetch({
    baseUrl: acct.baseUrl,
    endpoint: "ilink/bot/sendmessage",
    body: JSON.stringify(body),
    token: acct.token,
    timeoutMs: 15000,
    label: "sendMessage",
  });
  let resp = {};
  try {
    resp = JSON.parse(rawText);
  } catch {
    resp = { ret: -1, errmsg: "响应不是 JSON：" + String(rawText).slice(0, 120) };
  }
  // 关键：读响应体 —— HTTP 200 不等于送达。
  // 成功时响应体是 {"message_id":"7534781676701062664"}（没有 ret 字段）；
  // 失败时是 {"ret":-2, ...} 之类。两个都认。
  const messageId = resp.message_id || resp.messageId || "";
  const ret = resp.ret;
  if ((ret !== undefined && ret !== 0) || !messageId) {
    console.log(JSON.stringify({
      ok: false,
      error: `发送被拒 ret=${ret ?? "无"} errmsg=${resp.errmsg || resp.msg || (messageId ? "" : "响应里没有 message_id")}`,
      stage: "send",
      ret: ret ?? null,
      account: picked.id,
    }));
    process.exit(1);
  }
  console.log(JSON.stringify({
    ok: true,
    messageId: String(messageId),
    ret: ret ?? 0,
    account: picked.id,
    bytes: text.length,
  }));
  process.exit(0);
} catch (e) {
  console.log(JSON.stringify({
    ok: false,
    error: String(e && e.message ? e.message : e).slice(0, 300),
    stage: "send",
    account: picked.id,
  }));
  process.exit(1);
}

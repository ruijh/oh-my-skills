---
name: tencent-meeting-recording
description: 把腾讯会议录播链接（https://meeting.tencent.com/crm/...）逐页截图后生成图片型 PPTX，方便分享和后处理。当用户提供腾讯会议录播链接 + 访问密码，且提到"录播截屏"、"录屏转 PPT"、"会议截图形成演讲稿"、"把录播做成 PPT"等需求时使用本技能，即使他们没说"腾讯会议"，只要给出形如 meeting.tencent.com/crm/ 的链接和密码也应触发。
---

# tencent-meeting-recording

把腾讯会议录播链接转为图片型 PPTX。流程是：浏览器内逐秒抽帧 → 感知哈希去重 → 一页一图生成 PPTX。

预期输入：
- 腾讯会议录播链接，格式 `https://meeting.tencent.com/crm/xxxxx`
- 访问密码（位数和字符集不限，数字或字母混合都可能出现）
- 可选：期望输出文件名（默认 `<录制标题>-录播截图.pptx`）

预期输出：
- 工作目录下生成 `<录制标题>-录播截图.pptx`：1 张封面 + N 张 1280×720 高清 PPT 截图
- `frames/` 子目录保留原始抽帧，可重复跑/补帧
- 规模参考（随会议时长和内容密度浮动，不是固定值）：2.5 小时会议按 60 秒一帧 ≈ 150 帧原始抽帧，去重后 25~110 页；周例会类内容密度低（实测 27 页），讲座类密度高（实测 102 页）

# 何时不应触发

- 用户没给密码
- 链接不是腾讯会议录播
- 用户明确只想看单个 PPT 页截图，不要全量生成
- 浏览器没在 IAB 里打开过腾讯会议账号

# 一次性准备

本技能严重依赖已登录的浏览器账号。开始前确认：

1. 用户已在 IAB 浏览器里手动登录腾讯会议（扫码或 SSO），通过密码页校验
2. 工作目录可写
3. Node 22+（`npm install pngjs pptxgenjs` 安装依赖）

如未登录，立刻停下来告诉用户先登录，不要硬跑——登录态缺失会让每帧都拿到登录二维码。

# 工作流（按顺序）

## 1. 开新 tab 并通过密码页

- 在 IAB 里关掉所有旧 tab（防止被锁的 screenshot 阻塞新工作）
- `browser.tabs.new()` → `setViewportSize(1280, 720)`
- `goto(录制链接)`，等 domcontentloaded
- 用 Playwright `fill()` 填密码 + DOM click 提交按钮。**两个关键点，都是实测结论**：
  - **填密码必须用 `getByPlaceholder(...).fill()`**——腾讯会议的密码框是 React 受控组件，直接 `inp.value = "xxx"` + dispatchEvent 会被框架回退（实测输入框只剩第一个字符），提交永远失败
  - **提交按钮不要用 playwright 的 getByRole click**（click actionability 经常超时，被 video.js 大块 div 覆盖），要在 `evaluate` 里调 DOM `.click()`；且**实战中经常需要点两次**才生效，点完检查 video 是否出现，没有就再点一次

```js
// 1) 填密码：必须用 fill()，不能 DOM 赋值
await tab.playwright.getByPlaceholder("请输入访问密码").fill("<密码>");
await tab.playwright.waitForTimeout(800);

// 2) DOM click 提交（可能需要点两次）
await tab.playwright.evaluate(() => {
  const btn = Array.from(document.querySelectorAll("button"))
    .find(b => b.textContent.trim() === "前往查看");
  if (btn) btn.click();
});
await tab.playwright.waitForTimeout(5000);
```

- 确认页面有 video：`document.querySelectorAll("video").length > 0`

## 1.5 抓取逐字稿（必须在任何 DOM 手术之前！）

**顺序是硬约束**：抽帧时需要删除 speaker video 元素，这会让 React 树部分卸载、逐字稿面板内容消失（实测：删 video 后 body 文本只剩 138 字符）。所以逐字稿必须在抽帧前抓完。

```js
// 1) 切到逐字稿 tab
await tab.playwright.evaluate(() => {
  const tab1 = Array.from(document.querySelectorAll("button"))
    .find(b => b.textContent.trim() === "逐字稿");
  if (tab1) tab1.click();
});
await tab.playwright.waitForTimeout(2500);
// 2) 滚动采集（列表虚拟渲染，需滚到底分多轮；每轮 10 步约 5s，防 evaluate 32s 超时）
//    完整循环模板见下，outside 用 Node 端 transcript-partial.json 做断点合并
const step = await tab.playwright.evaluate(async () => {
  const parseTime = (s) => {
    const m = s.match(/^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$/);
    if (!m) return null;
    return (m[1] ? parseInt(m[1]) * 3600 : 0) + parseInt(m[2]) * 60 + parseInt(m[3]);
  };
  const collectRows = () => {
    const out = [];
    for (const row of document.querySelectorAll(".minutes-module-row")) {
      const speakerEl = row.querySelector("[class*=speaker]");
      if (!speakerEl) continue;
      const full = speakerEl.textContent.trim();
      const m = full.match(/^(.*?)(\d{1,2}:\d{2}(?::\d{2})?)$/);
      if (!m) continue;   // 发言人元素里嵌着时间："发言人名12:47"
      const t = parseTime(m[2]);
      const text = (row.textContent || "").replace(full, "").replace(/\s+/g, " ").trim();
      if (t === null || !text) continue;
      out.push({ t, speaker: m[1].trim(), text });
    }
    return out;
  };
  const list = document.querySelector(".minutes-module-list");
  if (!list) return { err: "no list" };
  const rows = collectRows();
  for (let i = 0; i < 10; i++) {
    if (list.scrollTop + list.clientHeight >= list.scrollHeight - 10) break;
    list.scrollTop = Math.min(list.scrollTop + 600, list.scrollHeight);
    await new Promise(r => setTimeout(r, 400));
  }
  rows.push(...collectRows());
  return { rows, done: list.scrollTop + list.clientHeight >= list.scrollHeight - 10 };
});
// Node 端：按 t+speaker 去重合并进 transcript-partial.json，done=false 就再跑一轮
// 全部完成后重命名为 transcript.json
```

注意：
- 逐字稿可能只覆盖会议前半段（平台转写没跑完全场，实测一場 2.5h 会议只有前 52 分钟有转写），属于数据源限制，有多少用多少
- 抓完后**不要恢复或保留**改动过的 DOM——直接按第 2 步重新布置即可

## 2. 抽帧脚本（每帧必做 setup，不要复用）

视频原始 `screen.mp4` 是 2560×1440，**必须**按下面的方式把 video 元素变成 1280×720@0,0 才能稳定截图。如果 setup 失败，video.js 会在 seek 后把样式重置回 2560×1440，下一帧就裁切了。

每帧重复这段 evaluate 代码（不变量）：

```js
const layout = await tab.playwright.evaluate(async (t) => {
  const all = Array.from(document.querySelectorAll("video"));
  const screen = all.find(v => v.currentSrc && v.currentSrc.includes("screen.mp4"));
  if (!screen) return { err: "no screen" };
  // 关键：删掉另两个 speaker video，否则合成层会出现 2×2 平铺
  for (const v of all) if (v !== screen) v.remove();
  let player = document.getElementById("__player");
  if (!player) {
    player = document.createElement("div");
    player.id = "__player";
    player.setAttribute("style",
      "position:fixed !important;left:0px !important;top:0px !important;" +
      "width:1280px !important;height:720px !important;" +
      "background:#000 !important;z-index:214748363 !important;" +
      "display:block !important;overflow:hidden !important;"
    );
    document.body.appendChild(player);
  }
  player.appendChild(screen);
  screen.setAttribute("style",
    "display:block !important;position:absolute !important;" +
    "left:0px !important;top:0px !important;" +
    "width:1280px !important;height:720px !important;" +
    "object-fit:fill !important;background:#000 !important;" +
    "z-index:214748364 !important;visibility:visible !important;transform:none !important;"
  );
  Array.from(document.body.children).forEach(n => {
    if (n !== player) n.setAttribute("style", "display:none !important;");
  });
  document.documentElement.scrollTop = 0; document.documentElement.scrollLeft = 0;
  document.body.scrollTop = 0; document.body.scrollLeft = 0;
  screen.muted = true; screen.pause();
  await new Promise(res => {
    let done = false;
    const fin = () => { if (!done) { done = true; setTimeout(res, 1500); } };
    screen.addEventListener("seeked", fin, { once: true });
    screen.currentTime = t;
    setTimeout(fin, 8000);
  });
  void screen.offsetHeight;
  const r = screen.getBoundingClientRect();
  return { w: r.width, h: r.height, x: r.x, y: r.y };
}, t);

// **必须校验**：w=1280 h=720 x=0 y=0 才截图。
// 否则：跳过本帧、记入 bad layout、continue 到下一帧（不要 break）。
// 见下方"卡帧处理"段：单帧不重试，让循环推到下一时间点。
if (layout.w !== 1280 || layout.h !== 720 || layout.x !== 0 || layout.y !== 0) {
  results.push({ t, err: "bad layout" });
  continue;
}
const png = await tab.screenshot();
await fs.writeFile(`${OUT}/t${String(t).padStart(5, "0")}.png`, png);
results.push({ t, kb: Math.round(png.length / 1024) });
```

外层 try/catch：catch 里也必须 `continue`（不 break），让循环继续推后面的时间点。
具体策略见下一段"卡帧处理"。

### 卡帧处理：跳过而不是死磕

抽帧过程中会有两类"卡帧"：
- **layout 失败（bad layout）**：video.js 在某些视频帧位置（通常是切页瞬间或关键帧附近）会在 seeked 回调后把 video 元素的 CSS 重置回原始值，导致 `getBoundingClientRect` 不再是 1280×720
- **screenshot 锁死（"A previous screenshot is still completing"）**：上一次截图在 30s 超时窗口内未完成，浏览器内部状态机挂着整个 tab

**处理原则**：跳过，不死磕
- 单帧 `bad layout` → `continue` 到下一帧，不要 break
- 单帧 `screenshot 超时` → **lock 是 tab 级状态**：锁死后循环内后续帧全部失败（实测 24 帧连续失败），跳过没有意义。正确做法是 sleep 45~60s 等锁过期后重试该帧；连等 2 次仍锁，才关 tab 重开（此时重开是唯一出路）。详见 `references/lock-stability.md`
- 视频覆盖率 91%+ 即可接受，不必追求 100%。个别抽不出的时间点（实测存在，重开也无效），前后的帧已经覆盖了相邻 PPT 页面，去重后大概率被合并

抽帧主循环必须用 `continue` 而不是 `break`：
```js
for (const t of missing.slice(0, BATCH)) {
  try {
    const layout = await tab.playwright.evaluate(/* setup + seek */, t);
    if (layout.w !== 1280 || layout.h !== 720) { results.push({t, err: "bad layout"}); continue; }
    const png = await tab.screenshot();
    await fs.writeFile(/* */, png);
    results.push({t, kb: ...});
  } catch (e) {
    results.push({t, err: e.message.slice(0, 60)});
    continue;  // 关键：不要 break，让循环推到下一帧
  }
}
```

### 抽样验证
抽前 2~3 帧后**必须**用 Read 工具看图确认画面**完整无裁切无平铺**。确认后再批量。如果第一帧就裁切，检查：是否漏掉"删 speaker video"、视口是不是真的 1280×720。

### 抽帧间隔与速率
- 视频总时长通过 `document.querySelector("video").duration` 获取
- 抽帧间隔默认 60 秒（2 小时会议 → 约 120 帧，可接受）
- 每批 16 帧 / js 调用（约 60~80 秒/批）
- 168 帧大约 10~12 轮 js 调用
- **截图锁死的处理**：lock 是 tab 级状态，锁死后同批后续帧会全部失败。sleep 45~60s 等锁过期再重试；连等 2 次仍锁才关 tab 重开。同一会话下连续抽 100+ 帧完全没问题。详见 `references/lock-stability.md`

### 断点续跑
`frames/` 子目录就是进度：每帧先 `fs.readdir(OUT)` 看缺哪些 t，跳过已存在的。只跑缺失帧。

## 3. 感知哈希去重

跑 `scripts/dedupe.js`。**脚本会在当前工作目录找 `frames/`**（找不到才回退脚本所在目录），所以在存放抽帧的工作目录里直接执行即可，不需要复制脚本：

```bash
# 缺省用法：处理 <cwd>/frames/ → 输出到 <cwd>/slides/
node <skill路径>/scripts/dedupe.js

# 可选参数：指定 frames 目录、slides 目录、阈值
node <skill路径>/scripts/dedupe.js frames2 slides2 8
```

脚本内置：
- 9x8 dhash，64-bit
- 双重黑帧过滤：PNG 文件 <8KB（纯色帧廉价判据，免解码）→ 亮度 mean<12 且 std<10
- 时间序全局去重：与任一已保留帧汉明距离 < 阈值 → 重复
- **保留末帧**：若重复对象是紧邻的上一张保留帧，用新帧替换它——逐条显示（bullet build）类幻灯片最终停在完整状态，而不是只有标题的初始状态；若匹配到更早的帧（讲者翻回旧页）则照常丢弃
- 输出到 `slides/` 目录

阈值默认 8（实测平衡值，再低会误删翻页，再高会留下动画过渡帧）。去重后页数太多（>120）就调严到 5~6，太少（<20）且明显缺页就放宽到 10。

## 4. 生成 PPTX

跑 `scripts/build_pptx.js`，封面元数据通过命令行参数传入（标题/录制时间/会议号来自用户提供的录播信息），不要改脚本：

```bash
node <skill路径>/scripts/build_pptx.js "<录制标题>" "<录制时间 YYYY-MM-DD HH:mm>" "<会议号>"

# 目标文件已存在时会拒绝覆盖（防误删历史交付物）；确认覆盖加 --force
node <skill路径>/scripts/build_pptx.js "..." "..." "..." --force
```

自动生成：
- 1 张深色封面：标题 + 会议号 + 日期 + 去重后页数
- 每张图一整页 PPT（13.33×7.5"，`LAYOUT_WIDE`）
- 每页备注 = 录播时间点 `mm:ss`；若工作目录存在 `transcript.json`（第 1.5 步的产物），自动附上该页展示期间的讲者发言（"—— 本页展示期间 ——"分隔）
- 输出文件名 `<录制标题>-录播截图.pptx`（在 slides/ 的父目录）

## 4.5 可选变体

**HD 高清模式**（文字密集型内容推荐）：视口与 video 元素同步用 1920×1080（抽帧代码里 4 处 1280/720 改 1920/1080，其余不变）。实测文字明显更锐（终端小字完全可读），单帧 ~720KB vs ~430KB，抽帧速度略降。最终 PPTX 体积约 1.7 倍。

**快速模式**（时长紧张时）：自适应跳步，静态页翻倍跳（60→120→240s 封顶）。离线模拟数据（2.5h 周例会，38 独立页）：固定网格 152 帧 vs 自适应 72 帧（-53%），但**漏 4 页短时页**；叠加翻页边界中点探测（depth 2）117 帧（-23%），仍漏 2 页。**默认不用**——质量优先场景保持固定网格；只有在 lock 频发、抽不完的会话里作为止损手段（漏页比没页好）。

## 5. 校验

跑完做程序化校验（不需要渲染工具）：
```python
import zipfile, re
z = zipfile.ZipFile('输出文件.pptx')
slides = [n for n in z.namelist() if n.startswith('ppt/slides/slide') and n.endswith('.xml')]
media = [n for n in z.namelist() if n.startswith('ppt/media/')]
# 每页 slide 的 _rels 必须都能解析到 media
```

预期：
- slides 数 = 内容页数 + 1（封面）
- media 数 = 内容页数
- 破损 rel = 0

## 6. 给用户的报告

包括：
- PPTX 路径和大小
- 总页数（封面 + 内容页）
- 抽帧耗时（每帧 ~3 秒）
- 去重前后页数对比（原始帧数 → 去重后页数）
- 是否所有帧都抽完整（bad layout 重试次数）

# 踩过的坑（必须避免）

1. **不要用 canvas drawImage 截 video 帧**——腾讯会议的 screen.mp4 没有 CORS 头，canvas 立刻被 taint，无法 toDataURL。`tab.screenshot()` 截合成层是唯一可靠方式。
2. **不要试图下载 screen.mp4**——腾讯会议 COS 资源对裸 GET 设了 403 + Referer 校验，必须有登录态的 browser fetch 才能拿到。
3. **不要跳过校验 video element rect**——video.js 会在 seek 后偶尔重置样式，1280×720 setup 偶尔失败。下次 setup 就会成功，但当前帧必须跳过。详见 `references/per-frame-setup.md`。
4. **不要关闭浏览器 tab 后 reload**——reload 后会回到密码页，video 引用就丢了，必须重新走密码流程。
5. **不要用 playwright 的 getByRole click 提交密码**——腾讯会议的密码按钮 click actionability 经常超时（被 video.js 大块 div 覆盖）。直接 `evaluate` 里调 `.click()` 即可。
6. **不要把视频元素 CSS 设成 `width:100vw; height:100vh`**——这会让 video 元素的渲染尺寸等于视频原始像素（2560×1440），超过视口，造成截图左半显示右半被切。用绝对像素 `width:1280px; height:720px`。
7. **不要假设 setViewportSize 立即生效**——有时需要先 `evaluate` 一次（即使失败）让 IAB 内部同步。
8. **不要忘记删另两个 speaker video**——这是画面 2×2 平铺的最大原因。详见 `references/why-three-videos.md`。
9. **卡帧不要死磕，跳过即可**——某些时间点（切页瞬间 / 关键帧附近）video.js 的 seeked 回调会把 video 元素 CSS 重置回 2560×1440，导致 layout 校验失败；还有些时间点 screenshot 会被浏览器锁死。对这些"卡帧"**单帧不重试、循环不 break**，让循环推到下一个时间点。覆盖率 91%+ 完全可接受，缺的帧前后已覆盖，去重后大概率被合并进相邻页。
10. **不要动不动就 close tab**——实测验证：A（单次 setup）和 B（每帧 setup）在同一会话下连续抽 100+ 帧都 0 lock。lock 的真正原因是"跨 tab 重连累积污染"，不是 setup 频率，也不是某个特殊视频帧。lock 后先 sleep 45~60s 等锁过期重试；连等 2 次仍锁才关 tab 重开（重开成本 20~30s 且会推高后续 lock 概率）。详见 `references/lock-stability.md`。
11. **不要在抓逐字稿前做 DOM 手术**——抽帧时删除 speaker video 会让 React 树部分卸载，逐字稿/纪要面板内容随之消失（实测 body 文本从数万字符掉到 138）。逐字稿必须在第 2 步抽帧前抓完（见 1.5 步）。
12. **抽帧输出目录必须先建**——`fs.writeFile` 到不存在的目录会 ENOENT，且截图已经消耗了（浏览器锁也会占用）。抽帧前 `mkdir -p frames`。
13. **不要让输出文件名撞历史交付物**——build_pptx.js 已有防覆盖守卫（存在即退出，`--force` 才覆盖），不要绕过它。

# 详细参考

- `references/why-three-videos.md` —— 为什么页面上有 3 个 video 元素、为什么必须删 speaker video 才能避免平铺
- `references/per-frame-setup.md` —— 为什么必须每帧重新 setup + 校验 video rect
- `references/resumability.md` —— 断点续跑机制
- `references/lock-stability.md` —— screenshot 锁死的实验结论：lock 是跨 tab 重连累积污染，不是 setup 频率或特殊视频帧

# 性能与预算

实测经验值（随会议时长浮动）：
- 全流程约 12~15 分钟（其中抽帧占 10 分钟，每帧 ~3 秒）
- frames/ 目录约 35~60MB（150~168 张 1280×720 PNG）
- slides/ 目录：去重后页数 × ~0.4MB
- 最终 PPTX：去重后页数 × ~0.4MB（27 页 ≈ 7MB，102 页 ≈ 40MB）

如需更小 PPTX：调严 dedupe 的阈值（5~6），或在生成前把 slides/ 里的 PNG 转成 JPEG（用 sharp，**pngjs 不支持 JPEG 编码**），再把 `build_pptx.js` 里的 `.endsWith(".png")` 过滤改成同时接受 `.jpg`。
# 为什么必须每帧重新 setup video 元素

抽帧中间观察到一种奇特现象：第一帧抽完整无裁切，第二帧（同一 setup 代码）抽出来却被切。检查 video rect：第二帧的 video element rect 变成 2560×1440 而不是 1280×720。

## 根因

video.js（腾讯会议播放器底层库）在以下时刻会用 JS 重置 video 元素的 `style.width/height`：

1. `video.currentTime = X` 触发的 `seeked` 事件之后
2. video.js 内部自适应布局（`vjs-fluid` 类）
3. video.js 检测到父容器 size 变化

这意味着**前一次 setup 写入的 inline style 在 seek 后会被 video.js 覆盖回原始值**。

## 表现

- 同一个 setup 函数，第一帧成功 → 第二帧失败
- 失败帧的 video element rect = 2560×1440，CSS width 也回到 2560px
- 截图工具截取 1280×720 视口时，video 元素的左半部分进入视口，右半部分在视口外 → 画面被切

## 错误诊断

- **如果只 setup 一次**：第一帧 OK，其余全部被切
- **如果 setup 在 evaluate 内联循环里**：成功率 80%~95%，偶尔 setup 失败导致那一帧被切
- **如果 setup 后不校验 video rect**：被切的帧会写入磁盘但被忽略

## 正确做法

1. **每帧独立 setup**：把 setup 代码放在 `for (const t of targets)` 循环体内，不抽出
2. **每帧校验 layout**：setup 完调一次 `screen.getBoundingClientRect()`，必须 `w===1280 h===720 x===0 y===0`，否则 skip 当帧（下一轮再补）
3. **bad layout 重试**：连续 3 次 setup 仍然失败就说明 video.js 抢占了视频，需要重新加载页面（关 tab → 新 tab → 重走密码流程）

## 为什么不是每次都能 setup 成功

video.js 的 resize 检测是**异步**的（通过 ResizeObserver）。在 setup `evaluate` 之后立即校验 rect，大概率是对的；但 video.js 在 evaluate 内同步触发了某个 mutation（比如把 video 从 vjs-tech wrapper 里取出时），导致 video.js 在 evaluate 之后重新计算 fluid 布局，把 width 改回原始值。

`void screen.offsetHeight` 强制 layout flush 大部分时候管用，但仍有少数情况失效。这就是为什么必须校验 + 重试。

## 单帧抽帧代码模板（已固化在 SKILL.md，但下面这版更适合复制）

```js
for (const t of targets) {
  let saved = null;
  for (let attempt = 0; attempt < 3; attempt++) {
    const layout = await tab.playwright.evaluate(async (t) => {
      // ... setup + seek + 校验
      return { w: r.width, h: r.height, x: r.x, y: r.y };
    }, t);
    if (layout.w === 1280 && layout.h === 720 && layout.x === 0 && layout.y === 0) {
      saved = await tab.screenshot();
      break;
    }
    await tab.playwright.waitForTimeout(800);
  }
  if (!saved) {
    console.log(`t=${t} bad layout, skipped`);
    continue;
  }
  await fs.writeFile(`${OUT}/t${String(t).padStart(5, "0")}.png`, saved);
}
```
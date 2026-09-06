# 断点续跑机制

腾讯会议录播抽帧过程中，IAB 浏览器的 screenshot 操作偶尔会卡死（30s timeout），或者用户主动中断对话。本技能设计为**任意时刻中断后能从上次中断处继续**。

## 进度状态在哪

`frames/` 目录就是进度状态。每一帧 PNG 文件名是 `t<时间秒>.png`，5 位补零：

```
t00000.png  t00060.png  t00120.png  ...
```

`frames/` 里有哪个文件，就代表哪个时间点已抽成功。

## 续跑算法

每轮 js 调用开始前：

```js
const allTargets = [];
for (let t = 0; t < DURATION; t += STEP) allTargets.push(t);
const existing = new Set((await fs.readdir(OUT)).filter(f => /^t\d{5}\.png$/.test(f)));
const missing = allTargets.filter(t => !existing.has(`t${String(t).padStart(5, "0")}.png`));
```

`missing` 就是本轮要补的帧列表。

## 中断场景处理

| 场景 | 状态 | 续跑行为 |
|---|---|---|
| 用户按 Esc 中断对话 | 已写入的帧保留 | 重启后从缺失帧继续 |
| 浏览器 screenshot 卡死 30s | 当前帧未写入 | 重启后从该帧开始重试 |
| 单帧 setup 失败（bad layout） | 该帧未写入 | 重启后该帧还在 missing 列表里 |
| 浏览器 tab 锁死 | 所有后续截图都会失败 | 必须关 tab → 新 tab → 重走密码流程 |
| 用户在中间切换页面 | tab 状态变 | 同上，重新走完整流程 |

## 抽取速率参考

- 16 帧 / js 调用 ≈ 60~80 秒
- 168 帧 ≈ 10~12 轮 js 调用 ≈ 12~15 分钟

如果用户中途打断，需要预留重跑时间。

## 防止重复写

dedupe.js 不做去重的去重——它依赖输入。**dedupe 的输入是 `frames/`，输出是 `slides/`**。如果一个时间点抽了两次（比如首次失败重试成功，旧文件被新文件覆盖），那 `slides/` 里只会保留一份（dhash 完全相同）。

但**不要**假设 setup 失败后会自动恢复——脚本不会自动删帧。失败帧要么不存在（推荐），要么是5KB 黑屏（被 dedupe 黑帧过滤掉）。

## 何时不应该重启

如果你看到 `frames/t00060.png` 文件存在但你知道它是被切/平铺的错误帧——**不要删它**。让 dedupe.js 把它过滤掉，或者让它作为"bad layout 重试"的产物之一，最终被正确帧覆盖。

正确的"删帧"时机：用户明确说"这一批抽错了，重抽"。这时候 `rm frames/t*.png` + 重跑。
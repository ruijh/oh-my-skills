# 为什么腾讯会议页面有 3 个 video 必须删两个

抽帧过程中最容易踩的坑是"画面变成 2×2 平铺"。根本原因不在 CSS、不在 object-fit、不在视口尺寸——而在于腾讯会议录播页的 HTML 结构：

## DOM 结构

录播页加载完成后，`document.querySelectorAll('video').length === 3`：

| 序号 | src | videoWidth × videoHeight | 角色 |
|---|---|---|---|
| 0 | speaker.mp4 | 1920 × 1080 | 讲师摄像头（隐藏 display:none） |
| 1 | **screen.mp4** | **2560 × 1440** | 讲者共享的屏幕/PPT |
| 2 | speaker.mp4 | 1920 × 1080 | 讲师摄像头副本（用于双流/画中画） |

视频 0 在初始 DOM 里就是 `display:none`，不参与合成。但**视频 2 默认参与合成**，且它的 src 与视频 0 一样但 DOM 实例不同——video.js 用双 video 实例实现"主/备切换"或"画中画"。

## 错误诊断链

1. 试图把屏幕流 video 元素 CSS 改成 `width:1280px; height:720px`，但**只改了其中一个**
2. 另一个 speaker video 元素保留原始尺寸 + `display:block`
3. 浏览器合成时，两个 video 元素在同一区域（视口中央）独立绘制各自纹理
4. 截图工具截到的 surface 是合成结果：上层是 screen 视频，下层是 speaker 视频
5. 人眼看到的是 2×2 平铺的"乱码"

**最迷惑的一点**：CSS 检查、video rect 检查、computed style 检查——一切都报告 1280×720 正确，但截图就是错的。

## 正确做法

在 setup 阶段，**用 `video.remove()` 物理删除**另两个 video 元素，不只是隐藏：

```js
for (const v of all) if (v !== screen) v.remove();
```

`display:none` 不够——video.js 可能会在某些时刻（比如切流时）重新把隐藏元素拉回渲染。物理删除彻底杜绝。

## 验证

抽完一帧后立刻 `Read` 工具看图。如果看到重复平铺，立刻：
1. 检查 `document.querySelectorAll('video').length` —— 必须是 1
2. 检查 `playerRect` —— 必须是 1280×720@0,0
3. 重启 setup 再抽

## 不删两个 video 会发生什么（实际观察）

- 1280×720 视口 + 视频 CSS 1280×720：截图变成 2×2 平铺，每个象限是不同的视频帧
- 2560×1440 视口 + 视频 CSS 2560×1440：截图变成 2×2 平铺，象限各自完整
- 任一视口 + 视频 CSS 100vw/100vh：video 元素按视频原始比例（16:9）contain，但合成层仍然叠加 speaker video 纹理 → 仍平铺

**唯一稳定**：删除 speaker video，只保留 screen。
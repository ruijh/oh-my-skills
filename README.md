# oh-my-skills

> 日常技能集合 —— 沉淀可复用的工作流为技能，跨项目共享。

## 包含的技能

| 技能 | 说明 |
|------|------|
| [meeting2minutes](./meeting2minutes/) | 会议音视频转录与纪要生成（MP4/WAV/MP3 → 转录文本 → 结构化纪要） |
| [tencent-meeting-recording](./tencent-meeting-recording/) | 腾讯会议录播链接逐页高清截图 → 感知哈希去重 → 图片型 PPTX（含逐字稿备注、断点续跑、lock 稳定性方案） |
| [my-wordcloud](./my-wordcloud/SKILL.md) | 中文及中英混排词云：正文全部提及计数、核心词保留、包含关系检查、多字体与逐字竖排，导出高清／透明 PNG、矢量 SVG 和离线预览页 |
| [wechat-sph-download](./wechat-sph-download/) | 微信视频号分享链接下载 + **原画质直发**（不压缩/不切片）：≤50MB 走微信附件通道，>50MB 走 gofile 公开链接；含送达校验、HTTP/2 根因定位、预热 A/B 结论与 51 项回归测试。⚠️ 脚本内含本机路径（`/root/.openclaw/...`），移植需按注释调整 |

## 使用方式

1. 克隆本仓库或下载对应技能目录。
2. 将技能目录放入 WorkBuddy 的 `~/.workbuddy/skills/` 下。（以WorkBuddy为例）
3. 重启 WorkBuddy 或新建会话，技能即可被识别和调用。

Codex 用户可将技能目录放入 `~/.codex/skills/`。词云技能的依赖与命令示例见 [my-wordcloud/SKILL.md](./my-wordcloud/SKILL.md)，详细参数见[使用指南](./my-wordcloud/references/usage.md)。

## 技能目录结构约定

每个技能是一个独立目录，至少包含 `SKILL.md`（技能主文档），可附带 `scripts/`（脚本）、`references/`（参考文档）、`assets/`（资源）等子目录。

## 贡献

欢迎补充新技能。每个技能目录需自带完整的 SKILL.md 说明，脚本应参数化、不硬编码本地路径。

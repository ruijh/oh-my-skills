---
name: meeting2minutes
description: 当用户需要将会议或培训的音视频文件（MP4 视频或 WAV/MP3 音频）转录并生成结构化会议纪要时使用本技能。涵盖音频提取、静音检测、Whisper large-v3-turbo 转录与 Markdown 纪要生成。
agent_created: true
---

# 会议音视频转录与纪要生成

本技能将会议/培训的 MP4 视频或 WAV/MP3 音频文件转换为结构化的中文会议纪要，流程如下：
1. 从 MP4 提取音频（如需要）并检测有效语音区间。
2. 使用 OpenAI Whisper large-v3-turbo 转录有效音频。
3. 为每场会议生成一份 Markdown 纪要文件。

## 何时使用

当用户提出以下需求时使用本技能：
- 转录会议/培训的视频或音频文件。
- 从视频或音频文件生成会议纪要。
- 批量处理整个目录下的会议视频或 WAV/MP3 文件。
- 将 `-已修正.wav` 音频文件转换为转录文本和摘要。

## 工作流程

### 1. 从 MP4 准备修正音频（或直接使用已有的 WAV/MP3）

对每个输入视频，使用内置脚本 `scripts/prepare_audio_from_video.py`：

- 用 ffmpeg 提取 16kHz 单声道 WAV。
- 用 `ffmpeg silencedetect` 检测静音，定位有效语音区间。
- 合并相邻语音段，丢弃短噪音段。
- 截取有效区间并保存为 `{basename}-已修正.wav` 到输出目录。
- 默认删除中间产物完整 WAV 以节省空间（加 `--keep-full-wav` 可保留）。

使用 managed Python venv 运行（`python` 指该 venv 解释器，`scripts/` 为技能目录下脚本子目录，实际执行请按本地环境补全路径）：

```bash
# 单个 MP4
python scripts/prepare_audio_from_video.py \
  --input "path/to/meeting.mp4" \
  --output "path/to/audio_dir"

# 批量处理整个目录
python scripts/prepare_audio_from_video.py \
  --input "path/to/video_dir" \
  --output "path/to/audio_dir" \
  --pattern "*.mp4"
```

如果已有修正后的 WAV 文件（或原始 WAV/MP3 音频），跳过本步，直接进入第 2 步。

### 2. 转录修正音频

使用内置脚本 `scripts/batch_transcribe_corrected.py`：

- 只加载一次 Whisper `large-v3-turbo` 模型。
- 用 `wave + numpy` 直接读取每个 WAV（避免 Windows 上 ffmpeg 子进程反复失败的问题）。
- 将 `{basename}-transcript.txt` 和 `{basename}-transcript.json` 保存到指定输出目录。
- 自动跳过已生成转录的文件。
- 支持单个 WAV 文件或包含 WAV 的目录。

使用 managed Python venv 运行：

```bash
# 转录单个 WAV
python scripts/batch_transcribe_corrected.py \
  --input "path/to/meeting.wav" \
  --output "path/to/Transcripts"

# 批量转录整个目录
python scripts/batch_transcribe_corrected.py \
  --input "path/to/audio_dir" \
  --output "path/to/Transcripts" \
  --pattern "*.wav"
```

### 3. 生成纪要

对输出目录中的每个 `{basename}-transcript.txt`，加载本技能的 Agent 会在纪要目录（如 `纪要/`）下创建 `{basename}-纪要.md`。

本步由 Agent 完成，因为需要 LLM 做摘要。转录脚本不会自动生成纪要。纪要建议包含以下字段：
- 会议主题
- 会议日期/时间
- 音频时长
- 主讲人/参会人
- 内容摘要
- 关键议题与讨论要点
- 技术要点/专有名词
- 行动项与决议
- 待跟进问题
- 备注

摘要前，需过滤掉转录文本末尾 Whisper 产生的幻觉/重复噪声。

## 关键经验

- 在 Windows 上，Whisper 内部的 `load_audio()` 调用 ffmpeg 子进程，从第二个文件起会全部失败。改用 `wave.open()` + `numpy.frombuffer()` 将音频加载为 float32 数组，直接传给 `whisper.transcribe()`。
- 中文转录质量最高的参数组合：`language="zh"`、`temperature=0.0`、`fp16=False`。
- 设置描述会议领域的 `initial_prompt`（如 AI 编程、大模型、Copilot 等）。
- 视频尾部有长静音时，修正音频可大幅缩短转录时间。

## 输出产物

- `Transcripts/{basename}-transcript.txt` — 完整转录文本。
- `Transcripts/{basename}-transcript.json` — 带每段时间戳的转录结果。
- `纪要/{basename}-纪要.md` — 结构化会议纪要（转录后由 LLM 生成）。

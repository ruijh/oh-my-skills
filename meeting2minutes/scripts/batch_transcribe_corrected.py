#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量转录 WAV 音频：使用 Whisper large-v3-turbo 最高质量转录。
支持：
  - 指定单个 WAV 文件
  - 指定目录，自动转录目录下所有 *.wav
输出：{basename}-transcript.txt 和 {basename}-transcript.json

用法：
  python batch_transcribe_corrected.py --input path/to/audio.wav --output path/to/Transcripts
  python batch_transcribe_corrected.py --input path/to/audio_dir --output path/to/Transcripts
"""
import os
import sys
import json
import time
import traceback
import wave
import argparse
from pathlib import Path
from datetime import datetime, timedelta

# 后台运行/重定向输出时禁用 tqdm，避免 Windows 下写控制字符到文件报错
os.environ.setdefault("TQDM_DISABLE", "1")

import numpy as np
import whisper

MODEL_NAME = "large-v3-turbo"

def parse_args():
    parser = argparse.ArgumentParser(description="批量转录 WAV 音频为文本")
    parser.add_argument(
        "--input", "-i",
        required=True,
        type=Path,
        help="输入 WAV 文件或包含 WAV 文件的目录"
    )
    parser.add_argument(
        "--output", "-o",
        required=True,
        type=Path,
        help="输出 Transcripts 目录"
    )
    parser.add_argument(
        "--pattern", "-p",
        default="*.wav",
        help="目录输入时的文件匹配模式，默认 *.wav"
    )
    parser.add_argument(
        "--language", "-l",
        default="zh",
        help="Whisper 语言代码，默认 zh"
    )
    parser.add_argument(
        "--prompt",
        default="以下是一场关于AI编程、大模型、代码助手、Copilot、技能skill、系统软件研发的技术分享会议。",
        help="Whisper initial_prompt"
    )
    return parser.parse_args()

def format_time(seconds: float) -> str:
    """秒数转 HH:MM:SS"""
    td = timedelta(seconds=int(seconds))
    return str(td)

def load_model(device=None):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 加载 Whisper 模型: {MODEL_NAME}")
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 首次加载需要下载 1.5GB 模型，请耐心等待...")
    start = time.time()
    model = whisper.load_model(MODEL_NAME, device=device)
    elapsed = time.time() - start
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 模型加载完成，耗时 {elapsed:.1f}s")
    return model

def list_wav_files(input_path: Path, pattern: str) -> list[Path]:
    """根据输入路径返回待转录的 WAV 文件列表"""
    if input_path.is_file():
        if input_path.suffix.lower() != ".wav":
            raise ValueError(f"输入文件不是 WAV: {input_path}")
        return [input_path]
    elif input_path.is_dir():
        files = sorted(input_path.glob(pattern))
        if not files:
            raise ValueError(f"在目录 {input_path} 中没有找到匹配 {pattern} 的 WAV 文件")
        return files
    else:
        raise FileNotFoundError(f"输入路径不存在: {input_path}")

def load_wav_as_float32(wav_path: Path) -> np.ndarray:
    """使用 wave + numpy 读取 wav，避免 Whisper 内部反复调用 ffmpeg subprocess 在 Windows 上失败"""
    with wave.open(str(wav_path), "rb") as wf:
        n_channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sample_rate != 16000:
        raise RuntimeError(f"不支持非 16kHz 音频: {sample_rate} Hz ({wav_path.name})")
    if sample_width != 2:
        raise RuntimeError(f"不支持非 16bit 音频: {sample_width} bytes ({wav_path.name})")

    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if n_channels > 1:
        audio = audio.reshape(-1, n_channels).mean(axis=1)
    return audio

def transcribe_audio(model, wav_path: Path, language: str, prompt: str) -> dict:
    """使用 Whisper 转录，返回完整结果字典"""
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 开始转录: {wav_path.name}")
    start = time.time()
    audio = load_wav_as_float32(wav_path)
    result = model.transcribe(
        audio,
        language=language,
        temperature=0.0,
        fp16=False,
        initial_prompt=prompt,
        verbose=False
    )
    elapsed = time.time() - start
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 转录完成: {wav_path.name}, 耗时 {elapsed:.1f}s, 文本长度 {len(result.get('text',''))}")
    return result

def save_outputs(result: dict, wav_path: Path, audio_duration: float, output_dir: Path, log_path: Path) -> None:
    """保存转录文本和结构化 JSON"""
    base_name = wav_path.stem.replace("-已修正", "")
    txt_path = output_dir / f"{base_name}-transcript.txt"
    json_path = output_dir / f"{base_name}-transcript.json"

    # 1. 保存全文文本
    header = (
        f"说明：本转录文本由 OpenAI Whisper large-v3-turbo 模型从音频生成。\n"
        f"源音频：{wav_path.name}\n"
        f"音频时长：约 {format_time(audio_duration)}\n"
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"部分英文专有名词、技术术语可能存在识别误差，引用时请以视频原声为准。\n\n"
    )
    full_text = result.get("text", "").strip()
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(header + full_text)
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 保存转录文本: {txt_path}")

    # 2. 保存带时间戳的 segments JSON
    segments = result.get("segments", [])
    structured = {
        "metadata": {
            "source_audio": wav_path.name,
            "audio_duration_seconds": audio_duration,
            "audio_duration_formatted": format_time(audio_duration),
            "model": MODEL_NAME,
            "language": "zh",
            "temperature": 0.0,
            "generated_at": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        },
        "segments": [
            {
                "id": seg.get("id"),
                "start": round(seg.get("start", 0), 2),
                "end": round(seg.get("end", 0), 2),
                "text": seg.get("text", "").strip(),
            }
            for seg in segments
        ],
        "full_text": full_text,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(structured, f, ensure_ascii=False, indent=2)
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 保存 JSON 转录结果: {json_path}")

def get_audio_duration(wav_path: Path) -> float:
    """用 wave 模块读取 wav 时长"""
    with wave.open(str(wav_path), "rb") as wf:
        return wf.getnframes() / wf.getframerate()

def log_message(msg: str, log_path: Path):
    print(msg)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(msg + "\n")

def main():
    args = parse_args()

    input_path = args.input.resolve()
    output_dir = args.output.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / "transcription_progress.log"

    try:
        wav_files = list_wav_files(input_path, args.pattern)
    except Exception as e:
        log_message(f"[错误] {e}", log_path)
        sys.exit(1)

    # 跳过已存在 transcript 的文件，避免重复转录
    wav_files = [p for p in wav_files if not (output_dir / (p.stem.replace("-已修正", "") + "-transcript.txt")).exists()]

    log_message(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 批量转录开始，共 {len(wav_files)} 个文件待处理", log_path)
    for i, p in enumerate(wav_files, 1):
        log_message(f"  {i}. {p.name}", log_path)

    model = load_model()

    for i, wav_path in enumerate(wav_files, 1):
        log_message(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{i}/{len(wav_files)}] 处理: {wav_path.name}", log_path)
        try:
            audio_duration = get_audio_duration(wav_path)
            log_message(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 音频时长: {format_time(audio_duration)}", log_path)
            result = transcribe_audio(model, wav_path, args.language, args.prompt)
            save_outputs(result, wav_path, audio_duration, output_dir, log_path)
            log_message(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [成功] 完成: {wav_path.name}", log_path)
        except Exception as e:
            log_message(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [错误] 失败: {wav_path.name}", log_path)
            log_message(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {traceback.format_exc()}", log_path)
            # 失败继续处理下一个

    log_message(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 批量转录结束。输出目录: {output_dir}", log_path)

if __name__ == "__main__":
    main()

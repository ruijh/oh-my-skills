#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从视频 MP4 提取音频并生成修正 WAV 切片。
流程：提取完整 WAV → ffmpeg silencedetect 静音检测 → 合并有效语音段 → 输出 -已修正.wav。

用法：
  python prepare_audio_from_video.py --input path/to/video.mp4 --output path/to/audio_dir
  python prepare_audio_from_video.py --input path/to/video_dir --output path/to/audio_dir --pattern "*.mp4"
"""
import argparse
import os
import re
import subprocess
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path


DEFAULT_FFMPEG = "ffmpeg"
DEFAULT_FFPROBE = "ffprobe"
DEFAULT_NOISE_DB = -50
DEFAULT_MIN_SILENCE = 1.0
DEFAULT_MAX_GAP = 10.0
DEFAULT_MIN_LENGTH = 60.0


def parse_args():
    parser = argparse.ArgumentParser(description="从视频提取音频并生成修正 WAV")
    parser.add_argument("--input", "-i", required=True, type=Path, help="输入 MP4 文件或目录")
    parser.add_argument("--output", "-o", required=True, type=Path, help="输出音频目录")
    parser.add_argument("--pattern", "-p", default="*.mp4", help="目录输入时的匹配模式，默认 *.mp4")
    parser.add_argument("--noise-db", type=int, default=DEFAULT_NOISE_DB, help="silencedetect 噪声阈值 dB")
    parser.add_argument("--min-silence", type=float, default=DEFAULT_MIN_SILENCE, help="最短静音秒数")
    parser.add_argument("--max-gap", type=float, default=DEFAULT_MAX_GAP, help="合并相邻语音段的最大间隔秒数")
    parser.add_argument("--min-length", type=float, default=DEFAULT_MIN_LENGTH, help="过滤短语音段的最短长度")
    parser.add_argument("--ffmpeg", default=DEFAULT_FFMPEG, help="ffmpeg 可执行文件路径")
    parser.add_argument("--ffprobe", default=DEFAULT_FFPROBE, help="ffprobe 可执行文件路径")
    parser.add_argument("--keep-full-wav", action="store_true", help="保留完整提取的 WAV 文件")
    return parser.parse_args()


def sec_to_hms(seconds: float) -> str:
    td = timedelta(seconds=int(seconds), milliseconds=int((seconds % 1) * 1000))
    h, rem = divmod(td.seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}.{int((seconds % 1) * 1000):03d}"


def run_cmd(cmd, desc, timeout=None):
    """运行命令，返回 CompletedProcess"""
    cmd = [str(c) for c in cmd]
    print(f"[{desc}] {' '.join(cmd)}")
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    result = subprocess.run(cmd, **kwargs, timeout=timeout)
    if result.returncode != 0:
        print(f"[警告] {desc} 返回码: {result.returncode}")
        if result.stderr:
            print(result.stderr[-800:])
    return result


def get_video_duration(video_path: Path, ffprobe: str) -> float:
    cmd = [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)]
    result = run_cmd(cmd, f"探测时长 {video_path.name}")
    try:
        return float(result.stdout.strip())
    except Exception as e:
        raise RuntimeError(f"无法解析视频时长: {result.stdout!r}, err={e}")


def extract_audio(video_path: Path, wav_path: Path, ffmpeg: str) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    if wav_path.exists():
        print(f"[跳过] 已存在: {wav_path}")
        return
    cmd = [ffmpeg, "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)]
    result = run_cmd(cmd, f"提取音频 {wav_path.name}", timeout=1800)
    if not wav_path.exists():
        raise RuntimeError(f"音频提取失败: {result.stderr[-500:]}")
    sz = wav_path.stat().st_size / 1024 / 1024
    print(f"[成功] 提取完成: {wav_path} ({sz:.1f} MB)")


def detect_silence(wav_path: Path, log_path: Path, ffmpeg: str, noise_db: int, min_silence: float) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-i", str(wav_path), "-af", f"silencedetect=noise={noise_db}dB:d={min_silence}", "-f", "null", "-"]
    result = run_cmd(cmd, f"静音检测 {wav_path.name}", timeout=600)
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(result.stderr)
    print(f"[成功] 静音日志已保存: {log_path}")


def parse_silence(log_path: Path, total_duration: float) -> list[tuple[float, float]]:
    starts = []
    ends = []
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re.search(r"silence_start:\s+([\d.]+)", line)
            if m:
                starts.append(float(m.group(1)))
            m = re.search(r"silence_end:\s+([\d.]+)", line)
            if m:
                ends.append(float(m.group(1)))

    speech_segments = []
    if not starts:
        speech_segments.append((0.0, total_duration))
    else:
        if starts[0] > 0:
            speech_segments.append((0.0, starts[0]))
        for i in range(len(ends) - 1):
            if ends[i] < starts[i + 1]:
                speech_segments.append((ends[i], starts[i + 1]))
        if ends and ends[-1] < total_duration:
            speech_segments.append((ends[-1], total_duration))
    return speech_segments


def merge_segments(segments: list[tuple[float, float]], max_gap: float, min_length: float) -> list[tuple[float, float]]:
    if not segments:
        return []
    segments = sorted(segments, key=lambda x: x[0])
    merged = [list(segments[0])]
    for s, e in segments[1:]:
        if s - merged[-1][1] <= max_gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    merged = [seg for seg in merged if seg[1] - seg[0] >= min_length]
    return [(seg[0], seg[1]) for seg in merged]


def cut_and_merge_segments(wav_path: Path, output_path: Path, segments: list[tuple[float, float]], ffmpeg: str, tmp_dir: Path) -> None:
    if not segments:
        raise RuntimeError("没有有效语音段，无法生成修正音频")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    if len(segments) == 1:
        start, end = segments[0]
        duration = end - start
        cmd = [ffmpeg, "-y", "-ss", str(start), "-t", str(duration), "-i", str(wav_path), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(output_path)]
        run_cmd(cmd, f"切分修正音频 {output_path.name}", timeout=300)
        return

    seg_dir = tmp_dir / f"segments_{output_path.stem}"
    seg_dir.mkdir(parents=True, exist_ok=True)
    segment_files = []
    for i, (start, end) in enumerate(segments):
        duration = end - start
        seg_path = seg_dir / f"seg_{i:03d}.wav"
        cmd = [ffmpeg, "-y", "-ss", str(start), "-t", str(duration), "-i", str(wav_path), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(seg_path)]
        run_cmd(cmd, f"生成片段 {i+1}/{len(segments)}", timeout=300)
        if seg_path.exists():
            segment_files.append(seg_path)

    if not segment_files:
        raise RuntimeError("所有音频片段生成失败")

    list_path = seg_dir / "concat_list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for seg in segment_files:
            f.write(f"file '{seg.as_posix()}'\n")

    cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(list_path), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(output_path)]
    run_cmd(cmd, f"合并修正音频 {output_path.name}", timeout=300)


def process_video(video_path: Path, args, report_lines: list) -> tuple[Path, Path] | None:
    base_name = video_path.stem
    print(f"\n{'='*60}")
    print(f"处理: {base_name}")
    print(f"{'='*60}")

    wav_path = args.output / f"{base_name}.wav"
    corrected_path = args.output / f"{base_name}-已修正.wav"
    tmp_dir = args.output / ".tmp_segments"

    try:
        # 1. 提取完整音频
        extract_audio(video_path, wav_path, args.ffmpeg)

        # 2. 获取时长
        duration = get_video_duration(video_path, args.ffprobe)
        print(f"[信息] 视频时长: {sec_to_hms(duration)} ({duration:.2f} 秒)")

        # 3. 静音检测
        silence_log = args.output / f"silencedetect_{base_name}.log"
        detect_silence(wav_path, silence_log, args.ffmpeg, args.noise_db, args.min_silence)

        # 4. 解析语音区间
        speech_segments = parse_silence(silence_log, duration)
        print(f"[信息] 原始语音段数量: {len(speech_segments)}")
        for i, (s, e) in enumerate(speech_segments[:10]):
            print(f"  段 {i+1}: {sec_to_hms(s)} ~ {sec_to_hms(e)} (长度 {e-s:.1f} 秒)")
        if len(speech_segments) > 10:
            print(f"  ... 还有 {len(speech_segments)-10} 段")

        # 5. 合并相邻段并过滤短段
        merged_segments = merge_segments(speech_segments, args.max_gap, args.min_length)
        print(f"[信息] 合并后有效语音段数量: {len(merged_segments)}")
        for i, (s, e) in enumerate(merged_segments):
            print(f"  合并段 {i+1}: {sec_to_hms(s)} ~ {sec_to_hms(e)} (长度 {e-s:.1f} 秒)")

        if not merged_segments:
            print(f"[警告] 未检测到有效语音段，使用完整音频作为修正音频")
            merged_segments = [(0.0, duration)]

        recommended_start = merged_segments[0][0]
        recommended_end = merged_segments[-1][1]
        print(f"[信息] 推荐转录区间: {sec_to_hms(recommended_start)} ~ {sec_to_hms(recommended_end)}")

        # 6. 生成修正音频
        cut_and_merge_segments(wav_path, corrected_path, merged_segments, args.ffmpeg, tmp_dir)
        if corrected_path.exists():
            sz = corrected_path.stat().st_size / 1024 / 1024
            print(f"[成功] 修正音频已生成: {corrected_path} ({sz:.1f} MB)")
        else:
            raise RuntimeError("修正音频生成失败")

        report_lines.append(
            f"| {base_name} | {sec_to_hms(recommended_start)} ~ {sec_to_hms(recommended_end)} | "
            f"{sec_to_hms(recommended_end - recommended_start)} | {len(merged_segments)} |"
        )

        if not args.keep_full_wav:
            wav_path.unlink(missing_ok=True)
            print(f"[信息] 已删除完整 WAV: {wav_path}")

        return wav_path, corrected_path

    except Exception as e:
        print(f"[错误] 处理 {base_name} 失败: {e}")
        traceback.print_exc()
        report_lines.append(f"| {base_name} | 失败 | - | - |")
        return None


def list_videos(input_path: Path, pattern: str) -> list[Path]:
    if input_path.is_file():
        if input_path.suffix.lower() != ".mp4":
            raise ValueError(f"输入文件不是 MP4: {input_path}")
        return [input_path]
    elif input_path.is_dir():
        files = sorted(input_path.glob(pattern))
        if not files:
            raise ValueError(f"在目录 {input_path} 中没有找到匹配 {pattern} 的 MP4 文件")
        return files
    else:
        raise FileNotFoundError(f"输入路径不存在: {input_path}")


def main():
    args = parse_args()
    input_path = args.input.resolve()
    output_dir = args.output.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    report_lines = [
        "# 音频提取与修正切片报告",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"> 输出目录：`{output_dir}`",
        f"> 探测方式：ffmpeg silencedetect（阈值 {args.noise_db}dB，最短静音 {args.min_silence} 秒）",
        "",
        "| 视频 | 推荐转录区间 | 区间长度 | 有效语音段数 |",
        "|------|-------------|---------|------------|",
    ]

    try:
        videos = list_videos(input_path, args.pattern)
    except Exception as e:
        print(f"[错误] {e}")
        sys.exit(1)

    print(f"批量音频提取开始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"待处理视频数量: {len(videos)}")

    for video_path in videos:
        process_video(video_path, args, report_lines)

    report_path = output_dir / "音频提取与修正报告.md"
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(report_lines))
    print(f"\n报告已保存: {report_path}")
    print(f"批量处理结束: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")


if __name__ == "__main__":
    main()

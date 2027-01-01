#!/usr/bin/env python3
"""
Zero-cost vertical (1080x1920) video generator using edge-tts, Pillow, and ffmpeg.
Reads script.json and outputs output.mp4 with centered, auto-wrapped bold captions.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable

import edge_tts
from PIL import Image, ImageDraw, ImageFont

WIDTH = 1080
HEIGHT = 1920
FPS = 30
DEFAULT_VOICE = "en-US-ChristopherNeural"
DEFAULT_RATE = "+5%"
SAMPLE_RATE = 44100

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render a vertical MP4 video from script.json using edge-tts, Pillow, and ffmpeg."
    )
    parser.add_argument(
        "--script",
        default="script.json",
        help="Path to the input JSON script file (default: script.json).",
    )
    parser.add_argument(
        "--output",
        default="output.mp4",
        help="Path to the output MP4 file (default: output.mp4).",
    )
    parser.add_argument(
        "--voice",
        default=os.environ.get("TTS_VOICE", DEFAULT_VOICE),
        help=f"edge-tts voice name (default: {DEFAULT_VOICE}).",
    )
    parser.add_argument(
        "--rate",
        default=os.environ.get("TTS_RATE", DEFAULT_RATE),
        help=f"edge-tts speech rate adjustment (default: {DEFAULT_RATE}).",
    )
    return parser.parse_args()


def load_script(script_path: Path) -> dict:
    if not script_path.exists():
        raise FileNotFoundError(f"Script file not found: {script_path}")

    with script_path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)

    if not isinstance(data, dict):
        raise ValueError("script.json root must be a JSON object.")

    scenes = data.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("script.json must include a non-empty 'scenes' array.")

    for index, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            raise ValueError(f"Scene {index} must be a JSON object.")
        narration = str(scene.get("narration", "")).strip()
        caption = str(scene.get("caption", "")).strip()
        if not narration:
            raise ValueError(f"Scene {index} is missing non-empty 'narration'.")
        if not caption:
            raise ValueError(f"Scene {index} is missing non-empty 'caption'.")

    return data


def normalize_hex_color(value: str, fallback: str = "#0F172A") -> tuple[int, int, int]:
    candidate = (value or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", candidate):
        return (
            int(candidate[1:3], 16),
            int(candidate[3:5], 16),
            int(candidate[5:7], 16),
        )
    if re.fullmatch(r"#[0-9a-fA-F]{3}", candidate):
        return (
            int(candidate[1] * 2, 16),
            int(candidate[2] * 2, 16),
            int(candidate[3] * 2, 16),
        )
    return (
        int(fallback[1:3], 16),
        int(fallback[3:5], 16),
        int(fallback[5:7], 16),
    )


def pick_contrast_colors(bg_rgb: tuple[int, int, int]) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    def channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    luminance = (
        0.2126 * channel(bg_rgb[0])
        + 0.7152 * channel(bg_rgb[1])
        + 0.0722 * channel(bg_rgb[2])
    )
    if luminance > 0.45:
        return (15, 23, 42), (71, 85, 105)
    return (248, 250, 252), (203, 213, 225)


def load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for font_path in FONT_CANDIDATES:
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def wrap_text_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    wrapped: list[str] = []
    for paragraph in text.splitlines():
        words = paragraph.split()
        if not words:
            wrapped.append("")
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                current = candidate
            else:
                wrapped.append(current)
                current = word
        wrapped.append(current)
    return wrapped


def render_frame(
    title: str,
    caption: str,
    bg_hex: str,
    scene_index: int,
    total_scenes: int,
    output_path: Path,
) -> None:
    bg_rgb = normalize_hex_color(bg_hex)
    text_rgb, muted_rgb = pick_contrast_colors(bg_rgb)

    image = Image.new("RGB", (WIDTH, HEIGHT), color=bg_rgb)
    draw = ImageDraw.Draw(image)

    # Subtle vertical top-to-bottom tint for depth without clutter.
    accent_shade = tuple(
        max(0, min(255, c - 18 if text_rgb[0] > 128 else c + 12)) for c in bg_rgb
    )
    for y in range(HEIGHT):
        t = y / (HEIGHT - 1)
        r = int(bg_rgb[0] * (1 - t) + accent_shade[0] * t)
        g = int(bg_rgb[1] * (1 - t) + accent_shade[1] * t)
        b = int(bg_rgb[2] * (1 - t) + accent_shade[2] * t)
        draw.line([(0, y), (WIDTH, y)], fill=(r, g, b))

    # Top progress bar indicating position across scenes.
    bar_margin = 96
    bar_y = 140
    bar_height = 8
    bar_width = WIDTH - bar_margin * 2
    gap = 12
    segment_width = (bar_width - gap * (total_scenes - 1)) / total_scenes
    for idx in range(total_scenes):
        x0 = bar_margin + idx * (segment_width + gap)
        x1 = x0 + segment_width
        fill = text_rgb if idx < scene_index else muted_rgb
        alpha_blend = (
            fill
            if idx < scene_index
            else tuple(int(bg_rgb[i] * 0.65 + fill[i] * 0.35) for i in range(3))
        )
        draw.rounded_rectangle(
            [x0, bar_y, x1, bar_y + bar_height],
            radius=4,
            fill=alpha_blend,
        )

    # Video title header near top safe area.
    header_font = load_font(38)
    header_text = title.strip()
    if header_text:
        header_bbox = draw.textbbox((0, 0), header_text, font=header_font)
        header_w = header_bbox[2] - header_bbox[0]
        header_x = (WIDTH - header_w) / 2
        draw.text((header_x, 190), header_text, font=header_font, fill=muted_rgb)

    # Fit caption cleanly within safe horizontal and vertical bounds.
    max_text_width = WIDTH - 180
    max_text_height = int(HEIGHT * 0.52)
    font_size = 96
    lines: list[str] = []
    font = load_font(font_size)
    line_spacing = 24
    block_height = 0

    while font_size >= 44:
        font = load_font(font_size)
        line_spacing = max(14, int(font_size * 0.28))
        lines = wrap_text_lines(draw, caption, font, max_text_width)
        line_heights = []
        max_line_w = 0
        for line in lines:
            sample = line if line else "A"
            bbox = draw.textbbox((0, 0), sample, font=font)
            line_heights.append(bbox[3] - bbox[1])
            max_line_w = max(max_line_w, bbox[2] - bbox[0])
        block_height = sum(line_heights) + line_spacing * max(0, len(lines) - 1)
        if block_height <= max_text_height and max_line_w <= max_text_width:
            break
        font_size -= 6

    # Render each line horizontally and vertically centered.
    current_y = (HEIGHT - block_height) / 2
    for line in lines:
        if line:
            bbox = draw.textbbox((0, 0), line, font=font)
            line_w = bbox[2] - bbox[0]
            line_h = bbox[3] - bbox[1]
            x = (WIDTH - line_w) / 2
            y = current_y - bbox[1]
            draw.text((x, y), line, font=font, fill=text_rgb)
            current_y += line_h + line_spacing
        else:
            current_y += int(font_size * 0.6)

    # Minimal bottom scene counter inside safe zone.
    counter_font = load_font(34)
    counter_text = f"{scene_index} / {total_scenes}"
    counter_bbox = draw.textbbox((0, 0), counter_text, font=counter_font)
    counter_w = counter_bbox[2] - counter_bbox[0]
    draw.text(
        ((WIDTH - counter_w) / 2, HEIGHT - 210),
        counter_text,
        font=counter_font,
        fill=muted_rgb,
    )

    image.save(output_path, format="PNG")


async def synthesize_speech(
    text: str,
    voice: str,
    rate: str,
    output_path: Path,
    retries: int = 3,
) -> None:
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
            await communicate.save(str(output_path))
            if output_path.exists() and output_path.stat().st_size > 0:
                return
            raise RuntimeError("Generated audio file is empty.")
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                await asyncio.sleep(1.5 * attempt)
    raise RuntimeError(f"edge-tts failed after {retries} attempts: {last_error}")


def run_command(command: list[str], step_name: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{step_name} failed (exit {result.returncode}):\n{result.stderr.strip()}"
        )
    return result


def ensure_ffmpeg_available() -> None:
    for binary in ("ffmpeg", "ffprobe"):
        run_command([binary, "-version"], f"Check {binary}")


def get_audio_duration(audio_path: Path) -> float:
    result = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ],
        "Probe audio duration",
    )
    duration = float(result.stdout.strip())
    if duration <= 0:
        raise ValueError(f"Invalid audio duration for {audio_path}: {duration}")
    return duration


def build_scene_clip(image_path: Path, audio_path: Path, clip_path: Path) -> float:
    duration = get_audio_duration(audio_path) + 0.35
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-loop",
        "1",
        "-framerate",
        str(FPS),
        "-i",
        str(image_path),
        "-i",
        str(audio_path),
        "-af",
        f"aresample={SAMPLE_RATE},apad=pad_dur=0.35",
        "-t",
        f"{duration:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-tune",
        "stillimage",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(FPS),
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(clip_path),
    ]
    run_command(command, f"Encode scene clip {clip_path.name}")
    return duration


def concat_clips(clip_paths: Iterable[Path], output_path: Path, work_dir: Path) -> None:
    list_file = work_dir / "concat.txt"
    with list_file.open("w", encoding="utf-8") as handle:
        for clip in clip_paths:
            escaped = str(clip.resolve()).replace("'", "'\\''")
            handle.write(f"file '{escaped}'\n")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    run_command(command, "Concatenate scene clips")


async def generate_video(script_path: Path, output_path: Path, voice: str, rate: str) -> None:
    ensure_ffmpeg_available()
    script_data = load_script(script_path)
    title = str(script_data.get("title", "")).strip()
    scenes = script_data["scenes"]
    total_scenes = len(scenes)
    total_duration = 0.0

    with tempfile.TemporaryDirectory(prefix="short_render_") as tmp:
        work_dir = Path(tmp)
        clip_paths: list[Path] = []

        for index, scene in enumerate(scenes, start=1):
            narration = str(scene["narration"]).strip()
            caption = str(scene["caption"]).strip()
            bg_color = str(scene.get("bg_color", "#0F172A")).strip()

            frame_path = work_dir / f"scene_{index:02d}.png"
            audio_path = work_dir / f"scene_{index:02d}.mp3"
            clip_path = work_dir / f"scene_{index:02d}.mp4"

            print(f"[{index}/{total_scenes}] Rendering frame...")
            render_frame(
                title=title,
                caption=caption,
                bg_hex=bg_color,
                scene_index=index,
                total_scenes=total_scenes,
                output_path=frame_path,
            )

            print(f"[{index}/{total_scenes}] Generating TTS audio ({voice})...")
            await synthesize_speech(
                text=narration,
                voice=voice,
                rate=rate,
                output_path=audio_path,
            )

            print(f"[{index}/{total_scenes}] Encoding clip...")
            duration = build_scene_clip(frame_path, audio_path, clip_path)
            total_duration += duration
            clip_paths.append(clip_path)

        print("Concatenating final video...")
        concat_clips(clip_paths, output_path, work_dir)

    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"Done: {output_path} ({total_duration:.1f}s, {size_mb:.2f} MB)")


def main() -> int:
    args = parse_args()
    try:
        asyncio.run(
            generate_video(
                script_path=Path(args.script),
                output_path=Path(args.output),
                voice=args.voice,
                rate=args.rate,
            )
        )
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

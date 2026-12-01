#!/usr/bin/env python3
"""Apply smooth, event-driven zooms to a recorded video using FFmpeg."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class ZoomPair:
    start_frame: int
    end_frame: int | None
    x: float
    y: float


def seconds_to_frames(seconds: float, fps: int) -> int:
    """Convert a timestamp to the nearest output frame."""
    if seconds < 0:
        raise ValueError("Event timestamps must be non-negative.")
    if fps <= 0:
        raise ValueError("FPS must be positive.")
    return int(seconds * fps + 0.5)


def clamp_crop_coordinate(point: float, frame_size: int, zoom: float) -> str:
    """Return an FFmpeg expression that keeps a zoom crop inside the frame."""
    if frame_size <= 0 or zoom < 1:
        raise ValueError("Frame dimensions must be positive and zoom must be >= 1.")
    return f"min(max({point:.6f}-{frame_size}/(2*zoom),0),{frame_size}-{frame_size}/zoom)"


def _normalise_events(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Accept explicit event types and legacy sidecars with alternating events."""
    normalised: list[dict[str, Any]] = []
    next_type = "in"
    previous_timestamp = -1.0
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            raise ValueError(f"Event {index} must be an object.")
        try:
            timestamp = float(event["t"])
            x = float(event["x"])
            y = float(event["y"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Event {index} must contain numeric t, x and y.") from exc
        event_type = event.get("type")
        if event_type is None:
            event_type = next_type
        if event_type not in {"in", "out"}:
            raise ValueError(f"Event {index} has unsupported type: {event_type!r}.")
        if timestamp < 0:
            raise ValueError(f"Event {index} timestamp must be non-negative.")
        if not all(math.isfinite(value) for value in (timestamp, x, y)):
            raise ValueError(f"Event {index} values must be finite numbers.")
        if timestamp < previous_timestamp:
            raise ValueError("Zoom events must be ordered by timestamp.")
        previous_timestamp = timestamp
        normalised.append({"t": timestamp, "x": x, "y": y, "type": event_type})
        next_type = "out" if event_type == "in" else "in"
    return normalised


def build_zoom_pairs(
    events: Iterable[dict[str, Any]], fps: int, duration_frames: int
) -> list[ZoomPair]:
    """Pair each zoom-in with the next zoom-out; an open zoom lasts to EOF."""
    if duration_frames < 0:
        raise ValueError("Video duration in frames must be non-negative.")
    normalised = _normalise_events(events)
    pairs: list[ZoomPair] = []
    pending: dict[str, Any] | None = None

    for event in normalised:
        frame = seconds_to_frames(event["t"], fps)
        if event["type"] == "in":
            if pending is not None:
                raise ValueError("Zoom-in events must not overlap.")
            if pairs and pairs[-1].end_frame is not None and frame < pairs[-1].end_frame:
                raise ValueError("Zoom pairs must not overlap.")
            pending = {**event, "frame": frame}
        else:
            if pending is None:
                raise ValueError("A zoom-out event has no preceding zoom-in.")
            if frame < pending["frame"]:
                raise ValueError("Zoom-out cannot occur before zoom-in.")
            pairs.append(
                ZoomPair(pending["frame"], frame, pending["x"], pending["y"])
            )
            pending = None

    if pending is not None:
        pairs.append(
            ZoomPair(pending["frame"], None, pending["x"], pending["y"])
        )
    return pairs


def _escape_expression(expression: str) -> str:
    # Commas are expression separators but must be escaped for the filter parser.
    return expression.replace(",", r"\,")


def build_zoompan_filter(
    sidecar: dict[str, Any], duration_frames: int
) -> str:
    """Build a smooth zoompan filter expression without invoking FFmpeg."""
    try:
        viewport = sidecar["viewport"]
        width, height = int(viewport["width"]), int(viewport["height"])
        fps = int(sidecar.get("fps", 25))
        factor = float(sidecar.get("zoom_factor", 2.0))
        ramp_sec = float(sidecar.get("ramp_sec", 0.5))
        events = sidecar.get("events", [])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid zoom sidecar metadata.") from exc

    if width <= 0 or height <= 0 or fps <= 0:
        raise ValueError("Viewport dimensions and FPS must be positive.")
    if factor < 1:
        raise ValueError("zoom_factor must be >= 1.")
    if ramp_sec < 0:
        raise ValueError("ramp_sec must be non-negative.")
    if not events:
        raise ValueError("Cannot build a zoom filter without events.")

    pairs = build_zoom_pairs(events, fps, duration_frames)
    if not pairs:
        raise ValueError("No complete or open-ended zoom pairs were found.")

    ramp_frames = max(1, seconds_to_frames(ramp_sec, fps)) if ramp_sec else 1
    for previous, following in zip(pairs, pairs[1:]):
        if previous.end_frame is None or following.start_frame < previous.end_frame + ramp_frames:
            raise ValueError("Zoom pairs must not overlap, including the zoom-out ramp.")
    z_expr = "1"
    x_expr = "iw/2-iw/(2*zoom)"
    y_expr = "ih/2-ih/(2*zoom)"

    for pair in pairs:
        start = pair.start_frame
        out_start = pair.end_frame
        finish = min(duration_frames, (out_start + ramp_frames) if out_start is not None else duration_frames)
        zoom_in = (
            f"1+({factor:.6f}-1)*"
            f"(0.5-0.5*cos(PI*min(max((on-{start})/{ramp_frames},0),1)))"
        )
        if out_start is None:
            zoom_expr = (
                f"if(lt(on,{start + ramp_frames}),{zoom_in},{factor:.6f})"
            )
        else:
            zoom_out = (
                f"{factor:.6f}-({factor:.6f}-1)*"
                f"(0.5-0.5*cos(PI*min(max((on-{out_start})/{ramp_frames},0),1)))"
            )
            zoom_expr = (
                f"if(lt(on,{start + ramp_frames}),{zoom_in},"
                f"if(lt(on,{out_start}),{factor:.6f},{zoom_out}))"
            )

        active = f"between(on,{start},{finish})"
        z_expr = f"if({active},{zoom_expr},{z_expr})"

        # The crop follows the event's mouse point throughout its entire zoom.
        crop_x = clamp_crop_coordinate(pair.x, width, factor)
        crop_y = clamp_crop_coordinate(pair.y, height, factor)
        x_expr = f"if({active},{crop_x},{x_expr})"
        y_expr = f"if({active},{crop_y},{y_expr})"

    return (
        "zoompan="
        f"z='{_escape_expression(z_expr)}':"
        f"x='{_escape_expression(x_expr)}':"
        f"y='{_escape_expression(y_expr)}':"
        f"d=1:s={width}x{height}:fps={fps}"
    )


def read_sidecar(video_path: Path) -> dict[str, Any]:
    sidecar_path = Path(str(video_path) + ".zoom.json")
    with sidecar_path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("Zoom sidecar root must be a JSON object.")
    return data


def probe_video_info(video_path: Path, ffmpeg_path: str) -> tuple[int, int, int]:
    """Return input width, height and duration in frames."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        candidate = Path(ffmpeg_path).with_name("ffprobe")
        if candidate.exists():
            ffprobe = str(candidate)
        else:
            raise RuntimeError("ffprobe was not found; install FFmpeg or provide it on PATH.")
    result = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=width,height,duration,r_frame_rate,avg_frame_rate:format=duration",
            "-of", "json", str(video_path),
        ],
        check=True, capture_output=True, text=True,
    )
    metadata = json.loads(result.stdout)
    streams = metadata.get("streams", [])
    if not streams:
        raise RuntimeError("The input file does not contain a video stream.")
    stream = streams[0]
    format_duration = metadata.get("format", {}).get("duration")
    duration = float(stream.get("duration") or format_duration or 0)
    rate = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "25/1"
    numerator, denominator = (float(part) for part in rate.split("/", 1))
    fps = numerator / denominator if denominator else 25
    return int(stream["width"]), int(stream["height"]), max(1, int(round(duration * fps)))


def probe_duration_frames(video_path: Path, ffmpeg_path: str) -> int:
    """Compatibility helper returning only the duration in frames."""
    return probe_video_info(video_path, ffmpeg_path)[2]


def build_ffmpeg_command(
    video_path: Path, output_path: Path, filter_expression: str, ffmpeg: str
) -> list[str]:
    return [
        ffmpeg, "-y", "-i", str(video_path),
        "-map", "0:v:0", "-map", "0:a?",
        "-vf", filter_expression,
        "-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0",
        "-c:a", "libopus", str(output_path),
    ]


def process_video(
    video_path: Path,
    output_path: Path | None = None,
    ffmpeg: str = "ffmpeg",
    dry_run: bool = False,
) -> Path:
    video_path = Path(video_path).expanduser().resolve()
    if not video_path.is_file():
        raise FileNotFoundError(video_path)
    requested_output = Path(output_path).expanduser().resolve() if output_path else None
    sidecar_path = Path(str(video_path) + ".zoom.json")
    sidecar = read_sidecar(video_path) if sidecar_path.exists() else {"events": []}

    if not sidecar.get("events"):
        output_path = requested_output or video_path.with_name(
            f"{video_path.stem}_zoomed{video_path.suffix}"
        )
        if output_path == video_path:
            raise ValueError("Output path must be different from the input video.")
        if dry_run:
            print(f"No zoom events; unchanged copy: {output_path}")
        else:
            shutil.copy2(video_path, output_path)
        return output_path

    output_path = requested_output or video_path.with_name(
        f"{video_path.stem}_zoomed.webm"
    )
    if output_path == video_path:
        raise ValueError("Output path must be different from the input video.")
    input_width, input_height, duration_frames = probe_video_info(video_path, ffmpeg)
    viewport = sidecar.get("viewport", {})
    if int(viewport.get("width", 0)) != input_width or int(viewport.get("height", 0)) != input_height:
        raise ValueError(
            "Sidecar viewport must match the input video resolution "
            f"({input_width}x{input_height})."
        )
    filter_expression = build_zoompan_filter(sidecar, duration_frames)
    command = build_ffmpeg_command(video_path, output_path, filter_expression, ffmpeg)
    if dry_run:
        print(" ".join(shlex_quote(part) for part in command))
        return output_path

    subprocess.run(command, check=True)
    return output_path


def shlex_quote(value: str) -> str:
    """Quote command arguments for readable dry-run output."""
    import shlex
    return shlex.quote(value)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    args = parser.parse_args()
    try:
        output = process_video(args.video, args.output, args.ffmpeg, args.dry_run)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    if not args.dry_run:
        print(f"Processed video saved: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

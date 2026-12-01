import json
from pathlib import Path

import pytest

from apply_zoom import (
    ZoomPair,
    build_zoom_pairs,
    build_zoompan_filter,
    clamp_crop_coordinate,
    seconds_to_frames,
)


def sample_sidecar(events):
    return {
        "viewport": {"width": 1280, "height": 720},
        "fps": 25,
        "zoom_factor": 2.0,
        "ramp_sec": 0.5,
        "events": events,
    }


def test_ramp_frame_calculation():
    assert seconds_to_frames(0.5, 25) == 13
    assert seconds_to_frames(3.0, 25) == 75


def test_coordinate_clamping_expression_uses_frame_bounds():
    expression = clamp_crop_coordinate(2, 1280, 2.0)
    assert expression == "min(max(2.000000-1280/(2*zoom),0),1280-1280/zoom)"


def test_multiple_zoom_pairs_are_parsed():
    events = [
        {"t": 1, "x": 100, "y": 120, "type": "in"},
        {"t": 3, "x": 100, "y": 120, "type": "out"},
        {"t": 5, "x": 900, "y": 600, "type": "in"},
        {"t": 7, "x": 900, "y": 600, "type": "out"},
    ]
    assert build_zoom_pairs(events, 25, 250) == [
        ZoomPair(25, 75, 100, 120),
        ZoomPair(125, 175, 900, 600),
    ]


def test_open_ended_zoom_holds_to_end_and_still_has_ramp():
    sidecar = sample_sidecar([{"t": 1, "x": 640, "y": 360, "type": "in"}])
    expression = build_zoompan_filter(sidecar, duration_frames=250)
    assert "on-25" in expression
    assert r"lt(on\,38)" in expression
    assert "2.000000" in expression


def test_legacy_sidecar_without_type_alternates_in_out():
    events = [
        {"t": 1, "x": 20, "y": 30},
        {"t": 2, "x": 20, "y": 30},
    ]
    assert build_zoom_pairs(events, 25, 100) == [
        ZoomPair(25, 50, 20, 30)
    ]


def test_zoom_out_without_zoom_in_is_rejected():
    with pytest.raises(ValueError, match="no preceding"):
        build_zoom_pairs([{"t": 1, "x": 0, "y": 0, "type": "out"}], 25, 100)


def test_overlapping_zoom_pairs_are_rejected():
    events = [
        {"t": 1, "x": 0, "y": 0, "type": "in"},
        {"t": 2, "x": 0, "y": 0, "type": "in"},
    ]
    with pytest.raises(ValueError, match="must not overlap"):
        build_zoom_pairs(events, 25, 100)


def test_filter_has_zoompan_output_dimensions():
    sidecar = sample_sidecar([
        {"t": 1, "x": 640, "y": 360, "type": "in"},
        {"t": 3, "x": 640, "y": 360, "type": "out"},
    ])
    expression = build_zoompan_filter(sidecar, duration_frames=150)
    assert expression.startswith("zoompan=")
    assert "s=1280x720:fps=25" in expression
    assert "cos(PI" in expression


def test_missing_sidecar_copies_video_unchanged(tmp_path):
    from apply_zoom import process_video

    source = tmp_path / "input.webm"
    output = tmp_path / "output.webm"
    source.write_bytes(b"recorded-video")
    process_video(source, output_path=output)
    assert output.read_bytes() == source.read_bytes()


def test_empty_sidecar_copies_video_unchanged(tmp_path):
    from apply_zoom import process_video

    source = tmp_path / "input.webm"
    output = tmp_path / "output.webm"
    source.write_bytes(b"recorded-video")
    Path(str(source) + ".zoom.json").write_text(
        '{"events": []}', encoding="utf-8"
    )
    process_video(source, output_path=output)
    assert output.read_bytes() == source.read_bytes()


def test_sidecar_is_read_from_video_suffix(tmp_path):
    from apply_zoom import read_sidecar

    video = tmp_path / "recording.webm"
    sidecar_path = Path(str(video) + ".zoom.json")
    expected = {"events": [{"t": 1, "x": 2, "y": 3, "type": "in"}]}
    sidecar_path.write_text(json.dumps(expected), encoding="utf-8")
    assert read_sidecar(video) == expected


def test_event_timestamps_must_be_ordered():
    events = [
        {"t": 2, "x": 0, "y": 0, "type": "in"},
        {"t": 1, "x": 0, "y": 0, "type": "out"},
    ]
    with pytest.raises(ValueError, match="ordered by timestamp"):
        build_zoom_pairs(events, 25, 100)


def test_zoom_crop_expression_is_clamped_at_edges():
    sidecar = sample_sidecar([
        {"t": 0, "x": 0, "y": 0, "type": "in"},
        {"t": 2, "x": 0, "y": 0, "type": "out"},
    ])
    expression = build_zoompan_filter(sidecar, duration_frames=100)
    assert r"min(max(0.000000-1280/(2*zoom)\,0)\,1280-1280/zoom)" in expression


def test_sidecar_resolution_is_required_to_match_input(monkeypatch, tmp_path):
    import apply_zoom

    source = tmp_path / "input.webm"
    source.write_bytes(b"video")
    Path(str(source) + ".zoom.json").write_text(
        json.dumps(sample_sidecar([
            {"t": 0.5, "x": 20, "y": 30, "type": "in"}
        ])),
        encoding="utf-8",
    )
    monkeypatch.setattr(apply_zoom, "probe_video_info", lambda *_: (1920, 1080, 100))
    with pytest.raises(ValueError, match="must match the input video resolution"):
        apply_zoom.process_video(source, output_path=tmp_path / "out.webm")


def test_no_events_preserve_original_extension(tmp_path):
    from apply_zoom import process_video

    source = tmp_path / "input.mp4"
    source.write_bytes(b"mp4-data")
    output = process_video(source)
    assert output.name == "input_zoomed.mp4"
    assert output.read_bytes() == source.read_bytes()

@pytest.mark.skipif(
    __import__("shutil").which("ffmpeg") is None
    or __import__("shutil").which("ffprobe") is None,
    reason="FFmpeg and ffprobe are required for this integration test.",
)
def test_real_ffmpeg_processes_zoomed_video(tmp_path):
    import subprocess
    from apply_zoom import process_video, probe_video_info

    source = tmp_path / "real_input.webm"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1.2",
            "-c:v", "libvpx-vp9", "-crf", "40", "-b:v", "0",
            str(source),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    sidecar = sample_sidecar([
        {"t": 0.2, "x": 160, "y": 90, "type": "in"},
        {"t": 0.8, "x": 160, "y": 90, "type": "out"},
    ])
    sidecar["viewport"] = {"width": 320, "height": 180}
    sidecar["ramp_sec"] = 0.1
    Path(str(source) + ".zoom.json").write_text(
        json.dumps(sidecar), encoding="utf-8"
    )

    output = process_video(source)

    assert output.is_file()
    assert output.stat().st_size > 0
    assert output != source
    assert probe_video_info(output, "ffmpeg") == (320, 180, 30)


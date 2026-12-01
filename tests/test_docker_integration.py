from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_docker_image_installs_ffmpeg_and_copies_processor():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ffmpeg" in dockerfile
    assert "apply_zoom.py" in dockerfile


def test_service_persists_processed_video_url():
    service = (ROOT / "web_service.py").read_text(encoding="utf-8")
    assert "processed_video_url" in service
    assert "process_company_video(company_name)" in service
    assert "zoom_sidecar" in service

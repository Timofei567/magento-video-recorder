from make_video_links import generate_link_token


def test_token_is_64_character_hex_hmac():
    token = generate_link_token(123, "test-secret")
    assert len(token) == 64
    int(token, 16)


def test_token_does_not_expose_sequential_id():
    token = generate_link_token(123, "test-secret")
    assert "123" not in token


def test_different_ids_have_different_tokens():
    assert generate_link_token(122, "secret") != generate_link_token(123, "secret")


def test_different_secrets_have_different_tokens():
    assert generate_link_token(123, "secret-a") != generate_link_token(123, "secret-b")


def test_missing_secret_is_rejected():
    import pytest
    with pytest.raises(ValueError):
        generate_link_token(123, "")


def test_service_has_watch_routes_and_opaque_lookup():
    from pathlib import Path
    service = (Path(__file__).resolve().parents[1] / "web_service.py").read_text(encoding="utf-8")
    assert '@app.get("/watch")' in service
    assert '@app.post("/watch_progress")' in service
    assert "WHERE c.link_token = %s" in service
    assert "video_opened = GREATEST(video_opened, %s)" in service


def test_player_tracks_actual_playback_and_end_screen():
    from pathlib import Path
    service = (Path(__file__).resolve().parents[1] / "web_service.py").read_text(encoding="utf-8")
    assert 'player.addEventListener("playing", startClock)' in service
    assert 'player.addEventListener("seeking", stopClock)' in service
    assert 'window.addEventListener("pagehide", report)' in service
    assert "navigator.sendBeacon" in service
    assert "Try our Demo Shop" in service


def test_schema_has_token_and_longest_view_columns():
    from pathlib import Path
    schema = (Path(__file__).resolve().parents[1] / "schema.sql").read_text(encoding="utf-8")
    assert "link_token TEXT" in schema
    assert "video_opened INTEGER NOT NULL DEFAULT 0" in schema

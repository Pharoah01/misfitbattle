import asyncio
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

from backend.submissions.services.renderer import (
    HTMLRenderer,
    RenderError,
    RenderTimeoutError,
)


@pytest.fixture
def renderer(tmp_path: Path) -> HTMLRenderer:
    return HTMLRenderer(media_root=str(tmp_path / "media"), no_sandbox=True)


def test_default_output_writes_under_media_root_submission_renders_and_returns_relative_path(
    tmp_path: Path,
):
    media_root = tmp_path / "media"
    renderer = HTMLRenderer(media_root=str(media_root), no_sandbox=True)

    rel_path = renderer.render_submission_sync(
        html_code="<div></div>",
        css_code="body{margin:0;background:#62306d}",
        challenge_name="daily_1",
        user_email="user@example.com",
        submission_id="sub_99",
    )

    assert rel_path == "submission_renders/render_daily_1_user_example_com_sub_99.png"
    assert (media_root / rel_path).is_file()


def test_missing_submission_id_generates_unique_uuid_filenames(tmp_path: Path):
    media_root = tmp_path / "media"
    renderer = HTMLRenderer(media_root=str(media_root), no_sandbox=True)

    f1 = HTMLRenderer.generate_filename(challenge_name="c1", user_email="a@b.com")
    f2 = HTMLRenderer.generate_filename(challenge_name="c1", user_email="a@b.com")

    assert f1 != f2
    assert f1.startswith("render_c1_a_b_com_")
    assert f2.startswith("render_c1_a_b_com_")


def test_render_submission_sync_raises_clear_error_inside_running_event_loop(
    renderer: HTMLRenderer,
):
    async def call_sync_inside_async():
        with pytest.raises(RenderError, match="cannot be called from an active event loop"):
            renderer.render_submission_sync(html_code="<div></div>")

    asyncio.run(call_sync_inside_async())


def test_malformed_nested_tags_do_not_corrupt_sanitizer_state(renderer: HTMLRenderer):
    malformed = (
        "<script><div>evil()</script>"
        "<marquee><span>scrolling</span>"
        "<div class='valid'>Preserved</div>"
    )
    clean_html, _ = renderer.sanitize_submission(malformed)

    assert "evil()" not in clean_html
    assert "<script" not in clean_html
    assert "<marquee" not in clean_html
    assert '<div class="valid">Preserved</div>' in clean_html


def test_malformed_css_parse_errors_are_rejected_explicitly(renderer: HTMLRenderer):
    with pytest.raises(RenderError, match="Malformed CSS syntax"):
        renderer.sanitize_submission("<div></div>", "div { width: 100px; background: 'unclosed }")

    with pytest.raises(RenderError, match="Malformed CSS syntax"):
        renderer.sanitize_submission('<div style="color: \'unterminated"></div>')


def test_filesystem_mkdir_failure_raises_render_error(tmp_path: Path):
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("file")

    renderer = HTMLRenderer(
        media_root=str(blocking_file),
        no_sandbox=True,
    )

    with pytest.raises(RenderError, match="Failed to prepare render output directory"):
        renderer.render_submission_sync(html_code="<div></div>")


def test_input_validation_rejects_invalid_viewport_and_deadline():
    with pytest.raises(ValueError, match="Viewport dimensions"):
        HTMLRenderer(viewport_size=(0, 300))

    with pytest.raises(ValueError, match="Viewport dimensions"):
        HTMLRenderer(viewport_size=(400, -10))

    with pytest.raises(ValueError, match="total_deadline_seconds"):
        HTMLRenderer(total_deadline_seconds=0)

    with pytest.raises(ValueError, match="total_deadline_seconds"):
        HTMLRenderer(total_deadline_seconds=float("inf"))


def test_full_html_document_wrapper_tags_preserve_inner_content(renderer: HTMLRenderer):
    full_doc = (
        "<!DOCTYPE html>"
        "<html>"
        "<head><style>body{margin:0;background:#62306d}</style></head>"
        "<body><div>Hello</div></body>"
        "</html>"
    )
    clean_html, _ = renderer.sanitize_submission(full_doc)

    assert "<style>body{margin:0;background:#62306d}</style>" in clean_html
    assert "<div>Hello</div>" in clean_html
    assert "<html" not in clean_html
    assert "<body" not in clean_html


def test_disallowed_void_tags_do_not_drop_subsequent_content(renderer: HTMLRenderer):
    html_with_voids = (
        "<img src='http://evil.com/x.png'>"
        "<input type='text' value='secret'>"
        "<meta http-equiv='refresh' content='0'>"
        "<link rel='stylesheet' href='http://evil.com/a.css'>"
        "<div class='box'>Visible</div>"
    )
    clean_html, _ = renderer.sanitize_submission(html_with_voids)

    assert "<img" not in clean_html
    assert "<input" not in clean_html
    assert "<meta" not in clean_html
    assert "<link" not in clean_html
    assert '<div class="box">Visible</div>' in clean_html


def test_css_sanitizer_allows_custom_properties_and_strips_urls_and_imports(
    renderer: HTMLRenderer,
):
    css_code = (
        "@import 'https://evil.com/leak.css';"
        ":root { --bg: #62306d; --fg: #f7ec7d; }"
        "body { margin: 0; background: var(--bg); }"
        "div { width: 100px; height: 100px; background: var(--fg); background-image: url('http://evil.com/a.png'); }"
    )
    _, clean_css = renderer.sanitize_submission("<div></div>", css_code)

    assert "@import" not in clean_css
    assert "url(" not in clean_css
    assert "--bg:#62306d" in clean_css
    assert "var(--bg)" in clean_css
    assert "var(--fg)" in clean_css


def test_async_render_submission_with_separate_html_and_css(
    tmp_path: Path,
):
    media_root = tmp_path / "media"
    renderer = HTMLRenderer(media_root=str(media_root), no_sandbox=True)
    html_code = "<div></div>"
    css_code = (
        ":root{--c:#f7ec7d}"
        "body{margin:0;background:#62306d}"
        "div{width:100px;height:100px;background:var(--c)}"
    )

    rel_str = asyncio.run(
        renderer.render_submission(
            html_code=html_code,
            css_code=css_code,
            challenge_name="Battle 1",
            user_email=None,
            submission_id="sub_55",
            user_id="9",
        )
    )
    out_path = media_root / rel_str

    assert rel_str == "submission_renders/render_Battle_1_9_sub_55.png"
    assert out_path.is_file()

    with Image.open(out_path) as img:
        assert img.size == (400, 300)
        arr = np.asarray(img)
        assert tuple(arr[10, 10][:3]) == (247, 236, 125)
        assert tuple(arr[200, 300][:3]) == (98, 48, 109)


def test_failed_render_preserves_existing_destination_file_and_cleans_temp(
    tmp_path: Path,
    renderer: HTMLRenderer,
):
    existing_dest = tmp_path / "existing.png"
    original_bytes = b"ORIGINAL_VALID_PNG_BYTES"
    existing_dest.write_bytes(original_bytes)

    with patch.object(
        HTMLRenderer,
        "_build_document",
        side_effect=OSError("simulated render failure"),
    ):
        with pytest.raises(RenderError, match="Failed to render submission"):
            renderer.render_submission_sync(
                html_code="<div></div>",
                css_code="div{width:10px;height:10px;background:#000}",
                output_path=str(existing_dest),
            )

    assert existing_dest.read_bytes() == original_bytes
    assert list(tmp_path.glob(".tmp_render_*")) == []


def test_expired_deadline_raises_render_timeout_before_browser_launch(tmp_path: Path):
    tiny_deadline_renderer = HTMLRenderer(
        total_deadline_seconds=0.00001,
        media_root=str(tmp_path / "media"),
        no_sandbox=True,
    )
    dest = tmp_path / "timeout.png"

    with pytest.raises(RenderTimeoutError):
        tiny_deadline_renderer.render_submission_sync(
            html_code="<div></div>",
            css_code="body{background:#112233}",
            output_path=str(dest),
        )

    assert not dest.exists()
    assert list(tmp_path.glob(".tmp_render_*")) == []


def test_concurrent_async_renders_on_shared_warm_renderer_do_not_collide(tmp_path: Path):
    media_root = tmp_path / "media"

    async def run_concurrent():
        async with HTMLRenderer(media_root=str(media_root), no_sandbox=True) as shared:
            task_1 = shared.render_submission(
                html_code="<div></div>",
                css_code="body{margin:0;background:#ff0000}",
                challenge_name="daily",
                user_email="player@example.com",
                submission_id="1001",
            )
            task_2 = shared.render_submission(
                html_code="<div></div>",
                css_code="body{margin:0;background:#00ff00}",
                challenge_name="daily",
                user_email="player@example.com",
                submission_id="1002",
            )
            return await asyncio.gather(task_1, task_2)

    rel_1, rel_2 = asyncio.run(run_concurrent())

    assert rel_1 == "submission_renders/render_daily_player_example_com_1001.png"
    assert rel_2 == "submission_renders/render_daily_player_example_com_1002.png"

    with Image.open(media_root / rel_1) as img1, Image.open(media_root / rel_2) as img2:
        assert tuple(np.asarray(img1)[5, 5][:3]) == (255, 0, 0)
        assert tuple(np.asarray(img2)[5, 5][:3]) == (0, 255, 0)

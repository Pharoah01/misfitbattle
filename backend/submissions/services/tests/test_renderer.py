import asyncio
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

from backend.submissions.services.renderer import (
    HTMLRenderer,
    RenderError,
    RenderSizeError,
    RenderTimeoutError,
    RenderValidationError,
)


@pytest.fixture
def renderer(tmp_path: Path) -> HTMLRenderer:
    return HTMLRenderer(media_root=str(tmp_path / "media"), no_sandbox=True)


def test_sanitizer_preserves_html_entities_and_quoted_attributes_without_reintroducing_tags(
    renderer: HTMLRenderer,
):
    tricky = (
        '<div id="box" class="a b" title="</div><script>evil()</script>">'
        "&lt;img src=x onerror=alert(1)&gt;"
        "&#60;iframe src=http://evil.com&#62;"
        "</div>"
    )
    clean_html, _ = renderer.sanitize_submission(tricky)

    assert "title=" not in clean_html
    assert "<script>" not in clean_html
    assert "<img" not in clean_html
    assert "<iframe" not in clean_html
    assert "&lt;img src=x onerror=alert(1)&gt;" in clean_html
    assert 'id="box"' in clean_html
    assert 'class="a b"' in clean_html


def test_process_wide_semaphore_caps_concurrent_renders_and_times_out_cleanly(
    tmp_path: Path,
):
    media_root = tmp_path / "media"

    async def run_process_cap():
        acquired = 0
        while HTMLRenderer._PROCESS_SEMAPHORE.acquire(blocking=False):
            acquired += 1
        try:
            r = HTMLRenderer(
                media_root=str(media_root),
                total_deadline_seconds=0.15,
                no_sandbox=True,
            )
            with pytest.raises(RenderTimeoutError, match="process render slot"):
                await r.render_submission(
                    html_code="<div></div>",
                    css_code="body{background:#112233}",
                    submission_id="proc_cap_1",
                )
        finally:
            for _ in range(acquired):
                HTMLRenderer._PROCESS_SEMAPHORE.release()

    asyncio.run(run_process_cap())


def test_queued_render_behind_loop_semaphore_times_out_cleanly_without_unawaited_warning(
    tmp_path: Path,
):
    media_root = tmp_path / "media"

    async def run_queue_timeout():
        async with HTMLRenderer(
            media_root=str(media_root),
            max_concurrent_renders=1,
            total_deadline_seconds=0.15,
            no_sandbox=True,
        ) as shared:
            sem = shared._get_loop_semaphore()
            await sem.acquire()
            try:
                with pytest.raises(RenderTimeoutError, match="render queue"):
                    await shared.render_submission(
                        html_code="<div></div>",
                        css_code="body{background:#112233}",
                        submission_id="queued_1",
                    )
            finally:
                sem.release()

    asyncio.run(run_queue_timeout())


def test_style_inside_script_or_textarea_is_stripped_by_nh3_first(
    renderer: HTMLRenderer,
):
    payload = (
        "<script><style>body{background:#ff0000 !important}</style></script>"
        "<textarea><style>div{background:#00ff00 !important}</style></textarea>"
        "<noscript><style>p{color:red}</style></noscript>"
        "<div>Clean</div>"
    )
    clean_html, _ = renderer.sanitize_submission(payload)

    assert "<style>" not in clean_html
    assert "#ff0000" not in clean_html
    assert "#00ff00" not in clean_html
    assert "<div>Clean</div>" in clean_html


def test_inline_style_attributes_with_single_double_or_unquoted_values_are_sanitized(
    renderer: HTMLRenderer,
):
    mixed_quotes = (
        "<div style='background: url(http://evil.com/x.png); color: red;'>A</div>"
        '<div style="width: 50px; background-image: url(data:image/png;base64,AA);">B</div>'
        "<div style=height:20px>C</div>"
    )
    clean_html, _ = renderer.sanitize_submission(mixed_quotes)

    assert "url(" not in clean_html
    assert 'style="color: red"' in clean_html
    assert 'style="width: 50px"' in clean_html
    assert 'style="height: 20px"' in clean_html


def test_css_style_breakout_sequence_is_escaped_and_cannot_inject_html(
    renderer: HTMLRenderer,
):
    payload_css = 'div::before { content: "</style><script>alert(1)</script><div id=injected>"; background: #ff0000; }'
    _, clean_css = renderer.sanitize_submission("<div></div>", payload_css)

    assert "</style>" not in clean_css.lower()
    assert "\\00003c/style>" in clean_css
    assert "<script>" not in clean_css

    inline_style_block_html = (
        '<style>div::after{content:"</STYLE><iframe src=http://evil.com></iframe>";}</style><div></div>'
    )
    sanitized_dom, _ = renderer.sanitize_submission(inline_style_block_html)
    assert sanitized_dom.lower().count("</style>") == 1
    assert "<iframe" not in sanitized_dom.lower()


def test_deterministic_filename_for_submission_id_avoids_orphaned_retry_files(
    tmp_path: Path,
):
    media_root = tmp_path / "media"
    renderer = HTMLRenderer(media_root=str(media_root), no_sandbox=True)

    rel_attempt_1 = renderer.render_submission_sync(
        html_code="<div></div>",
        css_code="body{margin:0;background:#ff0000}",
        challenge_name="c1",
        user_email="a@b.com",
        submission_id="sub_42",
    )
    rel_attempt_2 = renderer.render_submission_sync(
        html_code="<div></div>",
        css_code="body{margin:0;background:#00ff00}",
        challenge_name="c1",
        user_email="a@b.com",
        submission_id="sub_42",
    )

    assert rel_attempt_1 == "submission_renders/render_c1_a_b_com_sub_42.png"
    assert rel_attempt_1 == rel_attempt_2
    render_dir = media_root / "submission_renders"
    png_files = list(render_dir.glob("*.png"))
    assert len(png_files) == 1
    with Image.open(png_files[0]) as img:
        assert tuple(np.asarray(img)[5, 5][:3]) == (0, 255, 0)


def test_output_path_escaping_media_root_raises_validation_error(
    tmp_path: Path,
):
    media_root = tmp_path / "media"
    media_root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    renderer = HTMLRenderer(media_root=str(media_root), no_sandbox=True)

    with pytest.raises(RenderValidationError, match="escapes MEDIA_ROOT"):
        renderer.render_submission_sync(
            html_code="<div></div>",
            output_path=str(outside_dir / "escape.png"),
            return_relative=True,
        )


def test_output_exceeding_max_output_bytes_raises_render_size_error_and_preserves_prior_render(
    tmp_path: Path,
):
    media_root = tmp_path / "media"
    normal_renderer = HTMLRenderer(media_root=str(media_root), no_sandbox=True)
    rel_path = normal_renderer.render_submission_sync(
        html_code="<div></div>",
        css_code="body{margin:0;background:#62306d}",
        challenge_name="c1",
        submission_id="s1",
    )
    existing_file = media_root / rel_path
    original_bytes = existing_file.read_bytes()

    tiny_cap_renderer = HTMLRenderer(
        media_root=str(media_root),
        max_output_bytes=10,
        no_sandbox=True,
    )

    with pytest.raises(RenderSizeError, match="exceeds limit"):
        tiny_cap_renderer.render_submission_sync(
            html_code="<div></div>",
            css_code="body{margin:0;background:#000000}",
            challenge_name="c1",
            submission_id="s1",
        )

    assert existing_file.read_bytes() == original_bytes
    render_dir = media_root / "submission_renders"
    assert list(render_dir.glob(".tmp_render_*")) == []


def test_malformed_css_parse_errors_raise_validation_error(renderer: HTMLRenderer):
    with pytest.raises(RenderValidationError, match="Malformed CSS syntax"):
        renderer.sanitize_submission("<div></div>", "div { width: 100px; background: 'unclosed }")

    with pytest.raises(RenderValidationError, match="Malformed CSS syntax"):
        renderer.sanitize_submission('<div style="color: \'unterminated"></div>')


def test_render_submission_sync_raises_clear_error_inside_running_event_loop(
    renderer: HTMLRenderer,
):
    async def call_sync_inside_async():
        with pytest.raises(RenderError, match="cannot be called from an active event loop"):
            renderer.render_submission_sync(html_code="<div></div>")

    asyncio.run(call_sync_inside_async())


def test_failed_render_preserves_existing_destination_file_and_cleans_temp(
    tmp_path: Path,
):
    media_root = tmp_path / "media"
    media_root.mkdir()
    renderer = HTMLRenderer(media_root=str(media_root), no_sandbox=True)

    existing_dest = media_root / "existing.png"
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
    assert list(media_root.glob(".tmp_render_*")) == []


def test_concurrent_async_renders_on_shared_warm_renderer_do_not_collide(tmp_path: Path):
    media_root = tmp_path / "media"

    async def run_concurrent():
        async with HTMLRenderer(
            media_root=str(media_root),
            max_concurrent_renders=2,
            no_sandbox=True,
        ) as shared:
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

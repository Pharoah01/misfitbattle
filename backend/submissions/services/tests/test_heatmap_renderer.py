from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from backend.submissions.services.heatmap_client import (
    HeatmapAPIError,
    HeatmapComparisonClient,
    HeatmapConfig,
)
from backend.submissions.services.renderer import (
    CSSBattleRenderer,
    RenderError,
    RenderTimeoutError,
)


def save_solid_image(
    path: Path,
    size: tuple[int, int] = (400, 300),
    color: tuple[int, ...] = (25, 25, 25),
    mode: str = "RGB",
    fmt: str = "PNG",
) -> Path:
    img = Image.new(mode, size, color)
    img.save(path, format=fmt)
    return path


def save_circle_target(
    path: Path,
    size: tuple[int, int] = (400, 300),
    bg: tuple[int, int, int] = (98, 48, 109),
    fg: tuple[int, int, int] = (247, 236, 125),
    radius_offset: int = 0,
) -> Path:
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    cx, cy = size[0] // 2, size[1] // 2
    r = 75 + radius_offset
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fg)
    img.save(path, format="PNG")
    return path


@pytest.fixture(scope="module")
def warm_renderer():
    with CSSBattleRenderer() as renderer:
        yield renderer


@pytest.fixture
def client() -> HeatmapComparisonClient:
    return HeatmapComparisonClient()


def test_generate_filename_handles_missing_email_and_unique_submission_ids():
    f1 = CSSBattleRenderer.generate_filename(
        challenge_name="Target #1",
        user_email=None,
        submission_id="sub_001",
        user_id="42",
    )
    f2 = CSSBattleRenderer.generate_filename(
        challenge_name="Target #1",
        user_email=None,
        submission_id="sub_002",
        user_id="42",
    )
    f_anon = CSSBattleRenderer.generate_filename(
        challenge_name="Target #1",
        user_email="",
        submission_id="sub_003",
        user_id=None,
    )

    assert f1 == "render_Target_1_42_sub_001.png"
    assert f2 == "render_Target_1_42_sub_002.png"
    assert f1 != f2
    assert f_anon == "render_Target_1_anonymous_sub_003.png"


def test_css_aware_sanitizer_strips_imports_urls_and_script_tags(
    warm_renderer: CSSBattleRenderer,
):
    dirty = (
        "<style>"
        "@import 'https://evil.com/leak.css';"
        "body { background: url('https://evil.com/track.png') #62306d; }"
        "div { width: 100px; height: expression(alert(1)); background: #f7ec7d; }"
        "</style>"
        "<script>fetch('http://127.0.0.1')</script>"
        "<img src='http://169.254.169.254/latest/meta-data/'>"
        "<div style=\"color: red; background-image: url(data:image/png;base64,AAAA);\">ok</div>"
    )
    cleaned = warm_renderer.sanitize_html_and_css(dirty)

    assert "@import" not in cleaned
    assert "url(" not in cleaned
    assert "expression" not in cleaned
    assert "<script" not in cleaned
    assert "<img" not in cleaned
    assert "#62306d" in cleaned
    assert "#f7ec7d" in cleaned
    assert "color: red" in cleaned


def test_repeat_submissions_produce_distinct_render_and_diff_files(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
):
    media_root = tmp_path / "media"
    renders_dir = media_root / "renders"
    renders_dir.mkdir(parents=True)

    ref = save_solid_image(media_root / "ref.png", color=(98, 48, 109))

    out_1 = warm_renderer.render_submission(
        html_code="<style>body{background:#111111}</style>",
        output_path=str(renders_dir),
        challenge_name="battle_1",
        user_email=None,
        submission_id="101",
        user_id="7",
    )
    out_2 = warm_renderer.render_submission(
        html_code="<style>body{background:#62306d}</style>",
        output_path=str(renders_dir),
        challenge_name="battle_1",
        user_email=None,
        submission_id="102",
        user_id="7",
    )

    assert Path(out_1).name == "render_battle_1_7_101.png"
    assert Path(out_2).name == "render_battle_1_7_102.png"
    assert Path(out_1).is_file()
    assert Path(out_2).is_file()

    client = HeatmapComparisonClient(config=HeatmapConfig(media_root=media_root))
    score_1, diff_rel_1 = client.compare_submission(
        "battle_1", "7", out_1, str(ref), submission_id="101"
    )
    score_2, diff_rel_2 = client.compare_submission(
        "battle_1", "7", out_2, str(ref), submission_id="102"
    )

    assert diff_rel_1 == "renders/diff_render_battle_1_7_101.png"
    assert diff_rel_2 == "renders/diff_render_battle_1_7_102.png"
    assert (media_root / diff_rel_1).is_file()
    assert (media_root / diff_rel_2).is_file()
    assert score_2 == 1.0
    assert score_1 < score_2


def test_total_deadline_timeout_cleans_up_partial_files(tmp_path: Path):
    expired_renderer = CSSBattleRenderer(total_deadline_seconds=0.0001)
    dest = tmp_path / "timed_out.png"

    with pytest.raises(RenderTimeoutError):
        expired_renderer.render_submission(
            "<style>body{background:#123456}</style>",
            str(dest),
        )

    assert not dest.exists()
    assert list(tmp_path.glob(".tmp_render_*")) == []


def test_invalid_executable_path_raises_render_error(tmp_path: Path):
    broken_renderer = CSSBattleRenderer(executable_path="/nonexistent/path/to/chrome")
    with pytest.raises(RenderError, match="Failed to launch Chromium"):
        broken_renderer.render_submission(
            "<style>body{background:#000}</style>",
            str(tmp_path / "out.png"),
        )


def test_bit_exact_and_inverted_images(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_circle_target(tmp_path / "ref.png")
    sub_exact = save_circle_target(tmp_path / "sub_exact.png")
    sub_inv = save_solid_image(tmp_path / "sub_inv.png", color=(255, 255, 255))
    ref_black = save_solid_image(tmp_path / "ref_black.png", color=(0, 0, 0))

    score_exact, diff_exact = client.compare_submission(
        "battle_1", "player1", str(sub_exact), str(ref)
    )
    score_inv, _ = client.compare_submission(
        "battle_1", "player1", str(sub_inv), str(ref_black)
    )

    assert score_exact == 1.0
    assert Path(diff_exact).is_file()
    assert score_inv < 0.01


def test_transparent_canvas_cannot_exploit_white_target(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(255, 255, 255), mode="RGB")
    blank = save_solid_image(tmp_path / "blank.png", color=(0, 0, 0, 0), mode="RGBA")

    score, _ = client.compare_submission("battle_1", "player1", str(blank), str(ref))
    assert score < 0.70


def test_aspect_ratio_mismatch_and_oversized_or_corrupt_images_fail_safely(tmp_path: Path):
    client = HeatmapComparisonClient(config=HeatmapConfig(max_image_pixels=50_000))
    ref = save_solid_image(tmp_path / "ref.png", size=(200, 150))
    wrong_aspect = save_solid_image(tmp_path / "aspect.png", size=(300, 150))
    too_big = save_solid_image(tmp_path / "big.png", size=(400, 300))
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"\x89PNG\r\n\x1a\nbad_header")

    with pytest.raises(HeatmapAPIError, match="do not match target"):
        client.compare_submission("battle_1", "player1", str(wrong_aspect), str(ref))

    with pytest.raises(HeatmapAPIError, match="exceeds pixel limit"):
        client.compare_submission("battle_1", "player1", str(too_big), str(ref))

    with pytest.raises(HeatmapAPIError, match="Image comparison failed"):
        client.compare_submission("battle_1", "player1", str(corrupt), str(ref))

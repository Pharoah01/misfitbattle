from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from heatmap_client import HeatmapAPIError, HeatmapComparisonClient, HeatmapConfig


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


@pytest.fixture
def client() -> HeatmapComparisonClient:
    return HeatmapComparisonClient()


def test_config_validates_weight_sum_and_bounds():
    with pytest.raises(ValueError, match="weights must sum to 1.0"):
        HeatmapConfig(pixel_weight=0.90)

    with pytest.raises(ValueError, match="max_image_pixels"):
        HeatmapConfig(max_image_pixels=0)

    with pytest.raises(ValueError, match="coarse_divisor"):
        HeatmapConfig(coarse_divisor=0)

    with pytest.raises(ValueError, match="aa_tolerance"):
        HeatmapConfig(aa_tolerance=-1.0)


def test_bit_exact_match_returns_perfect_score_and_clean_dimmed_diff(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_circle_target(tmp_path / "ref.png")
    sub = save_circle_target(tmp_path / "sub.png")

    score, diff_path_str = client.compare_submission("battle_1", "player1", str(sub), str(ref))
    diff_path = Path(diff_path_str)

    assert score == 1.0
    assert diff_path.exists()
    assert diff_path.suffix == ".png"

    with Image.open(diff_path) as diff_img, Image.open(sub) as sub_img:
        assert diff_img.size == sub_img.size
        assert diff_img.format == "PNG"
        expected_dimmed = (np.asarray(sub_img, dtype=np.float32) * 0.45).astype(np.uint8)
        actual_diff = np.asarray(diff_img, dtype=np.uint8)
        np.testing.assert_allclose(actual_diff, expected_dimmed, atol=1)


def test_submission_id_produces_collision_safe_filename_and_media_root_relative_path(
    tmp_path: Path,
):
    media_root = tmp_path / "media"
    submissions_dir = media_root / "submissions" / "battle_1"
    submissions_dir.mkdir(parents=True)

    ref = save_circle_target(media_root / "targets" / "ref.png" if False else tmp_path / "ref.png")
    sub = save_circle_target(submissions_dir / "render.png")

    cfg = HeatmapConfig(media_root=media_root)
    client = HeatmapComparisonClient(config=cfg)

    score_a, rel_a = client.compare_submission(
        "battle_1", "player1", str(sub), str(ref), submission_id="sub_101"
    )
    score_b, rel_b = client.compare_submission(
        "battle_1", "player1", str(sub), str(ref), submission_id="sub_102"
    )

    assert score_a == 1.0
    assert score_b == 1.0
    assert rel_a == "submissions/battle_1/diff_sub_101_render.png"
    assert rel_b == "submissions/battle_1/diff_sub_102_render.png"
    assert (media_root / rel_a).is_file()
    assert (media_root / rel_b).is_file()


def test_diff_outside_media_root_raises_error(tmp_path: Path):
    media_root = tmp_path / "media"
    media_root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    ref = save_solid_image(outside_dir / "ref.png")
    sub = save_solid_image(outside_dir / "sub.png")

    client = HeatmapComparisonClient(config=HeatmapConfig(media_root=media_root))

    with pytest.raises(HeatmapAPIError, match="outside MEDIA_ROOT"):
        client.compare_submission("battle_1", "player1", str(sub), str(ref))


def test_completely_inverted_image_scores_near_zero(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(0, 0, 0))
    sub = save_solid_image(tmp_path / "sub.png", color=(255, 255, 255))

    score, _ = client.compare_submission("battle_1", "player1", str(sub), str(ref))
    assert score < 0.01


def test_subpixel_antialiasing_within_tolerance_scores_high_without_heatmap_noise(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref_path = save_circle_target(tmp_path / "ref.png")
    sub_path = tmp_path / "sub.png"

    with Image.open(ref_path) as ref_img:
        arr = np.asarray(ref_img, dtype=np.int16)
        rng = np.random.default_rng(seed=42)
        noise = rng.integers(-2, 3, size=arr.shape, dtype=np.int16)
        jittered = np.clip(arr + noise, 0, 255).astype(np.uint8)
        Image.fromarray(jittered, mode="RGB").save(sub_path, format="PNG")

    score, diff_path_str = client.compare_submission(
        "battle_1", "player1", str(sub_path), str(ref_path)
    )

    assert 0.99 <= score < 1.0

    with Image.open(diff_path_str) as diff_img:
        expected_dimmed = (jittered.astype(np.float32) * 0.45).astype(np.uint8)
        np.testing.assert_allclose(np.asarray(diff_img), expected_dimmed, atol=1)


def test_shifted_geometry_penalized_more_than_antialiasing(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_circle_target(tmp_path / "ref.png", radius_offset=0)
    shifted = save_circle_target(tmp_path / "sub.png", radius_offset=12)

    score, _ = client.compare_submission("battle_1", "player1", str(shifted), str(ref))
    assert score < 0.95


def test_subtle_hex_difference_renders_cyan_blue_band(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(25, 25, 25))
    sub = save_solid_image(tmp_path / "sub.png", color=(36, 36, 36))

    score, diff_path_str = client.compare_submission("battle_1", "player1", str(sub), str(ref))
    assert score < 0.90

    with Image.open(diff_path_str) as diff_img:
        mean_rgb = np.asarray(diff_img, dtype=np.float32).mean(axis=(0, 1))
        r, g, b = mean_rgb
        assert b > 150.0
        assert g > 120.0
        assert r < 40.0


def test_moderate_difference_renders_yellow_orange_band(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(20, 20, 20))
    sub = save_solid_image(tmp_path / "sub.png", color=(105, 105, 105))

    _, diff_path_str = client.compare_submission("battle_1", "player1", str(sub), str(ref))

    with Image.open(diff_path_str) as diff_img:
        mean_rgb = np.asarray(diff_img, dtype=np.float32).mean(axis=(0, 1))
        r, g, b = mean_rgb
        assert r > 190.0
        assert g > 160.0
        assert b < 40.0


def test_major_difference_and_blue_channel_mismatch_render_red_magenta_band(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(0, 0, 0))
    sub = save_solid_image(tmp_path / "sub.png", color=(0, 0, 255))

    _, diff_path_str = client.compare_submission("battle_1", "player1", str(sub), str(ref))

    with Image.open(diff_path_str) as diff_img:
        mean_rgb = np.asarray(diff_img, dtype=np.float32).mean(axis=(0, 1))
        r, g, b = mean_rgb
        assert r > 220.0
        assert g < 15.0
        assert b > 110.0


def test_transparent_canvas_cannot_exploit_white_target(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(255, 255, 255), mode="RGB")
    blank_rgba = save_solid_image(
        tmp_path / "blank.png",
        color=(0, 0, 0, 0),
        mode="RGBA",
    )

    score, _ = client.compare_submission("battle_1", "player1", str(blank_rgba), str(ref))
    assert score < 0.70


def test_opaque_rgba_submission_matches_rgb_reference(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(120, 60, 200), mode="RGB")
    sub = save_solid_image(tmp_path / "sub.png", color=(120, 60, 200, 255), mode="RGBA")

    score, _ = client.compare_submission("battle_1", "player1", str(sub), str(ref))
    assert score == 1.0


def test_hidpi_2x_render_is_accepted_when_enabled(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", size=(400, 300), color=(40, 180, 99))
    sub_2x = save_solid_image(tmp_path / "sub_2x.png", size=(800, 600), color=(40, 180, 99))

    score, diff_path_str = client.compare_submission(
        "battle_1", "player1", str(sub_2x), str(ref)
    )

    assert score == 1.0
    with Image.open(diff_path_str) as diff_img:
        assert diff_img.size == (400, 300)


def test_hidpi_2x_render_rejected_when_disabled(tmp_path: Path):
    strict_client = HeatmapComparisonClient(
        config=HeatmapConfig(allow_integer_scale=False)
    )
    ref = save_solid_image(tmp_path / "ref.png", size=(400, 300), color=(40, 180, 99))
    sub_2x = save_solid_image(tmp_path / "sub_2x.png", size=(800, 600), color=(40, 180, 99))

    with pytest.raises(HeatmapAPIError, match="do not match target"):
        strict_client.compare_submission("battle_1", "player1", str(sub_2x), str(ref))


@pytest.mark.parametrize(
    "bad_size",
    [
        (200, 150),
        (401, 300),
        (400, 299),
        (800, 500),
    ],
)
def test_mismatched_dimensions_raise_error(
    tmp_path: Path,
    client: HeatmapComparisonClient,
    bad_size: tuple[int, int],
):
    ref = save_solid_image(tmp_path / "ref.png", size=(400, 300))
    sub = save_solid_image(tmp_path / "sub.png", size=bad_size)

    with pytest.raises(HeatmapAPIError, match="do not match target"):
        client.compare_submission("battle_1", "player1", str(sub), str(ref))


def test_jpeg_submission_produces_valid_png_diff_extension(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png", color=(50, 100, 150), fmt="PNG")
    sub_jpg = save_solid_image(tmp_path / "render.jpg", color=(50, 100, 150), fmt="JPEG")

    score, diff_path_str = client.compare_submission(
        "battle_1", "player1", str(sub_jpg), str(ref)
    )
    diff_path = Path(diff_path_str)

    assert score > 0.99
    assert diff_path.name == "diff_render.png"
    with Image.open(diff_path) as img:
        assert img.format == "PNG"


def test_missing_submission_or_reference_raises_error(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    valid = save_solid_image(tmp_path / "valid.png")
    missing = tmp_path / "does_not_exist.png"

    with pytest.raises(HeatmapAPIError, match="Submission image not found"):
        client.compare_submission("battle_1", "player1", str(missing), str(valid))

    with pytest.raises(HeatmapAPIError, match="Ground-truth image not found"):
        client.compare_submission("battle_1", "player1", str(valid), str(missing))


def test_corrupt_or_truncated_image_raises_error(
    tmp_path: Path,
    client: HeatmapComparisonClient,
):
    ref = save_solid_image(tmp_path / "ref.png")
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRcorrupted_garbage_bytes")

    with pytest.raises(HeatmapAPIError, match="Image comparison failed"):
        client.compare_submission("battle_1", "player1", str(corrupt), str(ref))


def test_zero_byte_file_raises_error(tmp_path: Path, client: HeatmapComparisonClient):
    ref = save_solid_image(tmp_path / "ref.png")
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")

    with pytest.raises(HeatmapAPIError, match="Image comparison failed"):
        client.compare_submission("battle_1", "player1", str(empty), str(ref))


def test_image_exceeding_max_pixel_limit_raises_error(tmp_path: Path):
    limited_client = HeatmapComparisonClient(
        config=HeatmapConfig(max_image_pixels=10_000)
    )
    ref = save_solid_image(tmp_path / "ref.png", size=(400, 300))
    sub = save_solid_image(tmp_path / "sub.png", size=(400, 300))

    with pytest.raises(HeatmapAPIError, match="exceeds pixel limit"):
        limited_client.compare_submission("battle_1", "player1", str(sub), str(ref))


def test_battle_score_rewards_accuracy_over_golfing():
    perfect_long = HeatmapComparisonClient.calculate_battle_score(1.0, char_count=350)
    imperfect_short = HeatmapComparisonClient.calculate_battle_score(0.95, char_count=80)
    perfect_golfed = HeatmapComparisonClient.calculate_battle_score(1.0, char_count=120)

    assert perfect_golfed > perfect_long
    assert perfect_long > imperfect_short
    assert HeatmapComparisonClient.calculate_battle_score(0.0, char_count=50) == 0.0

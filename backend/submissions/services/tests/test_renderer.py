from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from renderer import CSSBattleRenderer, RenderError


@pytest.fixture(scope="module")
def warm_renderer():
    with CSSBattleRenderer() as renderer:
        yield renderer


def test_context_manager_lifecycle_and_browser_reuse(tmp_path: Path):
    renderer = CSSBattleRenderer()
    assert renderer._browser is None

    with renderer as active:
        assert active is renderer
        assert renderer._browser is not None
        assert renderer._browser.is_connected()
        browser_id = id(renderer._browser)

        out_1 = renderer.render_submission(
            "<style>body{background:#112233}</style>",
            str(tmp_path / "first.png"),
        )
        assert id(renderer._browser) == browser_id

        out_2 = renderer.render_submission(
            "<style>body{background:#445566}</style>",
            str(tmp_path / "second.png"),
        )
        assert id(renderer._browser) == browser_id

        with Image.open(out_1) as img1, Image.open(out_2) as img2:
            assert tuple(np.asarray(img1)[0, 0][:3]) == (17, 34, 51)
            assert tuple(np.asarray(img2)[0, 0][:3]) == (68, 85, 102)

    assert renderer._browser is None
    assert renderer._playwright is None


def test_context_isolation_between_consecutive_submissions(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
):
    first_code = "<style>*{background:#ff0000 !important}</style><div></div>"
    second_code = "<style>body{margin:0;background:#00ff00}</style>"

    warm_renderer.render_submission(first_code, str(tmp_path / "sub1.png"))
    out_2 = warm_renderer.render_submission(second_code, str(tmp_path / "sub2.png"))

    with Image.open(out_2) as img2:
        assert tuple(np.asarray(img2)[10, 10][:3]) == (0, 255, 0)


def test_renders_exact_400x300_png_with_accurate_colors(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
):
    code = "<style>body{margin:0;background:#62306d}div{width:100px;height:100px;background:#f7ec7d}</style><div></div>"
    out_file = tmp_path / "submission.png"

    rendered_path = Path(warm_renderer.render_submission(code, str(out_file)))

    assert rendered_path.exists()
    assert rendered_path.suffix == ".png"

    with Image.open(rendered_path) as img:
        assert img.size == (400, 300)
        assert img.format == "PNG"
        arr = np.asarray(img)
        assert tuple(arr[10, 10][:3]) == (247, 236, 125)
        assert tuple(arr[200, 300][:3]) == (98, 48, 109)


def test_deterministic_repeated_renders_are_bit_exact(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
):
    code = (
        "<style>"
        "body{margin:0;background:#191919;display:grid;place-items:center}"
        "div{width:150px;height:150px;border-radius:50%;background:#4f77ff;animation:spin 1s infinite}"
        "@keyframes spin{to{transform:rotate(360deg)}}"
        "</style><div></div>"
    )
    out_1 = warm_renderer.render_submission(code, str(tmp_path / "run1.png"))
    out_2 = warm_renderer.render_submission(code, str(tmp_path / "run2.png"))

    with Image.open(out_1) as img1, Image.open(out_2) as img2:
        np.testing.assert_array_equal(np.asarray(img1), np.asarray(img2))


def test_standalone_render_without_context_manager_still_works(tmp_path: Path):
    standalone = CSSBattleRenderer()
    out = standalone.render_submission(
        "<style>body{background:#abcdef}</style>",
        str(tmp_path / "standalone.png"),
    )
    assert standalone._browser is None
    with Image.open(out) as img:
        assert tuple(np.asarray(img)[0, 0][:3]) == (171, 205, 239)


@pytest.mark.parametrize(
    "malicious_code",
    [
        "<script>alert(1)</script><div></div>",
        "<iframe src='http://169.254.169.254/latest/meta-data/'></iframe>",
        "<img src='http://evil.com/leak.png'>",
        "<img src='data:image/png;base64,iVBORw0KGgo='>",
        "<svg><circle r='50'/></svg>",
        "<link rel='stylesheet' href='http://evil.com/x.css'>",
        "<meta http-equiv='refresh' content='0;url=http://evil.com'>",
        "<object data='exploit.swf'></object>",
        "<embed src='exploit.swf'>",
        "<base href='http://evil.com/'>",
    ],
)
def test_rejects_forbidden_html_tags(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
    malicious_code: str,
):
    with pytest.raises(RenderError, match="forbidden HTML tags"):
        warm_renderer.render_submission(malicious_code, str(tmp_path / "out.png"))


@pytest.mark.parametrize(
    "malicious_css",
    [
        "<style>body{background:url('https://evil.com/target.png')}</style>",
        "<style>body{background:url(data:image/png;base64,iVBORw0KGgo=)}</style>",
        "<style>@import 'https://evil.com/cheat.css';</style>",
        "<style>body{width:expression(alert(1))}</style>",
        "<div style='background:url(http://127.0.0.1:8080/ssrf)'></div>",
    ],
)
def test_rejects_external_and_data_uri_css_exploits(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
    malicious_css: str,
):
    with pytest.raises(RenderError, match="forbidden URI or CSS function"):
        warm_renderer.render_submission(malicious_css, str(tmp_path / "out.png"))


@pytest.mark.parametrize("empty_input", ["", "   \n\t  "])
def test_rejects_empty_submission(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
    empty_input: str,
):
    with pytest.raises(RenderError, match="cannot be empty"):
        warm_renderer.render_submission(empty_input, str(tmp_path / "out.png"))


def test_rejects_oversized_payload(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
):
    oversized = "<div>" + ("a" * (warm_renderer.MAX_CODE_BYTES + 1)) + "</div>"
    with pytest.raises(RenderError, match="byte limit"):
        warm_renderer.render_submission(oversized, str(tmp_path / "out.png"))


def test_transparent_body_defaults_to_opaque_white_canvas(
    tmp_path: Path,
    warm_renderer: CSSBattleRenderer,
):
    code = "<style>body{background:transparent}</style>"
    out = warm_renderer.render_submission(code, str(tmp_path / "transparent.png"))

    with Image.open(out) as img:
        arr = np.asarray(img.convert("RGB"))
        assert tuple(arr[0, 0]) == (255, 255, 255)

import os
import re
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from playwright.sync_api import Browser, Error as PlaywrightError
from playwright.sync_api import Playwright, Route, sync_playwright


class RenderError(Exception):
    pass


class CSSBattleRenderer:
    DEFAULT_SIZE: Tuple[int, int] = (400, 300)
    MAX_CODE_BYTES = 65_536
    RENDER_TIMEOUT_MS = 5_000

    _FORBIDDEN_TAG_RE = re.compile(
        r"<\s*(script|iframe|frame|object|embed|applet|meta|link|base|img|svg|canvas|video|audio|source|picture)\b",
        re.IGNORECASE,
    )

    _FORBIDDEN_URI_RE = re.compile(
        r"(url\s*\(|@import|expression\s*\(|javascript:|data:)",
        re.IGNORECASE,
    )

    _BROWSER_ARGS = [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-translate",
        "--metrics-recording-only",
        "--no-first-run",
        "--safebrowsing-disable-auto-update",
        "--font-render-hinting=none",
        "--force-color-profile=srgb",
    ]

    def __init__(
        self,
        viewport_size: Tuple[int, int] = DEFAULT_SIZE,
        timeout_ms: int = RENDER_TIMEOUT_MS,
    ):
        self.viewport_size = viewport_size
        self.timeout_ms = timeout_ms
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None

    def __enter__(self) -> "CSSBattleRenderer":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def start(self) -> None:
        if self._browser is not None and self._browser.is_connected():
            return
        self.close()
        try:
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(
                headless=True,
                args=self._BROWSER_ARGS,
            )
        except PlaywrightError as exc:
            self.close()
            raise RenderError(f"Failed to launch Chromium browser: {exc}") from exc

    def close(self) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            except PlaywrightError:
                pass
            finally:
                self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except PlaywrightError:
                pass
            finally:
                self._playwright = None

    def render_submission(self, html_code: str, output_path: str) -> str:
        self._validate_code(html_code)

        if self._browser is not None and self._browser.is_connected():
            return self._render_with_browser(self._browser, html_code, output_path)

        with CSSBattleRenderer(
            viewport_size=self.viewport_size,
            timeout_ms=self.timeout_ms,
        ) as transient:
            return transient._render_with_browser(transient._browser, html_code, output_path)

    def _render_with_browser(
        self,
        browser: Optional[Browser],
        html_code: str,
        output_path: str,
    ) -> str:
        if browser is None:
            raise RenderError("Browser instance is not initialized")

        dest_path = Path(output_path).with_suffix(".png")
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        width, height = self.viewport_size
        wrapped_html = self._build_document(html_code, width, height)
        hardening_css = self._build_hardening_css(width, height)

        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=dest_path.parent,
            prefix=".tmp_render_",
            suffix=".png",
        )
        os.close(tmp_fd)

        context = None
        try:
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=1,
                java_script_enabled=False,
                offline=True,
                bypass_csp=False,
            )
            page = context.new_page()
            page.set_default_timeout(self.timeout_ms)
            page.route("**/*", self._block_all_requests)

            page.set_content(wrapped_html, wait_until="load")
            page.add_style_tag(content=hardening_css)
            page.screenshot(
                path=tmp_name,
                type="png",
                clip={"x": 0, "y": 0, "width": width, "height": height},
                omit_background=False,
                animations="disabled",
            )

            os.replace(tmp_name, dest_path)
            return str(dest_path)

        except (PlaywrightError, OSError) as exc:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise RenderError(f"Failed to render submission: {exc}") from exc
        finally:
            if context is not None:
                try:
                    context.close()
                except PlaywrightError:
                    pass

    def _validate_code(self, html_code: str) -> None:
        if not isinstance(html_code, str) or not html_code.strip():
            raise RenderError("Submission code cannot be empty")
        if len(html_code.encode("utf-8")) > self.MAX_CODE_BYTES:
            raise RenderError(f"Submission exceeds {self.MAX_CODE_BYTES} byte limit")
        if self._FORBIDDEN_TAG_RE.search(html_code):
            raise RenderError("Submission contains forbidden HTML tags")
        if self._FORBIDDEN_URI_RE.search(html_code):
            raise RenderError("Submission contains forbidden URI or CSS function")

    @staticmethod
    def _block_all_requests(route: Route) -> None:
        route.abort("blockedbyclient")

    @staticmethod
    def _build_hardening_css(width: int, height: int) -> str:
        return (
            "*, *::before, *::after {"
            "animation: none !important;"
            "transition: none !important;"
            "caret-color: transparent !important;"
            "}"
            f"html, body {{"
            f"width: {width}px !important;"
            f"height: {height}px !important;"
            "overflow: hidden !important;"
            "}"
            "html {"
            "background: #ffffff !important;"
            "}"
        )

    @staticmethod
    def _build_document(user_code: str, width: int, height: int) -> str:
        csp = "default-src 'none'; style-src 'unsafe-inline';"
        return (
            "<!DOCTYPE html>"
            "<html>"
            "<head>"
            '<meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
            f"<style>html,body{{width:{width}px;height:{height}px;overflow:hidden;}}</style>"
            "</head>"
            f"<body>{user_code}</body>"
            "</html>"
        )

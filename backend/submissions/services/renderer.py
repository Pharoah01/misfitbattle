import os
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import tinycss2
from playwright.sync_api import Browser, Error as PlaywrightError
from playwright.sync_api import Playwright, Route, sync_playwright


class RenderError(Exception):
    pass


class RenderTimeoutError(RenderError):
    pass


class _AllowlistHTMLSanitizer(HTMLParser):
    ALLOWED_TAGS = frozenset(
        {
            "div",
            "span",
            "p",
            "b",
            "i",
            "u",
            "s",
            "em",
            "strong",
            "small",
            "br",
            "hr",
            "section",
            "article",
            "header",
            "footer",
            "main",
            "aside",
            "nav",
            "ul",
            "ol",
            "li",
            "dl",
            "dt",
            "dd",
            "table",
            "thead",
            "tbody",
            "tr",
            "td",
            "th",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "style",
            "center",
            "font",
        }
    )

    VOID_TAGS = frozenset({"br", "hr"})
    ALLOWED_ATTRS = frozenset({"id", "class", "style"})

    def __init__(self, css_sanitizer_fn) -> None:
        super().__init__(convert_charrefs=False)
        self._css_sanitizer_fn = css_sanitizer_fn
        self._chunks: List[str] = []
        self._in_style = False
        self._style_buffer: List[str] = []
        self._blocked_depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_lower = tag.lower()
        if self._blocked_depth > 0:
            if tag_lower not in self.VOID_TAGS:
                self._blocked_depth += 1
            return

        if tag_lower not in self.ALLOWED_TAGS:
            if tag_lower not in self.VOID_TAGS:
                self._blocked_depth = 1
            return

        if tag_lower == "style":
            self._in_style = True
            self._style_buffer.clear()
            self._chunks.append("<style>")
            return

        safe_attrs: List[str] = []
        for attr_name, attr_val in attrs:
            attr_lower = attr_name.lower()
            if attr_lower not in self.ALLOWED_ATTRS or attr_val is None:
                continue
            if attr_lower == "style":
                cleaned_inline = self._css_sanitizer_fn(attr_val, is_inline=True)
                if cleaned_inline:
                    escaped = cleaned_inline.replace('"', "&quot;")
                    safe_attrs.append(f'style="{escaped}"')
            else:
                cleaned_token = "".join(
                    ch for ch in attr_val if ch.isalnum() or ch in ("-", "_", " ")
                ).strip()
                if cleaned_token:
                    safe_attrs.append(f'{attr_lower}="{cleaned_token}"')

        attr_str = (" " + " ".join(safe_attrs)) if safe_attrs else ""
        self._chunks.append(f"<{tag_lower}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if self._blocked_depth > 0:
            if tag_lower not in self.VOID_TAGS:
                self._blocked_depth -= 1
            return

        if tag_lower == "style" and self._in_style:
            raw_css = "".join(self._style_buffer)
            cleaned_css = self._css_sanitizer_fn(raw_css, is_inline=False)
            self._chunks.append(cleaned_css)
            self._chunks.append("</style>")
            self._in_style = False
            self._style_buffer.clear()
            return

        if tag_lower in self.ALLOWED_TAGS and tag_lower not in self.VOID_TAGS:
            self._chunks.append(f"</{tag_lower}>")

    def handle_data(self, data: str) -> None:
        if self._blocked_depth > 0:
            return
        if self._in_style:
            self._style_buffer.append(data)
        else:
            escaped = (
                data.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            self._chunks.append(escaped)

    def handle_entityref(self, name: str) -> None:
        if self._blocked_depth == 0 and not self._in_style:
            self._chunks.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._blocked_depth == 0 and not self._in_style:
            self._chunks.append(f"&#{name};")

    def get_sanitized_html(self) -> str:
        if self._in_style:
            cleaned_css = self._css_sanitizer_fn("".join(self._style_buffer), is_inline=False)
            self._chunks.append(cleaned_css)
            self._chunks.append("</style>")
            self._in_style = False
        return "".join(self._chunks)


class CSSBattleRenderer:
    VIEWPORT_CONTRACT: Tuple[int, int] = (400, 300)
    MAX_CODE_BYTES = 65_536
    TOTAL_DEADLINE_SECONDS = 10.0

    _FORBIDDEN_CSS_FUNCTIONS = frozenset(
        {
            "url",
            "image",
            "image-set",
            "cross-fade",
            "element",
            "expression",
            "attr",
            "var",
        }
    )

    _ALLOWED_AT_RULES = frozenset({"media", "supports", "keyframes"})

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
        viewport_size: Tuple[int, int] = VIEWPORT_CONTRACT,
        total_deadline_seconds: float = TOTAL_DEADLINE_SECONDS,
        executable_path: Optional[str] = None,
    ):
        self.viewport_size = viewport_size
        self.total_deadline_seconds = total_deadline_seconds
        self.executable_path = executable_path or os.environ.get("CHROMIUM_EXECUTABLE_PATH")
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
            launch_kwargs: Dict[str, object] = {
                "headless": True,
                "args": self._BROWSER_ARGS,
            }
            if self.executable_path:
                launch_kwargs["executable_path"] = self.executable_path
            self._browser = self._playwright.chromium.launch(**launch_kwargs)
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

    @classmethod
    def generate_filename(
        cls,
        challenge_name: str,
        user_email: Optional[str] = None,
        submission_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> str:
        safe_challenge = cls._sanitize_slug(challenge_name, fallback="challenge")
        raw_user = (
            user_email.strip().lower()
            if isinstance(user_email, str) and user_email.strip()
            else (str(user_id).strip() if user_id is not None and str(user_id).strip() else "anonymous")
        )
        safe_user = cls._sanitize_slug(raw_user, fallback="anonymous")

        if submission_id is not None and str(submission_id).strip():
            safe_sub = cls._sanitize_slug(str(submission_id), fallback="sub")
            return f"render_{safe_challenge}_{safe_user}_{safe_sub}.png"
        return f"render_{safe_challenge}_{safe_user}.png"

    def render_submission(
        self,
        html_code: str,
        output_path: str,
        challenge_name: Optional[str] = None,
        user_email: Optional[str] = None,
        submission_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> str:
        deadline = time.monotonic() + self.total_deadline_seconds
        sanitized_html = self.sanitize_html_and_css(html_code)

        target = Path(output_path)
        if target.is_dir() or (challenge_name is not None and not target.suffix):
            filename = self.generate_filename(
                challenge_name=challenge_name or "challenge",
                user_email=user_email,
                submission_id=submission_id,
                user_id=user_id,
            )
            dest_path = target / filename
        else:
            dest_path = target.with_suffix(".png")

        dest_path.parent.mkdir(parents=True, exist_ok=True)

        if self._browser is not None and self._browser.is_connected():
            return self._render_with_browser(
                browser=self._browser,
                sanitized_html=sanitized_html,
                dest_path=dest_path,
                deadline=deadline,
            )

        with CSSBattleRenderer(
            viewport_size=self.viewport_size,
            total_deadline_seconds=self._remaining_seconds(deadline),
            executable_path=self.executable_path,
        ) as transient:
            return transient._render_with_browser(
                browser=transient._browser,
                sanitized_html=sanitized_html,
                dest_path=dest_path,
                deadline=deadline,
            )

    def _render_with_browser(
        self,
        browser: Optional[Browser],
        sanitized_html: str,
        dest_path: Path,
        deadline: float,
    ) -> str:
        if browser is None:
            raise RenderError("Browser instance is not initialized")

        width, height = self.viewport_size
        wrapped_html = self._build_document(sanitized_html, width, height)
        hardening_css = self._build_hardening_css(width, height)

        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=dest_path.parent,
            prefix=".tmp_render_",
            suffix=".png",
        )
        os.close(tmp_fd)

        context = None
        try:
            self._check_deadline(deadline)
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=1,
                java_script_enabled=False,
                offline=True,
                bypass_csp=False,
            )
            page = context.new_page()
            page.set_default_timeout(self._remaining_ms(deadline))
            page.set_default_navigation_timeout(self._remaining_ms(deadline))
            page.route("**/*", self._block_all_requests)

            page.set_content(
                wrapped_html,
                wait_until="load",
                timeout=self._remaining_ms(deadline),
            )
            self._check_deadline(deadline)
            page.add_style_tag(content=hardening_css)
            self._check_deadline(deadline)
            page.screenshot(
                path=tmp_name,
                type="png",
                clip={"x": 0, "y": 0, "width": width, "height": height},
                omit_background=False,
                animations="disabled",
                timeout=self._remaining_ms(deadline),
            )

            os.replace(tmp_name, dest_path)
            return str(dest_path)

        except RenderTimeoutError:
            self._cleanup_file(tmp_name)
            self._cleanup_file(str(dest_path))
            raise
        except (PlaywrightError, OSError) as exc:
            self._cleanup_file(tmp_name)
            self._cleanup_file(str(dest_path))
            if "Timeout" in type(exc).__name__ or "Timeout" in str(exc):
                raise RenderTimeoutError(f"Render exceeded {self.total_deadline_seconds}s deadline") from exc
            raise RenderError(f"Failed to render submission: {exc}") from exc
        finally:
            if context is not None:
                try:
                    context.close()
                except PlaywrightError:
                    pass

    def sanitize_html_and_css(self, html_code: str) -> str:
        if not isinstance(html_code, str) or not html_code.strip():
            raise RenderError("Submission code cannot be empty")
        if len(html_code.encode("utf-8")) > self.MAX_CODE_BYTES:
            raise RenderError(f"Submission exceeds {self.MAX_CODE_BYTES} byte limit")

        parser = _AllowlistHTMLSanitizer(self._sanitize_css)
        parser.feed(html_code)
        parser.close()
        return parser.get_sanitized_html()

    def _sanitize_css(self, css_text: str, is_inline: bool) -> str:
        if is_inline:
            declarations = tinycss2.parse_declaration_list(
                css_text, skip_comments=True, skip_whitespace=True
            )
            safe_decls = self._filter_declarations(declarations)
            return tinycss2.serialize(safe_decls)

        rules = tinycss2.parse_stylesheet(
            css_text, skip_comments=True, skip_whitespace=True
        )
        safe_rules = self._filter_rules(rules)
        return tinycss2.serialize(safe_rules)

    def _filter_rules(self, rules) -> list:
        output = []
        for rule in rules:
            if rule.type == "qualified-rule":
                if self._tokens_contain_forbidden_constructs(rule.prelude):
                    continue
                declarations = tinycss2.parse_declaration_list(
                    rule.content, skip_comments=True, skip_whitespace=True
                )
                safe_decls = self._filter_declarations(declarations)
                if safe_decls:
                    rule.content = safe_decls
                    output.append(rule)
            elif rule.type == "at-rule":
                at_keyword = rule.lower_at_keyword
                if at_keyword not in self._ALLOWED_AT_RULES:
                    continue
                if self._tokens_contain_forbidden_constructs(rule.prelude):
                    continue
                if rule.content is not None:
                    nested_rules = tinycss2.parse_rule_list(
                        rule.content, skip_comments=True, skip_whitespace=True
                    )
                    safe_nested = self._filter_rules(nested_rules)
                    if safe_nested:
                        rule.content = safe_nested
                        output.append(rule)
        return output

    def _filter_declarations(self, declarations) -> list:
        safe = []
        for item in declarations:
            if item.type != "declaration":
                continue
            prop_name = item.lower_name
            if prop_name.startswith("-moz-") or prop_name.startswith("-ms-") or prop_name == "behavior":
                continue
            if self._tokens_contain_forbidden_constructs(item.value):
                continue
            safe.append(item)
        return safe

    def _tokens_contain_forbidden_constructs(self, tokens) -> bool:
        for token in tokens:
            if token.type == "url":
                return True
            if token.type == "function":
                if token.lower_name in self._FORBIDDEN_CSS_FUNCTIONS:
                    return True
                if self._tokens_contain_forbidden_constructs(token.arguments):
                    return True
            elif token.type in ("() block", "[] block", "{} block"):
                if self._tokens_contain_forbidden_constructs(token.content):
                    return True
        return False

    def _check_deadline(self, deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise RenderTimeoutError(
                f"Render exceeded total deadline of {self.total_deadline_seconds}s"
            )

    def _remaining_seconds(self, deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RenderTimeoutError(
                f"Render exceeded total deadline of {self.total_deadline_seconds}s"
            )
        return remaining

    def _remaining_ms(self, deadline: float) -> float:
        return max(1.0, self._remaining_seconds(deadline) * 1000.0)

    @staticmethod
    def _cleanup_file(path: str) -> None:
        try:
            if path and os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass

    @staticmethod
    def _sanitize_slug(raw: str, fallback: str) -> str:
        cleaned = "".join(
            ch if (ch.isalnum() or ch in ("-", "_")) else "_"
            for ch in raw.strip()
        ).strip("_")
        while "__" in cleaned:
            cleaned = cleaned.replace("__", "_")
        return cleaned[:64] if cleaned else fallback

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

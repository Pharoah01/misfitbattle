import asyncio
import html
import math
import os
import re
import tempfile
import threading
import time
import uuid
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import nh3
import tinycss2
from playwright.async_api import Browser, Error as PlaywrightError
from playwright.async_api import Playwright, Route, async_playwright


class RenderError(Exception):
    pass


class RenderValidationError(RenderError):
    pass


class RenderTimeoutError(RenderError):
    pass


class RenderSizeError(RenderValidationError):
    pass


class _PostCleanStyleSanitizer(HTMLParser):
    VOID_TAGS = frozenset({"br", "hr"})

    def __init__(self, css_sanitizer_fn) -> None:
        super().__init__(convert_charrefs=False)
        self._css_sanitizer_fn = css_sanitizer_fn
        self._chunks: List[str] = []
        self._in_style = False
        self._style_buffer: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "style":
            self._in_style = True
            self._style_buffer.clear()
            self._chunks.append("<style>")
            return

        rendered_attrs: List[str] = []
        for attr_name, attr_val in attrs:
            attr_lower = attr_name.lower()
            if attr_val is None:
                rendered_attrs.append(attr_lower)
                continue
            if attr_lower == "style":
                decoded_style = html.unescape(attr_val)
                cleaned_decl = self._css_sanitizer_fn(decoded_style, is_inline=True)
                if cleaned_decl:
                    escaped = html.escape(cleaned_decl, quote=True)
                    rendered_attrs.append(f'style="{escaped}"')
            else:
                escaped_val = html.escape(html.unescape(attr_val), quote=True)
                rendered_attrs.append(f'{attr_lower}="{escaped_val}"')

        attr_str = (" " + " ".join(rendered_attrs)) if rendered_attrs else ""
        self._chunks.append(f"<{tag_lower}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower == "style" and self._in_style:
            raw_css = html.unescape("".join(self._style_buffer))
            cleaned_css = self._css_sanitizer_fn(raw_css, is_inline=False)
            self._chunks.append(cleaned_css)
            self._chunks.append("</style>")
            self._in_style = False
            self._style_buffer.clear()
            return

        if tag_lower not in self.VOID_TAGS:
            self._chunks.append(f"</{tag_lower}>")

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._style_buffer.append(data)
        else:
            self._chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._in_style:
            self._style_buffer.append(f"&{name};")
        else:
            self._chunks.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._in_style:
            self._style_buffer.append(f"&#{name};")
        else:
            self._chunks.append(f"&#{name};")

    def get_html(self) -> str:
        if self._in_style:
            raw_css = html.unescape("".join(self._style_buffer))
            cleaned_css = self._css_sanitizer_fn(raw_css, is_inline=False)
            self._chunks.append(cleaned_css)
            self._chunks.append("</style>")
            self._in_style = False
        return "".join(self._chunks)


class HTMLRenderer:
    VIEWPORT_CONTRACT: Tuple[int, int] = (400, 300)
    MAX_CODE_BYTES = 65_536
    MAX_OUTPUT_BYTES = 2_097_152
    TOTAL_DEADLINE_SECONDS = 10.0
    DEFAULT_MAX_CONCURRENCY = 4
    MAX_PROCESS_CONCURRENCY = max(
        1, int(os.environ.get("RENDERER_MAX_PROCESS_CONCURRENCY", "4"))
    )
    RENDER_SUBDIR = "submission_renders"

    _PROCESS_SEMAPHORE = threading.BoundedSemaphore(MAX_PROCESS_CONCURRENCY)

    _ALLOWED_HTML_TAGS = frozenset(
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

    _BLOCKED_CONTENT_TAGS = frozenset(
        {
            "script",
            "iframe",
            "frame",
            "frameset",
            "object",
            "embed",
            "applet",
            "noscript",
            "template",
            "svg",
            "math",
            "canvas",
            "video",
            "audio",
            "textarea",
            "title",
        }
    )

    _ALLOWED_HTML_ATTRS: Dict[str, set] = {
        "*": {"id", "class", "style"},
    }

    _FORBIDDEN_CSS_FUNCTIONS = frozenset(
        {
            "url",
            "image",
            "image-set",
            "cross-fade",
            "element",
            "expression",
            "attr",
        }
    )

    _ALLOWED_AT_RULES = frozenset({"media", "supports", "keyframes"})

    _HTML_CLOSE_TAG_IN_CSS_RE = re.compile(r"</", re.IGNORECASE)

    _BASE_BROWSER_ARGS = [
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
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        max_concurrent_renders: int = DEFAULT_MAX_CONCURRENCY,
        executable_path: Optional[str] = None,
        media_root: Optional[str] = None,
        output_dir: Optional[str] = None,
        no_sandbox: bool = False,
    ):
        width, height = viewport_size
        if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
            raise ValueError(f"Viewport dimensions must be positive integers, got {viewport_size}")
        if (
            not isinstance(total_deadline_seconds, (int, float))
            or not math.isfinite(total_deadline_seconds)
            or total_deadline_seconds <= 0
        ):
            raise ValueError(
                f"total_deadline_seconds must be positive and finite, got {total_deadline_seconds}"
            )
        if not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
            raise ValueError(f"max_output_bytes must be a positive integer, got {max_output_bytes}")
        if not isinstance(max_concurrent_renders, int) or max_concurrent_renders <= 0:
            raise ValueError(
                f"max_concurrent_renders must be a positive integer, got {max_concurrent_renders}"
            )

        self.viewport_size = (width, height)
        self.total_deadline_seconds = float(total_deadline_seconds)
        self.max_output_bytes = max_output_bytes
        self.max_concurrent_renders = max_concurrent_renders
        self.executable_path = executable_path or os.environ.get("CHROMIUM_EXECUTABLE_PATH")
        self.media_root = self._resolve_media_root(media_root)
        self.default_output_dir = (
            Path(output_dir)
            if output_dir is not None
            else (self.media_root / self.RENDER_SUBDIR)
        )
        self.no_sandbox = no_sandbox or (os.environ.get("CHROMIUM_NO_SANDBOX") == "1")
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._semaphore_loop: Optional[asyncio.AbstractEventLoop] = None

    @staticmethod
    def _resolve_media_root(explicit_media_root: Optional[str]) -> Path:
        if explicit_media_root is not None:
            return Path(explicit_media_root)
        try:
            from django.conf import settings

            if settings.configured and getattr(settings, "MEDIA_ROOT", None):
                return Path(settings.MEDIA_ROOT)
        except ImportError:
            pass
        env_media = os.environ.get("MEDIA_ROOT")
        if env_media:
            return Path(env_media)
        return Path.cwd() / "media"

    def _get_loop_semaphore(self) -> asyncio.Semaphore:
        current_loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrent_renders)
            self._semaphore_loop = current_loop
        elif self._semaphore_loop is not current_loop:
            raise RenderError(
                "HTMLRenderer instance cannot be shared across different asyncio event loops"
            )
        return self._semaphore

    @classmethod
    async def _acquire_process_slot(cls, deadline: float, total_seconds: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RenderTimeoutError(
                f"Timed out waiting for process render slot ({total_seconds}s deadline)"
            )
        acquired = await asyncio.to_thread(cls._PROCESS_SEMAPHORE.acquire, True, remaining)
        if not acquired:
            raise RenderTimeoutError(
                f"Timed out waiting for process render slot ({total_seconds}s deadline)"
            )

    @classmethod
    def _release_process_slot(cls) -> None:
        try:
            cls._PROCESS_SEMAPHORE.release()
        except ValueError:
            pass

    def _build_browser_args(self) -> List[str]:
        args = list(self._BASE_BROWSER_ARGS)
        if self.no_sandbox:
            args.append("--no-sandbox")
        return args

    async def __aenter__(self) -> "HTMLRenderer":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    async def start(self, timeout_ms: Optional[float] = None) -> None:
        if self._browser is not None and self._browser.is_connected():
            return
        await self.close()
        try:
            self._playwright = await async_playwright().start()
            launch_kwargs: Dict[str, object] = {
                "headless": True,
                "args": self._build_browser_args(),
            }
            if timeout_ms is not None:
                launch_kwargs["timeout"] = max(1.0, float(timeout_ms))
            if self.executable_path:
                launch_kwargs["executable_path"] = self.executable_path
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
        except PlaywrightError as exc:
            await self.close()
            if "Timeout" in type(exc).__name__ or "Timeout" in str(exc):
                raise RenderTimeoutError("Chromium launch exceeded render deadline") from exc
            raise RenderError(f"Failed to launch Chromium browser: {exc}") from exc

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except PlaywrightError:
                pass
            finally:
                self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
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
        return f"render_{safe_challenge}_{safe_user}_{uuid.uuid4().hex[:12]}.png"

    async def render_submission(
        self,
        html_code: str,
        css_code: str = "",
        challenge_name: str = "challenge",
        user_email: Optional[str] = None,
        submission_id: Optional[str] = None,
        user_id: Optional[str] = None,
        output_path: Optional[str] = None,
        return_relative: bool = True,
    ) -> str:
        deadline = time.monotonic() + self.total_deadline_seconds

        dest_path = self._resolve_destination_path(
            output_path=output_path,
            challenge_name=challenge_name,
            user_email=user_email,
            submission_id=submission_id,
            user_id=user_id,
        )

        if return_relative:
            self._assert_within_media_root(dest_path)

        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RenderError(f"Failed to prepare render output directory: {exc}") from exc

        await self._acquire_process_slot(deadline, self.total_deadline_seconds)
        try:
            semaphore = self._get_loop_semaphore()
            try:
                await asyncio.wait_for(
                    semaphore.acquire(),
                    timeout=self._remaining_seconds(deadline),
                )
            except asyncio.TimeoutError as exc:
                raise RenderTimeoutError(
                    f"Timed out waiting in render queue ({self.total_deadline_seconds}s deadline)"
                ) from exc

            try:
                if self._browser is not None and self._browser.is_connected():
                    remaining = self._remaining_seconds(deadline)
                    try:
                        saved_path = await asyncio.wait_for(
                            self._sanitize_and_render_with_browser(
                                browser=self._browser,
                                html_code=html_code,
                                css_code=css_code,
                                dest_path=dest_path,
                                deadline=deadline,
                            ),
                            timeout=remaining,
                        )
                    except asyncio.TimeoutError as exc:
                        raise RenderTimeoutError(
                            f"Render exceeded hard deadline of {self.total_deadline_seconds}s"
                        ) from exc
                    return self._format_return_path(
                        Path(saved_path), return_relative=return_relative
                    )

                transient = HTMLRenderer(
                    viewport_size=self.viewport_size,
                    total_deadline_seconds=self._remaining_seconds(deadline),
                    max_output_bytes=self.max_output_bytes,
                    max_concurrent_renders=1,
                    executable_path=self.executable_path,
                    media_root=str(self.media_root),
                    output_dir=str(dest_path.parent),
                    no_sandbox=self.no_sandbox,
                )
                try:
                    remaining = self._remaining_seconds(deadline)
                    try:
                        saved_path = await asyncio.wait_for(
                            self._transient_render(
                                transient=transient,
                                html_code=html_code,
                                css_code=css_code,
                                dest_path=dest_path,
                                deadline=deadline,
                            ),
                            timeout=remaining,
                        )
                    except asyncio.TimeoutError as exc:
                        raise RenderTimeoutError(
                            f"Render exceeded hard deadline of {self.total_deadline_seconds}s"
                        ) from exc
                    return self._format_return_path(
                        Path(saved_path), return_relative=return_relative
                    )
                finally:
                    await transient.close()
            finally:
                semaphore.release()
        finally:
            self._release_process_slot()

    async def _sanitize_and_render_with_browser(
        self,
        browser: Optional[Browser],
        html_code: str,
        css_code: str,
        dest_path: Path,
        deadline: float,
    ) -> str:
        sanitized_html, sanitized_css = await asyncio.to_thread(
            self.sanitize_submission, html_code, css_code
        )
        return await self._render_with_browser(
            browser=browser,
            sanitized_html=sanitized_html,
            sanitized_css=sanitized_css,
            dest_path=dest_path,
            deadline=deadline,
        )

    async def _transient_render(
        self,
        transient: "HTMLRenderer",
        html_code: str,
        css_code: str,
        dest_path: Path,
        deadline: float,
    ) -> str:
        sanitized_html, sanitized_css = await asyncio.to_thread(
            self.sanitize_submission, html_code, css_code
        )
        await transient.start(timeout_ms=self._remaining_ms(deadline))
        return await transient._render_with_browser(
            browser=transient._browser,
            sanitized_html=sanitized_html,
            sanitized_css=sanitized_css,
            dest_path=dest_path,
            deadline=deadline,
        )

    def render_submission_sync(
        self,
        html_code: str,
        css_code: str = "",
        challenge_name: str = "challenge",
        user_email: Optional[str] = None,
        submission_id: Optional[str] = None,
        user_id: Optional[str] = None,
        output_path: Optional[str] = None,
        return_relative: bool = True,
    ) -> str:
        if self._browser is not None or self._semaphore is not None:
            raise RenderError(
                "render_submission_sync() cannot be called on a renderer bound to an async lifecycle"
            )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            ephemeral = HTMLRenderer(
                viewport_size=self.viewport_size,
                total_deadline_seconds=self.total_deadline_seconds,
                max_output_bytes=self.max_output_bytes,
                max_concurrent_renders=1,
                executable_path=self.executable_path,
                media_root=str(self.media_root),
                output_dir=str(self.default_output_dir),
                no_sandbox=self.no_sandbox,
            )
            return asyncio.run(
                ephemeral.render_submission(
                    html_code=html_code,
                    css_code=css_code,
                    challenge_name=challenge_name,
                    user_email=user_email,
                    submission_id=submission_id,
                    user_id=user_id,
                    output_path=output_path,
                    return_relative=return_relative,
                )
            )
        raise RenderError(
            "render_submission_sync() cannot be called from an active event loop; await render_submission() instead"
        )

    def _resolve_destination_path(
        self,
        output_path: Optional[str],
        challenge_name: str,
        user_email: Optional[str],
        submission_id: Optional[str],
        user_id: Optional[str],
    ) -> Path:
        filename = self.generate_filename(
            challenge_name=challenge_name,
            user_email=user_email,
            submission_id=submission_id,
            user_id=user_id,
        )
        if output_path is None:
            return self.default_output_dir / filename

        target = Path(output_path)
        if target.is_dir() or not target.suffix:
            return target / filename
        return target.with_suffix(".png")

    def _assert_within_media_root(self, candidate_path: Path) -> Path:
        resolved_root = self.media_root.resolve()
        resolved_candidate = candidate_path.resolve()
        try:
            return resolved_candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise RenderValidationError(
                f"Output path {resolved_candidate} escapes MEDIA_ROOT {resolved_root}"
            ) from exc

    def _format_return_path(self, saved_path: Path, return_relative: bool) -> str:
        if not return_relative:
            return str(saved_path)
        return self._assert_within_media_root(saved_path).as_posix()

    async def _render_with_browser(
        self,
        browser: Optional[Browser],
        sanitized_html: str,
        sanitized_css: str,
        dest_path: Path,
        deadline: float,
    ) -> str:
        if browser is None:
            raise RenderError("Browser instance is not initialized")

        width, height = self.viewport_size
        wrapped_html = self._build_document(sanitized_html, sanitized_css, width, height)
        hardening_css = self._build_hardening_css(width, height)

        tmp_name = ""
        replaced = False
        context = None
        try:
            self._check_deadline(deadline)
            tmp_fd, tmp_name = tempfile.mkstemp(
                dir=dest_path.parent,
                prefix=".tmp_render_",
                suffix=".png",
            )
            os.close(tmp_fd)

            context = await browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=1,
                java_script_enabled=False,
                offline=True,
                bypass_csp=False,
            )
            page = await context.new_page()
            page.set_default_timeout(self._remaining_ms(deadline))
            page.set_default_navigation_timeout(self._remaining_ms(deadline))
            await page.route("**/*", self._block_all_requests)

            await page.set_content(
                wrapped_html,
                wait_until="load",
                timeout=self._remaining_ms(deadline),
            )
            self._check_deadline(deadline)
            await page.add_style_tag(content=hardening_css)
            self._check_deadline(deadline)
            await page.screenshot(
                path=tmp_name,
                type="png",
                clip={"x": 0, "y": 0, "width": width, "height": height},
                omit_background=False,
                animations="disabled",
                timeout=self._remaining_ms(deadline),
            )

            output_bytes = os.path.getsize(tmp_name)
            if output_bytes > self.max_output_bytes:
                raise RenderSizeError(
                    f"Rendered PNG ({output_bytes} bytes) exceeds limit ({self.max_output_bytes} bytes)"
                )

            os.replace(tmp_name, dest_path)
            replaced = True
            return str(dest_path)

        except (RenderTimeoutError, RenderSizeError, RenderValidationError, RenderError):
            raise
        except (PlaywrightError, OSError) as exc:
            if "Timeout" in type(exc).__name__ or "Timeout" in str(exc):
                raise RenderTimeoutError(
                    f"Render exceeded {self.total_deadline_seconds}s deadline"
                ) from exc
            raise RenderError(f"Failed to render submission: {exc}") from exc
        finally:
            if not replaced and tmp_name:
                self._cleanup_file(tmp_name)
            if context is not None:
                try:
                    await context.close()
                except PlaywrightError:
                    pass

    def sanitize_submission(self, html_code: str, css_code: str = "") -> Tuple[str, str]:
        if not isinstance(html_code, str) or not isinstance(css_code, str):
            raise RenderValidationError("Submission HTML and CSS must be strings")
        if not html_code.strip() and not css_code.strip():
            raise RenderValidationError("Submission code cannot be empty")

        total_bytes = len(html_code.encode("utf-8")) + len(css_code.encode("utf-8"))
        if total_bytes > self.MAX_CODE_BYTES:
            raise RenderValidationError(f"Submission exceeds {self.MAX_CODE_BYTES} byte limit")

        clean_html = self._sanitize_html_tree(html_code)
        clean_css = self._sanitize_css(css_code, is_inline=False) if css_code.strip() else ""
        return clean_html, clean_css

    def _sanitize_html_tree(self, raw_html: str) -> str:
        sanitized_dom = nh3.clean(
            raw_html,
            tags=self._ALLOWED_HTML_TAGS,
            clean_content_tags=self._BLOCKED_CONTENT_TAGS,
            attributes=self._ALLOWED_HTML_ATTRS,
            strip_comments=True,
        )

        style_sanitizer = _PostCleanStyleSanitizer(self._sanitize_css)
        style_sanitizer.feed(sanitized_dom)
        style_sanitizer.close()
        return style_sanitizer.get_html()

    def _sanitize_css(self, css_text: str, is_inline: bool) -> str:
        if is_inline:
            declarations = tinycss2.parse_declaration_list(
                css_text, skip_comments=True, skip_whitespace=True
            )
            self._reject_css_parse_errors(declarations)
            safe_decls = self._filter_declarations(declarations)
            serialized = tinycss2.serialize(safe_decls)
            return self._escape_html_breakout_in_css(serialized)

        rules = tinycss2.parse_stylesheet(
            css_text, skip_comments=True, skip_whitespace=True
        )
        self._reject_css_parse_errors(rules)
        safe_rules = self._filter_rules(rules)
        serialized = tinycss2.serialize(safe_rules)
        return self._escape_html_breakout_in_css(serialized)

    def _escape_html_breakout_in_css(self, serialized_css: str) -> str:
        return self._HTML_CLOSE_TAG_IN_CSS_RE.sub(r"\\00003c/", serialized_css)

    def _reject_css_parse_errors(self, nodes) -> None:
        for node in nodes:
            if node.type == "error":
                raise RenderValidationError(f"Malformed CSS syntax: {node.message}")
            if node.type == "qualified-rule":
                self._reject_css_parse_errors(node.prelude)
                self._reject_css_parse_errors(node.content)
            elif node.type == "at-rule":
                self._reject_css_parse_errors(node.prelude)
                if node.content is not None:
                    self._reject_css_parse_errors(node.content)
            elif node.type == "declaration":
                self._reject_css_parse_errors(node.value)
            elif node.type == "function":
                self._reject_css_parse_errors(node.arguments)
            elif node.type in ("() block", "[] block", "{} block"):
                self._reject_css_parse_errors(node.content)

    def _filter_rules(self, rules) -> list:
        output = []
        for rule in rules:
            if rule.type == "qualified-rule":
                if self._tokens_contain_forbidden_constructs(rule.prelude):
                    continue
                declarations = tinycss2.parse_declaration_list(
                    rule.content, skip_comments=True, skip_whitespace=True
                )
                self._reject_css_parse_errors(declarations)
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
                    self._reject_css_parse_errors(nested_rules)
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
    async def _block_all_requests(route: Route) -> None:
        await route.abort("blockedbyclient")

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
    def _build_document(user_html: str, user_css: str, width: int, height: int) -> str:
        csp = "default-src 'none'; style-src 'unsafe-inline';"
        style_block = f"<style>{user_css}</style>" if user_css else ""
        return (
            "<!DOCTYPE html>"
            "<html>"
            "<head>"
            '<meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
            f"<style>html,body{{width:{width}px;height:{height}px;overflow:hidden;}}</style>"
            f"{style_block}"
            "</head>"
            f"<body>{user_html}</body>"
            "</html>"
        )


CSSBattleRenderer = HTMLRenderer

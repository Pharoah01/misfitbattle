import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
from PIL import (
    Image,
    ImageFilter,
    ImageOps,
    UnidentifiedImageError,
)


class HeatmapAPIError(Exception):
    pass


class HeatmapTimeoutError(HeatmapAPIError):
    pass


@dataclass(frozen=True)
class HeatmapConfig:
    pixel_weight: float = 0.45
    match_ratio_weight: float = 0.20
    ssim_weight: float = 0.15
    coarse_weight: float = 0.10
    edge_weight: float = 0.10
    max_image_pixels: int = 4_000_000
    coarse_divisor: int = 8
    aa_tolerance: float = 3.0
    allow_integer_scale: bool = True
    media_root: Optional[Path] = None

    def __post_init__(self) -> None:
        total_weight = (
            self.pixel_weight
            + self.match_ratio_weight
            + self.ssim_weight
            + self.coarse_weight
            + self.edge_weight
        )
        if not math.isclose(total_weight, 1.0, rel_tol=1e-5):
            raise ValueError(f"Scoring weights must sum to 1.0, got {total_weight}")
        if self.max_image_pixels <= 0:
            raise ValueError("max_image_pixels must be positive")
        if self.coarse_divisor <= 0:
            raise ValueError("coarse_divisor must be positive")
        if self.aa_tolerance < 0:
            raise ValueError("aa_tolerance cannot be negative")


class HeatmapComparisonClient:
    _GRADIENT_STOPS = np.array([0.0, 3.0, 4.0, 25.0, 90.0, 180.0, 255.0], dtype=np.float32)
    _GRADIENT_R = np.array([0.0, 0.0, 0.0, 40.0, 255.0, 255.0, 255.0], dtype=np.float32)
    _GRADIENT_G = np.array([0.0, 0.0, 220.0, 140.0, 220.0, 45.0, 0.0], dtype=np.float32)
    _GRADIENT_B = np.array([0.0, 0.0, 255.0, 255.0, 0.0, 30.0, 128.0], dtype=np.float32)
    _GRADIENT_A = np.array([0.0, 0.0, 0.65, 0.75, 0.82, 0.88, 0.92], dtype=np.float32)

    def __init__(
        self,
        base_url: Optional[str] = None,
        config: Optional[HeatmapConfig] = None,
    ):
        self.legacy_base_url = base_url
        self.config = config or HeatmapConfig()

    def compare_submission(
        self,
        challenge_name: str,
        user_name: str,
        image_path: str,
        ground_truth_path: str,
        submission_id: Optional[str] = None,
    ) -> Tuple[float, str]:
        del challenge_name, user_name

        submission_path = Path(image_path)
        reference_path = Path(ground_truth_path)

        if not submission_path.is_file():
            raise HeatmapAPIError(f"Submission image not found: {submission_path}")
        if not reference_path.is_file():
            raise HeatmapAPIError(f"Ground-truth image not found: {reference_path}")

        try:
            reference = self._load_opaque_rgb(reference_path)
            submission = self._load_opaque_rgb(submission_path)
            submission = self._normalize_dimensions(submission, reference.size)

            score = self._calculate_similarity(submission, reference)
            diff_path = self._save_diff_image(
                submission=submission,
                reference=reference,
                submission_path=submission_path,
                submission_id=submission_id,
            )

            return round(score, 4), self._format_output_path(diff_path)

        except HeatmapAPIError:
            raise
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
            raise HeatmapAPIError(f"Image comparison failed: {exc}") from exc

    @staticmethod
    def calculate_battle_score(
        similarity_score: float,
        char_count: int,
        base_points: float = 600.0,
        par_chars: int = 250,
    ) -> float:
        clamped_sim = max(0.0, min(1.0, float(similarity_score)))
        if clamped_sim <= 0.0:
            return 0.0

        effective_chars = max(1, int(char_count))
        accuracy_factor = math.pow(clamped_sim, 6)
        char_bonus = max(0.0, (par_chars - effective_chars) * 0.5) if clamped_sim >= 0.99 else 0.0
        length_multiplier = min(1.25, max(0.5, par_chars / max(effective_chars, par_chars * 0.6)))

        total = (base_points * accuracy_factor * length_multiplier) + char_bonus
        return round(total, 2)

    def _load_opaque_rgb(self, path: Path) -> Image.Image:
        previous_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = self.config.max_image_pixels
        try:
            with Image.open(path) as source:
                width, height = source.size
                if width <= 0 or height <= 0:
                    raise HeatmapAPIError(f"Invalid image dimensions ({width}x{height}): {path}")
                if width * height > self.config.max_image_pixels:
                    raise HeatmapAPIError(
                        f"Image exceeds pixel limit ({width}x{height}): {path}"
                    )

                source.load()
                oriented = ImageOps.exif_transpose(source)

                if oriented.mode in ("RGBA", "LA") or (
                    oriented.mode == "P" and "transparency" in oriented.info
                ):
                    rgba = oriented.convert("RGBA")
                    alpha = np.asarray(rgba.getchannel("A"), dtype=np.uint8)
                    if np.any(alpha < 255):
                        background = Image.new("RGBA", rgba.size, (255, 0, 255, 255))
                        return Image.alpha_composite(background, rgba).convert("RGB")

                return oriented.convert("RGB")
        except Image.DecompressionBombError as exc:
            raise HeatmapAPIError(f"Image exceeds pixel limit: {path}") from exc
        finally:
            Image.MAX_IMAGE_PIXELS = previous_limit

    def _normalize_dimensions(
        self,
        submission: Image.Image,
        target_size: Tuple[int, int],
    ) -> Image.Image:
        if submission.size == target_size:
            return submission

        sub_w, sub_h = submission.size
        ref_w, ref_h = target_size

        if (
            self.config.allow_integer_scale
            and sub_w > ref_w
            and sub_h > ref_h
            and sub_w % ref_w == 0
            and sub_h % ref_h == 0
            and (sub_w // ref_w) == (sub_h // ref_h)
        ):
            return submission.resize(target_size, Image.Resampling.LANCZOS)

        raise HeatmapAPIError(
            f"Submission dimensions {sub_w}x{sub_h} do not match target {ref_w}x{ref_h}"
        )

    def _calculate_similarity(
        self,
        submission: Image.Image,
        reference: Image.Image,
    ) -> float:
        sub_u8 = np.asarray(submission, dtype=np.float32)
        ref_u8 = np.asarray(reference, dtype=np.float32)

        if np.array_equal(sub_u8, ref_u8):
            return 1.0

        abs_diff_u8 = np.abs(sub_u8 - ref_u8)
        pixel_error = float(abs_diff_u8.mean() / 255.0)

        max_channel_diff = np.max(abs_diff_u8, axis=2)
        exact_match_ratio = float(np.mean(max_channel_diff <= self.config.aa_tolerance))
        match_ratio_error = 1.0 - exact_match_ratio

        del sub_u8, ref_u8, abs_diff_u8, max_channel_diff

        ssim_score = self._compute_ssim(submission, reference)
        ssim_error = max(0.0, min(1.0, 1.0 - ssim_score))

        ref_w, ref_h = reference.size
        coarse_size = (
            max(1, ref_w // self.config.coarse_divisor),
            max(1, ref_h // self.config.coarse_divisor),
        )
        sub_coarse = submission.resize(coarse_size, Image.Resampling.LANCZOS)
        ref_coarse = reference.resize(coarse_size, Image.Resampling.LANCZOS)
        coarse_error = self._mean_normalized_error(sub_coarse, ref_coarse)
        del sub_coarse, ref_coarse

        sub_edges = submission.convert("L").filter(ImageFilter.FIND_EDGES)
        ref_edges = reference.convert("L").filter(ImageFilter.FIND_EDGES)
        edge_error = self._mean_normalized_error(sub_edges, ref_edges)
        del sub_edges, ref_edges

        total_error = (
            self.config.pixel_weight * pixel_error
            + self.config.match_ratio_weight * match_ratio_error
            + self.config.ssim_weight * ssim_error
            + self.config.coarse_weight * coarse_error
            + self.config.edge_weight * edge_error
        )
        return max(0.0, min(1.0, 1.0 - total_error))

    @staticmethod
    def _compute_ssim(first: Image.Image, second: Image.Image) -> float:
        c1 = (0.01 * 255.0) ** 2
        c2 = (0.03 * 255.0) ** 2

        img1 = first.convert("L")
        img2 = second.convert("L")

        arr1 = np.asarray(img1, dtype=np.float32)
        arr2 = np.asarray(img2, dtype=np.float32)

        mu1 = np.asarray(img1.filter(ImageFilter.GaussianBlur(radius=1.5)), dtype=np.float32)
        mu2 = np.asarray(img2.filter(ImageFilter.GaussianBlur(radius=1.5)), dtype=np.float32)

        mu1_sq = mu1 * mu1
        mu2_sq = mu2 * mu2
        mu1_mu2 = mu1 * mu2

        sigma1_sq = (
            np.asarray(
                Image.fromarray(np.clip(arr1 * arr1 / 255.0, 0, 255).astype(np.uint8)).filter(
                    ImageFilter.GaussianBlur(radius=1.5)
                ),
                dtype=np.float32,
            )
            * 255.0
            - mu1_sq
        )
        sigma2_sq = (
            np.asarray(
                Image.fromarray(np.clip(arr2 * arr2 / 255.0, 0, 255).astype(np.uint8)).filter(
                    ImageFilter.GaussianBlur(radius=1.5)
                ),
                dtype=np.float32,
            )
            * 255.0
            - mu2_sq
        )
        sigma12 = (
            np.asarray(
                Image.fromarray(np.clip(arr1 * arr2 / 255.0, 0, 255).astype(np.uint8)).filter(
                    ImageFilter.GaussianBlur(radius=1.5)
                ),
                dtype=np.float32,
            )
            * 255.0
            - mu1_mu2
        )

        sigma1_sq = np.maximum(sigma1_sq, 0.0)
        sigma2_sq = np.maximum(sigma2_sq, 0.0)

        numerator = (2.0 * mu1_mu2 + c1) * (2.0 * sigma12 + c2)
        denominator = (mu1_sq + mu2_sq + c1) * (sigma1_sq + sigma2_sq + c2)
        ssim_map = numerator / denominator
        return float(np.clip(ssim_map.mean(), 0.0, 1.0))

    @staticmethod
    def _mean_normalized_error(first: Image.Image, second: Image.Image) -> float:
        first_arr = np.asarray(first, dtype=np.float32)
        second_arr = np.asarray(second, dtype=np.float32)
        return float(np.abs(first_arr - second_arr).mean() / 255.0)

    def _save_diff_image(
        self,
        submission: Image.Image,
        reference: Image.Image,
        submission_path: Path,
        submission_id: Optional[str] = None,
    ) -> Path:
        sub_arr = np.asarray(submission, dtype=np.float32)
        ref_arr = np.asarray(reference, dtype=np.float32)

        delta = np.max(np.abs(sub_arr - ref_arr), axis=2)
        base = sub_arr * 0.45

        heat_r = np.interp(delta, self._GRADIENT_STOPS, self._GRADIENT_R)
        heat_g = np.interp(delta, self._GRADIENT_STOPS, self._GRADIENT_G)
        heat_b = np.interp(delta, self._GRADIENT_STOPS, self._GRADIENT_B)
        alpha = np.interp(delta, self._GRADIENT_STOPS, self._GRADIENT_A)[..., np.newaxis]

        heatmap_rgb = np.stack([heat_r, heat_g, heat_b], axis=-1)
        blended = base * (1.0 - alpha) + heatmap_rgb * alpha
        diff_image = Image.fromarray(np.clip(blended, 0, 255).astype(np.uint8), mode="RGB")

        safe_id = self._sanitize_token(submission_id) if submission_id else None
        if safe_id and safe_id not in submission_path.stem:
            diff_filename = f"diff_{safe_id}_{submission_path.stem}.png"
        else:
            diff_filename = f"diff_{submission_path.stem}.png"
        diff_path = submission_path.with_name(diff_filename)

        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=submission_path.parent,
            prefix=".tmp_diff_",
            suffix=".png",
        )
        try:
            with os.fdopen(tmp_fd, "wb") as tmp_file:
                diff_image.save(tmp_file, format="PNG", optimize=True)
            os.replace(tmp_name, diff_path)
        except OSError as exc:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise HeatmapAPIError(f"Could not save diff image: {exc}") from exc

        return diff_path

    def _format_output_path(self, diff_path: Path) -> str:
        if self.config.media_root is None:
            return str(diff_path)

        resolved_root = Path(self.config.media_root).resolve()
        resolved_diff = diff_path.resolve()
        try:
            relative = resolved_diff.relative_to(resolved_root)
        except ValueError as exc:
            raise HeatmapAPIError(
                f"Diff output {resolved_diff} is outside MEDIA_ROOT {resolved_root}"
            ) from exc
        return relative.as_posix()

    @staticmethod
    def _sanitize_token(token: str) -> str:
        cleaned = "".join(ch for ch in str(token) if ch.isalnum() or ch in ("-", "_"))
        if not cleaned:
            raise HeatmapAPIError("Invalid submission_id for diff filename")
        return cleaned

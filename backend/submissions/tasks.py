import asyncio
import logging
from pathlib import Path

from celery import shared_task
from django.conf import settings
from django.db import DatabaseError

from .models import Submission
from .services.heatmap_client import (
    HeatmapAPIError,
    HeatmapComparisonClient,
    HeatmapConfig,
)
from .services.renderer import (
    HTMLRenderer,
    RenderError,
    RenderSizeError,
    RenderTimeoutError,
    RenderValidationError,
)

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=2, default_retry_delay=5)
def process_submission_task(self, submission_id: int):
    backoff = [5, 15]
    max_attempts = 3
    attempt = self.request.retries + 1

    try:
        submission = Submission.objects.select_related("user", "challenge").get(id=submission_id)

        submission.status = "rendering"
        submission.save(update_fields=["status"])

        logger.info(
            f"Processing submission {submission_id} for user {submission.user.htp_id} "
            f"on challenge {submission.challenge.title}"
        )

        media_root = Path(settings.MEDIA_ROOT)
        renderer = HTMLRenderer(media_root=str(media_root))

        image_path = asyncio.run(
            renderer.render_submission(
                html_code=submission.html_code or "",
                css_code=submission.css_code or "",
                challenge_name=submission.challenge.title,
                user_email=getattr(submission.user, "email", None),
                submission_id=str(submission.id),
                user_id=str(submission.user.id) if submission.user_id else None,
                return_relative=True,
            )
        )

        submission.rendered_image = image_path
        submission.save(update_fields=["rendered_image"])

        logger.info(f"Rendered submission {submission_id} to {image_path}")

        ground_truth = submission.challenge.ground_truth_image or submission.challenge.preview_image
        diff_path = None

        if ground_truth:
            submission.status = "scoring"
            submission.save(update_fields=["status"])

            heatmap_client = HeatmapComparisonClient(
                config=HeatmapConfig(media_root=media_root)
            )

            try:
                submission_image_path = str(media_root / image_path)
                ground_truth_path = str(media_root / ground_truth.name)

                similarity_score, diff_path = heatmap_client.compare_submission(
                    challenge_name=submission.challenge.title,
                    user_name=getattr(submission.user, "name", None) or str(submission.user.id),
                    image_path=submission_image_path,
                    ground_truth_path=ground_truth_path,
                    submission_id=str(submission.id),
                )

                submission.similarity_score = similarity_score
                submission.diff_image = diff_path
                submission.save(update_fields=["similarity_score", "diff_image"])

                logger.info(
                    f"Calculated similarity score {similarity_score} for submission {submission_id}"
                )

            except HeatmapAPIError as exc:
                logger.warning(
                    f"Heatmap comparison failed for submission {submission_id}: {exc}. "
                    f"Submission will be marked complete without similarity score."
                )
                submission.similarity_score = None
                submission.diff_image = None
                submission.save(update_fields=["similarity_score", "diff_image"])
        else:
            logger.info(
                f"No ground truth or preview image for challenge {submission.challenge.id}, skipping comparison"
            )
            submission.similarity_score = None
            submission.diff_image = None
            submission.save(update_fields=["similarity_score", "diff_image"])

        submission.status = "completed"
        submission.error_message = None
        submission.save(update_fields=["status", "error_message"])

        logger.info(f"Successfully processed submission {submission_id}")

        return {
            "submission_id": submission_id,
            "status": "completed",
            "similarity_score": float(submission.similarity_score)
            if submission.similarity_score is not None
            else None,
            "rendered_image": submission.rendered_image.url if submission.rendered_image else None,
            "diff_image": submission.diff_image.url if submission.diff_image else None,
        }

    except Submission.DoesNotExist:
        logger.error(f"Submission {submission_id} not found")
        raise

    except (RenderSizeError, RenderValidationError) as exc:
        logger.error(f"Permanent render validation error for submission {submission_id}: {exc}")
        _mark_submission_failed(submission_id, str(exc))
        return None

    except (RenderTimeoutError, RenderError, OSError, DatabaseError) as exc:
        logger.error(
            f"Transient error processing submission {submission_id} "
            f"(attempt {attempt}/{max_attempts}): {exc}"
        )

        if attempt >= max_attempts:
            _mark_submission_failed(
                submission_id,
                f"[Attempt {attempt}/{max_attempts}] {exc}",
            )
            logger.error(
                f"Submission {submission_id} permanently failed after {attempt} attempt(s)"
            )
            return None

        try:
            submission = Submission.objects.get(id=submission_id)
            submission.status = "queued"
            submission.error_message = (
                f"Retrying (attempt {attempt + 1}/{max_attempts}): {exc}"
            )
            submission.save(update_fields=["status", "error_message"])
        except Submission.DoesNotExist:
            pass

        delay = backoff[min(self.request.retries, len(backoff) - 1)]
        raise self.retry(exc=exc, countdown=delay)

    except Exception as exc:
        logger.exception(
            f"Unexpected internal error processing submission {submission_id}: {exc}"
        )
        _mark_submission_failed(submission_id, f"Internal processing error: {exc}")
        return None


def _mark_submission_failed(submission_id: int, message: str) -> None:
    try:
        submission = Submission.objects.get(id=submission_id)
        submission.status = "failed"
        submission.error_message = message
        submission.save(update_fields=["status", "error_message"])
    except Submission.DoesNotExist:
        pass

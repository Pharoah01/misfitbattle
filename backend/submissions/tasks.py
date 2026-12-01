import asyncio
import logging
from pathlib import Path

from celery import shared_task
from django.conf import settings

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

                result = heatmap_client.compare_submission(
                    challenge_name=submission.challenge.title,
                    user_name=getattr(submission.user, "name", None) or str(submission.user.id),
                    image_path=submission_image_path,
                    ground_truth_path=ground_truth_path,
                    submission_id=str(submission.id),
                )

                if isinstance(result, tuple):
                    similarity_score, diff_path = result
                else:
                    similarity_score = result
                    diff_path = None

                submission.similarity_score = similarity_score
                update_fields = ["similarity_score"]
                if diff_path and hasattr(submission, "diff_image"):
                    submission.diff_image = diff_path
                    update_fields.append("diff_image")
                submission.save(update_fields=update_fields)

                logger.info(
                    f"Calculated similarity score {similarity_score} for submission {submission_id}"
                )

            except HeatmapAPIError as exc:
                logger.warning(
                    f"Heatmap comparison failed for submission {submission_id}: {exc}. "
                    f"Submission will be marked complete without similarity score."
                )
                submission.similarity_score = None
                submission.save(update_fields=["similarity_score"])
        else:
            logger.info(
                f"No ground truth or preview image for challenge {submission.challenge.id}, skipping comparison"
            )
            submission.similarity_score = None
            submission.save(update_fields=["similarity_score"])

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
            "diff_image": f"{settings.MEDIA_URL.rstrip('/')}/{diff_path}" if diff_path else None,
        }

    except Submission.DoesNotExist:
        logger.error(f"Submission {submission_id} not found")
        raise

    except (RenderSizeError, RenderValidationError) as exc:
        logger.error(f"Permanent render validation error for submission {submission_id}: {exc}")
        try:
            submission = Submission.objects.get(id=submission_id)
            submission.status = "failed"
            submission.error_message = str(exc)
            submission.save(update_fields=["status", "error_message"])
        except Submission.DoesNotExist:
            pass
        return None

    except (RenderTimeoutError, RenderError, Exception) as exc:
        logger.error(
            f"Error processing submission {submission_id} (attempt {attempt}/{max_attempts}): {exc}"
        )

        non_retryable = (
            "not found",
            "DoesNotExist",
            "permission",
            "Competition ended",
            "COMPETITION",
        )
        is_permanent = any(keyword.lower() in str(exc).lower() for keyword in non_retryable)

        if is_permanent or attempt >= max_attempts:
            try:
                submission = Submission.objects.get(id=submission_id)
                submission.status = "failed"
                submission.error_message = f"[Attempt {attempt}/{max_attempts}] {exc}"
                submission.save(update_fields=["status", "error_message"])
                logger.error(
                    f"Submission {submission_id} permanently failed after {attempt} attempt(s)"
                )
            except Submission.DoesNotExist:
                pass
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

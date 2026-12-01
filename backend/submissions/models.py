from pathlib import Path
from typing import Optional

from django.conf import settings
from django.db import models


class Submission(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='submissions',
        db_index=True,
    )
    challenge = models.ForeignKey(
        'challenges.Challenge',
        on_delete=models.CASCADE,
        related_name='submissions',
        db_index=True,
    )
    html_code = models.TextField(max_length=10000)
    css_code = models.TextField(max_length=10000)
    code_length = models.IntegerField(
        help_text="Total character count of HTML + CSS"
    )
    rendered_image = models.ImageField(
        upload_to='submission_renders/',
        blank=True,
        null=True,
        help_text="Rendered PNG screenshot of submission",
    )
    diff_image = models.ImageField(
        upload_to='submission_renders/',
        blank=True,
        null=True,
        help_text="Heatmap diff PNG comparing rendered submission against target",
    )
    similarity_score = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        blank=True,
        null=True,
        help_text="Similarity score from heatmap comparison (0.0-1.0)",
    )
    status = models.CharField(
        max_length=20,
        choices=[
            ('queued', 'Queued'),
            ('rendering', 'Rendering'),
            ('scoring', 'Scoring'),
            ('completed', 'Completed'),
            ('failed', 'Failed'),
        ],
        default='queued',
        help_text="Current processing status of the submission",
    )
    error_message = models.TextField(
        blank=True,
        null=True,
        help_text="Error details if processing failed",
    )
    is_auto_save = models.BooleanField(
        default=False,
        help_text="True if auto-saved on session timeout, False if manually submitted",
    )
    submission_count = models.IntegerField(
        default=1,
        help_text="Number of times user has submitted (max 2 manual submissions)",
    )
    submitted_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Submission'
        verbose_name_plural = 'Submissions'
        db_table = 'submissions'
        indexes = [
            models.Index(fields=['user', 'challenge']),
            models.Index(fields=['challenge']),
            models.Index(fields=['submitted_at']),
            models.Index(fields=['status']),
            models.Index(fields=['similarity_score']),
        ]
        ordering = ['-submitted_at']

    @property
    def diff_image_relative_path(self) -> Optional[str]:
        if self.diff_image:
            return self.diff_image.name
        if self.rendered_image:
            render_path = Path(self.rendered_image.name)
            return render_path.with_name(f"diff_{render_path.stem}.png").as_posix()
        return None

    def save(self, *args, **kwargs):
        self.code_length = len(self.html_code or '') + len(self.css_code or '')
        if 'update_fields' in kwargs and kwargs['update_fields'] is not None:
            update_fields = set(kwargs['update_fields'])
            if 'html_code' in update_fields or 'css_code' in update_fields:
                update_fields.add('code_length')
                kwargs['update_fields'] = list(update_fields)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.htp_id} - {self.challenge.title}"

"""Small durable records owned by the Django adapter."""

from __future__ import annotations

from django.db import models
from django.utils import timezone


class RateLimitBucket(models.Model):
    """CAS-updated schedule for a globally shared paced task limit."""

    key = models.CharField(max_length=255, primary_key=True)
    next_allowed_at = models.DateTimeField(default=timezone.now)
    version = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "taskferry_rate_limit_bucket"


__all__ = ["RateLimitBucket"]

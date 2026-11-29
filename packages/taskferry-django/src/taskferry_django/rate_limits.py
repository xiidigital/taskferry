"""Database-backed, shared paced dispatch scheduling for Django tasks."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import cast

from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, ProgrammingError
from django.db.models import F
from django.db.models.functions import Now


def reserve_rate_limit_slot(
    key: str,
    interval_seconds: float,
    *,
    not_before: datetime | None = None,
    attempts: int = 100,
) -> datetime:
    """Atomically reserve the next dispatch slot using the configured Django DB.

    A versioned compare-and-swap update works on databases without
    ``SELECT .. FOR UPDATE`` support as well as PostgreSQL. The database clock
    is used for the reservation so workers with modest clock skew still share
    one schedule.
    """
    from .models import RateLimitBucket

    if not key or len(key) > 255:
        raise ValueError("rate limit key must contain 1 to 255 characters")
    if interval_seconds <= 0:
        raise ValueError("rate limit interval_seconds must be positive")

    for _ in range(attempts):
        try:
            RateLimitBucket.objects.get_or_create(key=key, defaults={"next_allowed_at": Now()})
            bucket = RateLimitBucket.objects.annotate(database_now=Now()).get(pk=key)
            slot = max(bucket.database_now, bucket.next_allowed_at)
            if not_before is not None:
                slot = max(slot, not_before)
            updated = RateLimitBucket.objects.filter(pk=key, version=bucket.version).update(
                next_allowed_at=slot + timedelta(seconds=interval_seconds),
                version=F("version") + 1,
                updated_at=Now(),
            )
            if updated == 1:
                return cast(datetime, slot)
        except (OperationalError, ProgrammingError) as exc:
            message = str(exc).lower()
            if "no such table" in message or "does not exist" in message:
                raise ImproperlyConfigured(
                    "Taskferry's rate-limit table is missing; run `python manage.py migrate`"
                ) from exc
            # SQLite can report a brief lock conflict under concurrent tests or
            # local workers. Retry that contention; surface other DB failures.
            if "locked" not in message:
                raise
            time.sleep(0.005)
            continue
        time.sleep(0.001)

    raise OperationalError(
        f"could not reserve a task rate-limit slot for {key!r} after {attempts} attempts"
    )


__all__ = ["reserve_rate_limit_slot"]

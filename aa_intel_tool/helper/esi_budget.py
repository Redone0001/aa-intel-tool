"""Bound ESI work across scans and workers without sleeping in web requests."""

# Standard Library
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta

# Django
from django.db import transaction
from django.utils import timezone

# AA Intel Tool
from aa_intel_tool.app_settings import AppSettings
from aa_intel_tool.models import EsiRequestBudget


class EsiUnavailable(Exception):
    """Stop ESI work and retain whatever the scan has resolved already."""


_scan_requests = ContextVar("intel_tool_scan_requests", default=None)


@contextmanager
def scan_requests():
    """Share one per-scan allowance across every lookup in the context."""
    if in_scan():
        yield
        return
    token = _scan_requests.set(0)
    try:
        yield
    finally:
        _scan_requests.reset(token)


def in_scan():
    """Whether this operation belongs to a guarded scan."""
    return _scan_requests.get() is not None


def reserve_request():
    """Reserve before calling ESI; row locking serializes concurrent workers."""
    count = _scan_requests.get()
    if count is None:
        return
    if count >= max(1, AppSettings.INTELTOOL_ESI_REQUESTS_PER_SCAN or 30):
        raise EsiUnavailable("The ESI request allowance for this scan was reached.")
    now = timezone.now()
    with transaction.atomic():
        EsiRequestBudget.objects.get_or_create(
            name="scans", defaults={"window_started": now}
        )
        budget = EsiRequestBudget.objects.select_for_update().get(name="scans")
        if budget.blocked_until and budget.blocked_until > now:
            raise EsiUnavailable(
                "ESI lookups are temporarily paused. Please try later."
            )
        if now >= budget.window_started + timedelta(seconds=60):
            budget.window_started = now
            budget.requests = 0
        if budget.requests >= max(
            1, AppSettings.INTELTOOL_ESI_REQUESTS_PER_MINUTE or 60
        ):
            raise EsiUnavailable("The shared ESI request allowance was reached.")
        budget.requests += 1
        budget.save()
    _scan_requests.set(count + 1)


def pause_requests(seconds=60):
    """Prevent subsequent scans from immediately hitting a failing API again."""
    until = timezone.now() + timedelta(seconds=max(60, float(seconds)))
    with transaction.atomic():
        EsiRequestBudget.objects.get_or_create(
            name="scans", defaults={"window_started": timezone.now()}
        )
        budget = EsiRequestBudget.objects.select_for_update().get(name="scans")
        if not budget.blocked_until or until > budget.blocked_until:
            budget.blocked_until = until
            budget.save(update_fields=["blocked_until"])

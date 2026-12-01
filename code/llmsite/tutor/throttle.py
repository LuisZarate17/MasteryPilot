"""Limit wrong-password attempts, per account and per address.

Failures are rows in FailedLogin rather than cache entries because gunicorn can
run several workers that share no memory. A lock is never stored: it is
computed from the failures still inside LOGIN_FAILURE_WINDOW, so it clears
itself as they age out.
"""

import ipaddress
import math
from datetime import timedelta

from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.signals import user_login_failed
from django.core.exceptions import PermissionDenied, ValidationError
from django.dispatch import receiver
from django.utils import timezone

from .models import FailedLogin


def client_address(request):
    """The address the per-address limit counts, or "" if none is usable."""
    remote = request.META.get("REMOTE_ADDR", "")
    if settings.TRUST_X_FORWARDED_FOR:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
        if forwarded:
            # Rightmost: the address our own proxy saw. Earlier entries are
            # whatever the client chose to send.
            candidate = forwarded.split(",")[-1].strip()
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                pass
            else:
                return candidate
    try:
        ipaddress.ip_address(remote)
    except ValueError:
        return ""
    return remote


def _lock_end(times, limit):
    """When a count of len(times) failures drops below *limit*, or None if it is below already.

    *times* are the in-window failure times, oldest first.
    """
    n = len(times)
    if n < limit:
        return None
    return times[n - limit] + settings.LOGIN_FAILURE_WINDOW


def lock_remaining(username, address):
    """How long until sign-in is allowed again for this account and address, or None."""
    since = timezone.now() - settings.LOGIN_FAILURE_WINDOW
    recent = FailedLogin.objects.filter(at__gt=since).order_by("at")

    ends = [_lock_end(
        list(recent.filter(username=username.casefold()).values_list("at", flat=True)),
        settings.LOGIN_FAILURES_PER_ACCOUNT,
    )]
    if address:
        ends.append(_lock_end(
            list(recent.filter(address=address).values_list("at", flat=True)),
            settings.LOGIN_FAILURES_PER_ADDRESS,
        ))
    ends = [end for end in ends if end is not None]
    if not ends:
        return None
    remaining = max(ends) - timezone.now()
    return remaining if remaining > timedelta(0) else None


def record_failure(username, address):
    now = timezone.now()
    # Pruning here keeps the table small without a scheduled job.
    FailedLogin.objects.filter(at__lte=now - settings.LOGIN_FAILURE_WINDOW).delete()
    FailedLogin.objects.create(username=username.casefold(), address=address, at=now)


def clear_account(username):
    """Forget an account's failures; an admin setting a new password unlocks it."""
    FailedLogin.objects.filter(username=username.casefold()).delete()


def locked_message(remaining):
    minutes = max(1, math.ceil(remaining.total_seconds() / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return f"Too many failed sign-ins. Try again in about {minutes} {unit}."


class LoginThrottleBackend:
    """Refuses a locked account before ModelBackend looks at the password."""

    def authenticate(self, request, username=None, **kwargs):
        # Only web requests are throttled; client.login() and scripts pass no request.
        if request is None or username is None:
            return None
        if lock_remaining(username, client_address(request)) is not None:
            # Tells the failure receiver not to count this refused attempt,
            # so retrying during a lock does not extend it.
            request._login_locked = True
            raise PermissionDenied("Too many failed sign-ins.")
        return None

    def get_user(self, user_id):
        # This backend is first in AUTHENTICATION_BACKENDS, so it is the one
        # Django's test client force_login() records in the session; returning
        # None here would make every such session anonymous.
        return ModelBackend().get_user(user_id)


@receiver(user_login_failed)
def count_failed_login(sender, credentials, request=None, **kwargs):
    username = credentials.get("username")
    if request is None or not username or getattr(request, "_login_locked", False):
        return
    record_failure(username, client_address(request))


class ThrottledLoginMixin:
    """Checks the lock before the password, so a locked account is refused even with the right one."""

    def clean(self):
        username = self.cleaned_data.get("username")
        if username:
            remaining = lock_remaining(username, client_address(self.request))
            if remaining is not None:
                self.request._login_locked = True
                raise ValidationError(locked_message(remaining), code="locked")
        return super().clean()


class ThrottledAuthenticationForm(ThrottledLoginMixin, AuthenticationForm):
    pass


class ThrottledAdminAuthenticationForm(ThrottledLoginMixin, AdminAuthenticationForm):
    pass

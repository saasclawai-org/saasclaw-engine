"""Free-tier daily usage limits for platform-key users.

Users who bring their own provider key (BYOK) are unlimited - they pay
their own LLM bill. Users riding platform keys get a daily cap so a
launch spike (Product Hunt, etc.) cannot run away with the platform's
token budget.

Tuning (env vars read by the app process; 0 disables a limit):
  SAASCLAW_FREE_DAILY_TOKEN_LIMIT    default 200000
  SAASCLAW_FREE_DAILY_MESSAGE_LIMIT  default 50
"""
import logging
import os
from datetime import timedelta

from django.db.models import Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

DEFAULT_TOKEN_LIMIT = 200_000
DEFAULT_MESSAGE_LIMIT = 50


def _env_int(name, default):
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r - using default %s", name, raw, default)
        return default


def get_daily_limits():
    """Return (token_limit, message_limit). 0 = unlimited / disabled."""
    return (
        _env_int("SAASCLAW_FREE_DAILY_TOKEN_LIMIT", DEFAULT_TOKEN_LIMIT),
        _env_int("SAASCLAW_FREE_DAILY_MESSAGE_LIMIT", DEFAULT_MESSAGE_LIMIT),
    )


def user_has_own_provider_key(user):
    """True when the user has an active, non-platform (BYOK) provider key."""
    from saasclaw_engine.studio_models.models import ProviderKey

    return ProviderKey.objects.filter(
        user=user, is_active=True, is_platform=False
    ).exists()


def check_daily_usage(user):
    """Return an over-limit info dict, or None when the user may proceed.

    Exempt: staff/superusers, BYOK users, installs with limits disabled.
    """
    token_limit, message_limit = get_daily_limits()
    if not token_limit and not message_limit:
        return None
    if not user or user.is_staff or user.is_superuser:
        return None
    if user_has_own_provider_key(user):
        return None

    from saasclaw_engine.studio_models.models import AgentMessage, TokenUsage

    cutoff = timezone.now() - timedelta(hours=24)
    tokens_used = (
        TokenUsage.objects.filter(user=user, created_at__gte=cutoff)
        .aggregate(total=Sum("total_tokens"))["total"]
        or 0
    )
    messages_used = AgentMessage.objects.filter(
        session__user=user, role="user", created_at__gte=cutoff
    ).count()

    over = None
    if message_limit and messages_used >= message_limit:
        over = "message"
    if token_limit and tokens_used >= token_limit:
        over = over or "token"
    if not over:
        return None

    return {
        "limit_hit": over,
        "tokens_used": tokens_used,
        "token_limit": token_limit,
        "messages_used": messages_used,
        "message_limit": message_limit,
    }

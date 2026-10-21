"""Signals for the integrations app.

Auto-provisions a Penpot account when a new user signs up on SaaSClaw.

PH-readiness gate 2: provisioning used to run INLINE in the post_save
signal - a dead Penpot backend turned every signup into a ~14s request.
Provisioning is now (a) gated on SiteSettings.penpot_enabled and
(b) executed on the celery worker, never in the request path.
"""
import logging

from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)
User = get_user_model()


@receiver(post_save, sender=User, dispatch_uid="auto_provision_penpot")
def auto_provision_penpot(sender, instance, created, **kwargs):
    """When a new user is created, queue async Penpot provisioning."""
    if not created:
        return

    # Respect the platform kill-switch. Fresh installs without a
    # SiteSettings row default to provisioned-on (model default True).
    try:
        from saasclaw_engine.studio_models.models import SiteSettings

        settings_row = SiteSettings.objects.first()
        if settings_row and not settings_row.penpot_enabled:
            return
    except Exception as e:  # DB hiccup - never break registration
        logger.warning("Penpot flag check failed, queueing anyway: %s", e)

    # Never block signup on a docker exec / HTTP call - and never break
    # it on a missing broker either (celery down = provisioning skipped).
    from .tasks import provision_penpot_account

    try:
        provision_penpot_account.delay(instance.pk)
    except Exception as e:
        logger.error("Penpot provisioning not queued for %s: %s", instance.username, e)

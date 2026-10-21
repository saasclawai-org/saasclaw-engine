"""Celery tasks for the integrations app."""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=2, default_retry_delay=120)
def provision_penpot_account(self, user_id):
    """Provision a Penpot account for a newly registered user.

    Runs on the celery worker so registration never waits on Penpot
    (a dead backend used to add ~14s to every signup).
    """
    from django.contrib.auth import get_user_model

    from .penpot_views import _provision_penpot_account

    User = get_user_model()
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.warning("Penpot provision skipped - user %s gone", user_id)
        return

    try:
        _provision_penpot_account(user)
        logger.info("Auto-provisioned Penpot account for new user %s", user.username)
    except Exception as exc:
        logger.error("Auto-provision Penpot failed for %s: %s", user.username, exc)
        raise self.retry(exc=exc)

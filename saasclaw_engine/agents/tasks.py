import os
from celery import shared_task

from saasclaw_engine.deployments.service import deploy_preview, deploy_production


@shared_task(bind=True, queue="deploy")
def run_preview_deploy_job(self, project_id: int, user_id: int | None = None, session_id: str | None = None) -> int:
    """Deploy project to preview.

    If session_id is provided and the deploy fails, build errors are injected
    back into the wizard session as an AgentMessage so the agent can self-correct.
    """
    import logging, traceback
    logger = logging.getLogger(__name__)
    from django.contrib.auth import get_user_model
    from saasclaw_engine.projects.models import Project

    User = get_user_model()
    project = Project.objects.get(id=project_id)
    user = User.objects.get(id=user_id) if user_id else None
    try:
        deployment = deploy_preview(project, triggered_by=user)
        # Queue async screenshot after successful deploy
        take_screenshot.delay(project.slug)

        # Notify the wizard session of successful deploy
        if session_id:
            try:
                from saasclaw_engine.studio_models.models import AgentMessage
                AgentMessage.objects.create(
                    session_id=session_id,
                    role="assistant",
                    content=f"✅ **Deploy succeeded.** Your changes are live at https://{project.slug}.preview.saasclaw.ai/",
                    tool_call={"_deploy_success": True},
                )
            except Exception:
                pass

        return deployment.id
    except Exception as exc:
        logger.error("Deploy task failed:\n%s", traceback.format_exc())

        # Feed build errors back into the wizard session so the agent can self-correct
        if session_id:
            try:
                from saasclaw_engine.studio_models.models import AgentMessage
                error_text = str(exc)
                # Keep it concise — extract the most useful part of the error
                lines = error_text.split('\n')
                useful_lines = []
                for line in lines:
                    stripped = line.strip()
                    if any(kw in stripped.lower() for kw in [
                        'error:', 'failed', 'cannot find', 'module not found',
                        'syntaxerror', 'typeerror', 'referenceerror',
                        'is not defined', 'unexpected', 'npm err',
                        'building', 'command failed', 'no such file',
                        'import error', 'migration',
                    ]):
                        useful_lines.append(stripped)
                if useful_lines:
                    summary = '\n'.join(useful_lines[:15])
                else:
                    summary = error_text[:2000]

                AgentMessage.objects.create(
                    session_id=session_id,
                    role="assistant",
                    content=(
                        "🔴 **Build failed during deploy.** The error was:\n\n"
                        f"```\n{summary}\n```\n\n"
                        "Fix the issue above and deploy again. "
                        "Use web_search to look up unfamiliar errors."
                    ),
                    tool_call={"_build_error": True},
                )
                logger.info("Injected build error feedback into session %s", session_id)
            except Exception as inject_exc:
                logger.warning("Failed to inject build error into session %s: %s", session_id, inject_exc)

        # Re-raise with the full error message so the wizard agent can read
        # the actual build/compile errors and attempt to fix them.
        raise RuntimeError(str(exc)) from exc


@shared_task(bind=True)
def run_agent_subtask(self, agent_task_id: int | str, model_override: str | None = None) -> str:
    """Run an agent task in the background via Celery.

    Creates a session, runs the agent loop, and updates the task status.
    """
    import logging, traceback
    logger = logging.getLogger(__name__)
    import django
    django.setup()

    from saasclaw_engine.agents.models import AgentTask
    from saasclaw_engine.studio_models.models import Workspace, AgentSession, AgentMessage
    from saasclaw_engine.agent.runner import run_agent

    try:
        task = AgentTask.objects.get(id=agent_task_id)
    except AgentTask.DoesNotExist:
        logger.error("AgentTask %s not found", agent_task_id)
        return f"error: task {agent_task_id} not found"

    task.status = AgentTask.Status.RUNNING
    task.started_at = django.utils.timezone.now()
    task.save(update_fields=["status", "started_at"])

    project = task.project
    try:
        # Get or create a workspace for this project
        ws = Workspace.objects.filter(project=project, is_active=True).first()
        if not ws:
            return f"error: no active workspace for project {project.slug}"

        workspace_path = ws.local_path

        # Create a session for this subtask
        session = AgentSession.objects.create(
            project=project,
            workspace=ws,
            user=task.requested_by,
            title=f"Subtask: {task.prompt[:80]}",
            status="running",
        )
        task.session_key = str(session.id)
        task.save(update_fields=["session_key"])

        # Run the agent
        messages = run_agent(
            workspace_path=workspace_path,
            project_name=project.name,
            conversation=[],
            user_message=task.prompt,
            model=model_override,
            project_id=project.id,
            session_id=str(session.id),
        )

        # Extract final result
        final_content = ""
        for msg in reversed(messages):
            if msg.get("role") == "assistant" and msg.get("content"):
                final_content = msg["content"]
                break

        task.status = AgentTask.Status.SUCCEEDED
        task.result_summary = final_content[:1000]
        task.finished_at = django.utils.timezone.now()
        task.save(update_fields=["status", "result_summary", "finished_at"])

        session.status = "ended"
        session.completed_at = django.utils.timezone.now()
        session.save(update_fields=["status", "completed_at"])

        return str(task.id)

    except Exception as exc:
        logger.error("Agent subtask %s failed: %s", agent_task_id, traceback.format_exc())
        task.status = AgentTask.Status.FAILED
        task.error_message = str(exc)[:1000]
        task.finished_at = django.utils.timezone.now()
        task.save(update_fields=["status", "error_message", "finished_at"])
        raise


@shared_task(bind=True)
def run_production_deploy_job(self, project_id: int, user_id: int | None = None) -> int:
    from django.contrib.auth import get_user_model
    from saasclaw_engine.projects.models import Project

    User = get_user_model()
    project = Project.objects.get(id=project_id)
    user = User.objects.get(id=user_id) if user_id else None
    deployment = deploy_production(project, triggered_by=user)
    take_screenshot.delay(project.slug)
    return deployment.id


@shared_task
def cleanup_stale_sessions():
    """Auto-end agent sessions idle for more than 15 minutes."""
    import django
    django.setup()
    from django.utils import timezone
    from datetime import timedelta
    from saasclaw_engine.studio_models.models import AgentSession

    cutoff = timezone.now() - timedelta(minutes=15)
    ended = AgentSession.objects.filter(
        status__in=['running', 'idle'],
        updated_at__lt=cutoff,
    ).update(status='ended', updated_at=timezone.now())
    return ended


@shared_task(queue='deploy', acks_late=True, max_retries=1)
def take_screenshot(slug: str) -> bool:
    """Take a screenshot of the preview URL and save to the project directory.

    Runs asynchronously after deploy so it doesn't block anything.
    Uses Playwright Chromium headless.
    """
    import logging, traceback
    logger = logging.getLogger(__name__)
    from pathlib import Path
    from saasclaw_engine.projects.models import Project

    try:
        project = Project.objects.get(slug=slug)
        # Try preview first, fall back to production
        url = None
        for env_name in ('preview', 'production'):
            env = project.environments.filter(name=env_name).first()
            if env and env.domain:
                url = f'https://{env.domain}'
                break
        if not url:
            logger.info('No domain for %s, skipping screenshot', slug)
            return False
        project_dir = Path(project.workspace_root) if project.workspace_root else None
        if not project_dir or not project_dir.exists():
            project_dir = Path(os.environ.get('SAASCLAW_PROJECTS_BASE', '/srv/saasclaw/projects')) / slug
        project_dir.mkdir(parents=True, exist_ok=True)
        screenshot_path = project_dir / 'screenshot.png'

        from playwright.sync_api import sync_playwright
        import time
        time.sleep(3)  # let the app settle

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={'width': 1280, 'height': 720})
            page.goto(url, wait_until='networkidle', timeout=15000)
            page.screenshot(path=str(screenshot_path), full_page=False)
            browser.close()

        if screenshot_path.exists() and screenshot_path.stat().st_size > 1000:
            logger.info('Screenshot saved for %s (%d bytes)', slug, screenshot_path.stat().st_size)
            return True
        else:
            logger.warning('Screenshot for %s was too small or missing', slug)
            return False
    except Exception:
        logger.warning('Screenshot failed for %s:\n%s', slug, traceback.format_exc())
        return False


@shared_task
def check_trial_expiry():
    """Check for trials expiring soon and send email notifications.

    Sends emails at:
    - 3 days before expiry ("ending soon")
    - 1 day before expiry ("last day")
    - On expiry ("trial ended")

    Also downgrades expired trials to free plan.
    """
    import logging
    from datetime import timedelta
    from django.utils import timezone
    from django.template.loader import render_to_string
    from django.core.mail import send_mail
    from django.conf import settings

    logger = logging.getLogger(__name__)

    try:
        from accounts.models import Subscription
    except ImportError:
        logger.warning("accounts.models not available, skipping trial check")
        return

    now = timezone.now()

    # 3-day warning
    for sub in Subscription.objects.filter(
        status='trialing',
        trial_end__gte=now + timedelta(days=2),
        trial_end__lte=now + timedelta(days=4),
    ):
        _send_trial_email(sub, days_left=3)

    # 1-day warning
    for sub in Subscription.objects.filter(
        status='trialing',
        trial_end__gte=now + timedelta(hours=12),
        trial_end__lte=now + timedelta(days=2),
    ):
        _send_trial_email(sub, days_left=1)

    # Expired — downgrade and notify
    for sub in Subscription.objects.filter(
        status='trialing',
        trial_end__lt=now,
    ):
        sub.status = 'active'
        sub.plan = 'free'
        sub.save(update_fields=['status', 'plan'])
        _send_trial_email(sub, days_left=0)
        logger.info("Trial expired for %s, downgraded to free", sub.user.username)

    return "done"


def _send_trial_email(sub, days_left):
    """Send a trial expiry notification email."""
    import logging
    from django.template.loader import render_to_string
    from django.core.mail import send_mail
    from django.conf import settings

    logger = logging.getLogger(__name__)

    if not sub.user.email:
        logger.warning("No email for user %s, skipping trial notification", sub.user.username)
        return

    subject = "Your SaaSClaw trial is ending soon" if days_left > 0 else "Your SaaSClaw trial has ended"

    try:
        html_body = render_to_string('emails/trial_expiring.html', {
            'user': sub.user,
            'trial_end': sub.trial_end,
            'days_left': days_left,
        })
    except Exception:
        # Template not found — send plain text
        if days_left > 0:
            text = f"Hi {sub.user.username},\n\nYour SaaSClaw free trial ends in {days_left} day(s).\nUpgrade to Pro at https://saasclaw.ai/pricing/\n\nSaaSClaw"
        else:
            text = f"Hi {sub.user.username},\n\nYour SaaSClaw free trial has ended. You've been moved to the Free plan.\nUpgrade to Pro at https://saasclaw.ai/pricing/\n\nSaaSClaw"
        html_body = None

    try:
        send_mail(
            subject=subject,
            message=text if html_body is None else "",
            html_message=html_body,
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'saasclaw@gmail.com'),
            recipient_list=[sub.user.email],
            fail_silently=True,
        )
        logger.info("Sent trial email to %s (%d days left)", sub.user.email, days_left)
    except Exception as exc:
        logger.warning("Failed to send trial email to %s: %s", sub.user.email, exc)


@shared_task(queue='celery')
def hubspot_daily_sync():
    """Run daily HubSpot data sync and health report.

    Syncs companies, contacts, and tickets from HubSpot to local DB,
    then generates a health report.
    """
    import logging
    from django.core.management import call_command

    logger = logging.getLogger(__name__)
    logger.info("Starting daily HubSpot sync...")

    try:
        call_command('hubspot_sync', project='hubspot-health-checker')
        logger.info("HubSpot sync completed successfully")
    except Exception as exc:
        logger.error("HubSpot sync failed: %s", exc)
        raise

    try:
        call_command('hubspot_health_report', project='hubspot-health-checker')
        logger.info("HubSpot health report generated successfully")
    except Exception as exc:
        logger.error("HubSpot health report failed: %s", exc)
        # Don't re-raise — sync is the important part, report is nice-to-have

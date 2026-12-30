"""Regression tests for _project_status_tool (2026-12-30).

``section="all"`` used to read ``project.runtime`` — a field Project does not have
(the runtime kind lives on each Environment). That raised AttributeError: HTTP 500
on GET /api/v1/projects/<slug>/status/ and a failing wizard ``project_status`` tool.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase

from saasclaw_engine.agent.tools import _project_status_tool
from saasclaw_engine.deployments.models import Environment
from saasclaw_engine.projects.models import Project
from saasclaw_engine.studio_models.models import Workspace

PATH = "/tmp/does-not-exist-project-status-test"


class ProjectStatusToolTests(TestCase):
    def setUp(self):
        # Same pattern as test_security_scan.py: creating a user fires the Penpot
        # auto-provision signal, whose task module needs celery (absent in the test env).
        from django.db.models.signals import post_save
        from saasclaw_engine.integrations.signals import auto_provision_penpot
        user_model = get_user_model()
        post_save.disconnect(dispatch_uid="auto_provision_penpot", sender=user_model)
        self.addCleanup(post_save.connect, auto_provision_penpot, sender=user_model,
                        dispatch_uid="auto_provision_penpot")
        self.user = user_model.objects.create_user(username="pstuser", password="pass")
        self.project = Project.objects.create(
            owner=self.user, name="Status Project", slug="status-project", framework="html",
        )
        Workspace.objects.create(project=self.project, user=self.user, local_path=PATH)

    def test_all_section_without_environments(self):
        out = _project_status_tool(PATH, "all")
        self.assertIn("=== Project Info ===", out)
        self.assertIn("Slug: status-project", out)
        self.assertIn("Runtime: html", out)          # falls back to the framework
        self.assertIn("Framework: html", out)

    def test_all_section_lists_environment_runtime_kinds(self):
        Environment.objects.create(
            project=self.project, name=Environment.Name.PREVIEW, slug="status-project-preview",
            domain="status-project.preview.saasclaw.ai", runtime_kind=Environment.RuntimeKind.DJANGO,
        )
        out = _project_status_tool(PATH, "all")
        self.assertIn("Runtime: preview: django", out)

    def test_unknown_workspace_path(self):
        self.assertEqual(_project_status_tool("/tmp/nowhere-xyz", "all"), "Error: cannot resolve project.")

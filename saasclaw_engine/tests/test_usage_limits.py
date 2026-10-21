"""Tests for free-tier daily usage limits (PH-readiness gate 3)."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from saasclaw_engine.projects.models import Project
from saasclaw_engine.public_api.usage_limits import (
    check_daily_usage,
    get_daily_limits,
    user_has_own_provider_key,
)
from saasclaw_engine.studio_models.models import (
    AgentMessage,
    AgentSession,
    ProviderKey,
    TokenUsage,
)

LIMITS = {
    "SAASCLAW_FREE_DAILY_TOKEN_LIMIT": "1000",
    "SAASCLAW_FREE_DAILY_MESSAGE_LIMIT": "2",
}


class DailyLimitTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("freeuser", "free@example.com", "pass12345")
        self.project = Project.objects.create(
            owner=self.user, name="T", slug="t", framework="django"
        )
        self.session = AgentSession.objects.create(project=self.project, user=self.user)

    def _seed(self, tokens=0, messages=0):
        if tokens:
            TokenUsage.objects.create(
                project=self.project,
                user=self.user,
                provider="zai",
                model="glm-5-turbo",
                prompt_tokens=0,
                completion_tokens=tokens,
                total_tokens=tokens,
            )
        for _ in range(messages):
            AgentMessage.objects.create(
                session=self.session, role="user", content="hi", tool_call={}
            )

    @mock.patch.dict("os.environ", LIMITS)
    def test_under_limit_ok(self):
        self._seed(tokens=100, messages=1)
        self.assertIsNone(check_daily_usage(self.user))

    @mock.patch.dict("os.environ", LIMITS)
    def test_token_limit_blocks(self):
        self._seed(tokens=1001, messages=0)
        result = check_daily_usage(self.user)
        self.assertIsNotNone(result)
        self.assertEqual(result["limit_hit"], "token")

    @mock.patch.dict("os.environ", LIMITS)
    def test_message_limit_blocks(self):
        self._seed(tokens=0, messages=2)
        result = check_daily_usage(self.user)
        self.assertIsNotNone(result)
        self.assertEqual(result["limit_hit"], "message")

    @mock.patch.dict("os.environ", LIMITS)
    def test_staff_exempt(self):
        self.user.is_staff = True
        self.user.save()
        self._seed(tokens=99999, messages=99)
        self.assertIsNone(check_daily_usage(self.user))

    @mock.patch.dict("os.environ", LIMITS)
    def test_byok_exempt(self):
        ProviderKey.objects.create(
            user=self.user, provider="openai", api_key="sk-x", is_active=True, is_platform=False
        )
        self.assertTrue(user_has_own_provider_key(self.user))
        self._seed(tokens=99999, messages=99)
        self.assertIsNone(check_daily_usage(self.user))

    @mock.patch.dict("os.environ", LIMITS)
    def test_platform_key_does_not_exempt(self):
        ProviderKey.objects.create(
            user=self.user, provider="groq", api_key="gsk-x", is_active=True, is_platform=True
        )
        self.assertFalse(user_has_own_provider_key(self.user))
        self._seed(tokens=1001, messages=0)
        self.assertIsNotNone(check_daily_usage(self.user))

    @mock.patch.dict(
        "os.environ",
        {"SAASCLAW_FREE_DAILY_TOKEN_LIMIT": "0", "SAASCLAW_FREE_DAILY_MESSAGE_LIMIT": "0"},
    )
    def test_disabled_limits(self):
        self._seed(tokens=99999, messages=99)
        self.assertIsNone(check_daily_usage(self.user))

    @mock.patch.dict("os.environ", LIMITS)
    def test_usage_older_than_24h_ignored(self):
        self._seed(tokens=5000, messages=10)
        old = timezone.now() - timedelta(hours=30)
        TokenUsage.objects.filter(user=self.user).update(created_at=old)
        AgentMessage.objects.all().update(created_at=old)
        self.assertIsNone(check_daily_usage(self.user))

    def test_defaults(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("SAASCLAW_FREE_DAILY_TOKEN_LIMIT", None)
            os.environ.pop("SAASCLAW_FREE_DAILY_MESSAGE_LIMIT", None)
            token_limit, message_limit = get_daily_limits()
        self.assertEqual(token_limit, 200000)
        self.assertEqual(message_limit, 50)

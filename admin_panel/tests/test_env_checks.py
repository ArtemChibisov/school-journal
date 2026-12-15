from django.test import SimpleTestCase

from admin_panel.env_checks import parse_env_flag, secret_key_problem


class EnvFlagTests(SimpleTestCase):
    def test_an_empty_value_means_not_set(self):
        """`.env.example` ships `CELERY_TASK_ALWAYS_EAGER=`; that must keep the DEBUG default."""

        self.assertTrue(parse_env_flag("", default=True))
        self.assertTrue(parse_env_flag("   ", default=True))
        self.assertFalse(parse_env_flag(None, default=False))

    def test_a_written_value_wins(self):
        self.assertTrue(parse_env_flag("True", default=False))
        self.assertFalse(parse_env_flag("0", default=True))
        self.assertFalse(parse_env_flag("off", default=True))


class SecretKeyTests(SimpleTestCase):
    def test_production_refuses_a_missing_or_placeholder_key(self):
        """Without it Django signs sessions and CSRF tokens with a key anyone can read in the repo."""

        for key in ("", "   ", "dev-insecure-key-change-me", "change-me"):
            with self.subTest(key=key):
                self.assertIsNotNone(secret_key_problem(debug=False, secret_key=key))

    def test_production_accepts_a_real_key(self):
        self.assertIsNone(secret_key_problem(debug=False, secret_key="k" * 50))

    def test_debug_may_use_the_dev_key(self):
        self.assertIsNone(secret_key_problem(debug=True, secret_key="dev-insecure-key-change-me"))


class SettingsDefaultsTests(SimpleTestCase):
    """Settings are loaded in a fresh interpreter, since they read the environment at import."""

    def _load(self, env):
        import os
        import subprocess
        import sys
        from pathlib import Path

        from django.conf import settings

        clean = {k: v for k, v in os.environ.items() if not k.startswith(("DJANGO_", "TELEGRAM_"))}
        clean.update(env)
        clean["DJANGO_SETTINGS_MODULE"] = "admin_panel.settings"
        code = "import django; django.setup(); from django.conf import settings; print(settings.DEBUG)"
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(settings.BASE_DIR),
            env=clean,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_debug_is_off_when_not_set(self):
        result = self._load({"DJANGO_SECRET_KEY": "k" * 50, "DJANGO_ALLOWED_HOSTS": "localhost"})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False")

    def test_production_without_a_secret_key_does_not_start(self):
        result = self._load({"DJANGO_DEBUG": "False", "DJANGO_ALLOWED_HOSTS": "localhost"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY", result.stderr)

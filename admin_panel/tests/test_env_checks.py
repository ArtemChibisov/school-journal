from django.test import SimpleTestCase

from admin_panel.env_checks import parse_env_flag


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

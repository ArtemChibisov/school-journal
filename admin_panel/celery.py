"""The Celery app: long jobs run in the `worker` container instead of threads inside gunicorn.

A thread dies with the web process on every deploy or restart and leaves its run PENDING for
ever. A Celery task survives in the broker until a worker takes it. Tasks are listed explicitly
(`imports`) rather than autodiscovered, so the worker never depends on which apps happen to
import what.
"""

from __future__ import annotations

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "admin_panel.settings")

app = Celery("admin_panel")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.conf.imports = ("jobs.tasks",)

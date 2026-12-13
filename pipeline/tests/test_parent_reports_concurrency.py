import threading
from datetime import date
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase

from jobs.models import JobRun
from pipeline.parent_reports import JOB_TYPE_SEND, SendAlreadyRunning, enqueue
from school_years.models import ClassGroup, SchoolModule, SchoolYear


@skipUnless(connection.vendor == "postgresql", "row locks need a real database")
class ParentSendRaceTests(TransactionTestCase):
    """Two clicks on "send" at the same moment, on two connections."""

    def setUp(self):
        year = SchoolYear.objects.create(name="26/27", is_active=True)
        self.module = SchoolModule.objects.create(
            school_year=year,
            number=SchoolModule.Number.MODULE_1,
            starts_on=date(2026, 9, 1),
            ends_on=date(2026, 10, 2),
        )
        ClassGroup.objects.create(school_year=year, class_code="2А", grade_number=2, tutor_name="Тьютор")

    def test_only_one_of_two_simultaneous_sends_starts(self):
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def click():
            try:
                barrier.wait()
                enqueue(JOB_TYPE_SEND, module=self.module)
                outcomes.append("started")
            except SendAlreadyRunning:
                outcomes.append("refused")
            finally:
                connection.close()

        with patch("pipeline.parent_reports._run_in_thread"):
            threads = [threading.Thread(target=click) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(sorted(outcomes), ["refused", "started"])
        self.assertEqual(JobRun.objects.filter(job_type=JOB_TYPE_SEND).count(), 1)

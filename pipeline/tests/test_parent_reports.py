from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core import mail
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from google_integration.drive import MIME_PDF
from google_integration.fakes import FakeDriveClient
from jobs.models import JobRun
from jobs.tasks import run_job
from notifications.models import NotificationEvent
from pipeline.models import ParentContact
from pipeline.parent_reports import (
    JOB_TYPE_CHECK,
    JOB_TYPE_SEND,
    EmptySelection,
    SendAlreadyRunning,
    _letter_key,
    class_codes_for,
    enqueue,
    run_parent_reports_check,
    run_parent_reports_send,
)
from school_years.models import ClassGroup, SchoolModule, SchoolYear


@override_settings(EMAIL_SEND_PAUSE_SECONDS=0)
class ParentReportsTests(TestCase):
    def setUp(self):
        self.year = SchoolYear.objects.create(name="26/27", is_active=True)
        self.drive = FakeDriveClient()
        self.pdf_root = self.drive.add_folder("PDF 0-3")
        self.senior_pdf_root = self.drive.add_folder("PDF 4-11")
        self.module = SchoolModule.objects.create(
            school_year=self.year,
            number=SchoolModule.Number.MODULE_1,
            starts_on=date(2026, 9, 1),
            ends_on=date(2026, 10, 2),
            docx_folder_0_3_url="https://drive.google.com/drive/folders/docxjunior11",
            docx_folder_4_11_url="https://drive.google.com/drive/folders/docxsenior11",
            pdf_folder_0_3_url=f"https://drive.google.com/drive/folders/{self.pdf_root}",
            pdf_folder_4_11_url=f"https://drive.google.com/drive/folders/{self.senior_pdf_root}",
        )

    def _class(self, class_code, grade_number):
        return ClassGroup.objects.create(
            school_year=self.year,
            class_code=class_code,
            grade_number=grade_number,
            tutor_name="Тьютор",
        )

    def _pdf(self, class_code, student, root=None):
        root = root or self.pdf_root
        module_folder = self.drive.find_child(root, "1 модуль/module")
        module_id = (
            module_folder["id"]
            if module_folder
            else self.drive.add_folder("1 модуль/module", parent_id=root)
        )
        class_folder = self.drive.find_child(module_id, class_code)
        class_id = (
            class_folder["id"]
            if class_folder
            else self.drive.add_folder(class_code, parent_id=module_id)
        )
        return self.drive.add_file(
            f"{class_code} {student}.pdf", parent_id=class_id, mime_type=MIME_PDF
        )

    def _contact(self, class_code, student, *emails):
        return ParentContact.objects.create(
            parallel=int(class_code[0]),
            class_code=class_code,
            student_name=student,
            parent_email_1=emails[0] if emails else "",
            parent_email_2=emails[1] if len(emails) > 1 else "",
        )

    def _check(self, **kwargs):
        return run_parent_reports_check(module=self.module, drive=self.drive, **kwargs)

    def _send(self, **kwargs):
        return run_parent_reports_send(module=self.module, drive=self.drive, **kwargs)

    # -- choosing who the run covers ------------------------------------------------------

    def test_a_parallel_means_all_of_its_classes(self):
        for code in ("4А", "4К1", "4К2"):
            self._class(code, 4)
        self._class("2А", 2)

        self.assertEqual(class_codes_for(self.module, class_codes=None, parallels=[4]),
                         ["4А", "4К1", "4К2"])

    def test_nothing_chosen_means_every_class(self):
        self._class("2А", 2)
        self._class("4А", 4)

        self.assertEqual(class_codes_for(self.module, class_codes=None, parallels=None),
                         ["2А", "4А"])

    def test_a_class_can_be_picked_on_its_own(self):
        self._class("4А", 4)
        self._class("4К1", 4)

        self.assertEqual(class_codes_for(self.module, class_codes=["4К1"], parallels=None), ["4К1"])

    def test_a_selection_that_matches_no_class_is_refused(self):
        """Parallel 4 and a class of parallel 5 have nothing in common; that is not "everyone"."""

        self._class("4А", 4)
        self._class("5А", 5)

        with self.assertRaises(EmptySelection):
            class_codes_for(self.module, class_codes=["5А"], parallels=[4])

    def test_enqueue_refuses_an_empty_selection_before_anything_starts(self):
        self._class("4А", 4)
        self._class("5А", 5)

        with patch("pipeline.parent_reports.queue_job") as thread:
            with self.assertRaises(EmptySelection):
                enqueue(JOB_TYPE_SEND, module=self.module, class_codes=["5А"], parallels=[4])

        thread.assert_not_called()
        self.assertFalse(JobRun.objects.exists())

    def test_the_background_run_does_not_widen_an_empty_class_list_to_every_class(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")
        job_run = JobRun.objects.create(
            job_type=JOB_TYPE_SEND,
            status=JobRun.Status.PENDING,
            params_json={"module_id": self.module.pk, "class_codes": []},
        )

        with patch("pipeline.parent_reports._drive", return_value=self.drive):
            run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual(mail.outbox, [])
        self.assertEqual(job_run.status, JobRun.Status.FAILED)

    def test_enqueue_keeps_what_was_ticked_next_to_the_classes_it_resolved_to(self):
        self._class("4А", 4)
        self._class("4К1", 4)

        with patch("pipeline.parent_reports.queue_job"):
            job_run = enqueue(JOB_TYPE_CHECK, module=self.module, class_codes=["4К1"], parallels=[4])

        self.assertEqual(job_run.params_json["class_codes"], ["4К1"])
        self.assertEqual(job_run.params_json["selected_class_codes"], ["4К1"])
        self.assertEqual(job_run.params_json["parallels"], [4])

    # -- one send at a time ---------------------------------------------------------------

    def _active_send(self, status=JobRun.Status.PENDING, minutes_ago=1):
        return JobRun.objects.create(
            job_type=JOB_TYPE_SEND,
            status=status,
            started_at=timezone.now() - timedelta(minutes=minutes_ago),
            params_json={"module_id": self.module.pk, "class_codes": ["2А"]},
        )

    def test_a_second_send_is_refused_while_one_is_active(self):
        self._class("2А", 2)
        for status in (JobRun.Status.PENDING, JobRun.Status.RUNNING):
            with self.subTest(status=status):
                active = self._active_send(status=status)

                with patch("pipeline.parent_reports.queue_job") as thread:
                    with self.assertRaises(SendAlreadyRunning) as refused:
                        enqueue(JOB_TYPE_SEND, module=self.module)

                thread.assert_not_called()
                self.assertEqual(refused.exception.job_run, active)
                self.assertEqual(JobRun.objects.filter(job_type=JOB_TYPE_SEND).count(), 1)
                active.delete()

    def test_a_test_address_send_is_refused_too_while_a_mailing_runs(self):
        self._class("2А", 2)
        self._active_send()

        with patch("pipeline.parent_reports.queue_job"):
            with self.assertRaises(SendAlreadyRunning):
                enqueue(JOB_TYPE_SEND, module=self.module, test_address="me@school.ge")

    def test_a_check_is_not_blocked_by_an_active_send(self):
        self._class("2А", 2)
        self._active_send()

        with patch("pipeline.parent_reports.queue_job"):
            job_run = enqueue(JOB_TYPE_CHECK, module=self.module)

        self.assertEqual(job_run.job_type, JOB_TYPE_CHECK)

    @override_settings(PARENT_SEND_ACTIVE_TIMEOUT_MINUTES=60)
    def test_an_abandoned_send_is_failed_and_does_not_block(self):
        """A run left behind by a restart never finishes; it must not lock the page forever."""

        self._class("2А", 2)
        abandoned = self._active_send(minutes_ago=61)

        with patch("pipeline.parent_reports.queue_job"):
            job_run = enqueue(JOB_TYPE_SEND, module=self.module)

        abandoned.refresh_from_db()
        self.assertEqual(abandoned.status, JobRun.Status.FAILED)
        self.assertIsNotNone(abandoned.finished_at)
        self.assertEqual(abandoned.result_json["error"]["type"], "abandoned")
        self.assertEqual(job_run.status, JobRun.Status.PENDING)

    def test_a_send_is_allowed_once_the_previous_one_finished(self):
        self._class("2А", 2)
        self._active_send(status=JobRun.Status.SUCCESS)
        self._active_send(status=JobRun.Status.FAILED)

        with patch("pipeline.parent_reports.queue_job"):
            job_run = enqueue(JOB_TYPE_SEND, module=self.module)

        self.assertEqual(job_run.status, JobRun.Status.PENDING)

    def test_enqueue_with_nothing_ticked_still_covers_every_class(self):
        self._class("2А", 2)
        self._class("4А", 4)

        with patch("pipeline.parent_reports.queue_job"):
            job_run = enqueue(JOB_TYPE_CHECK, module=self.module)

        self.assertEqual(job_run.params_json["class_codes"], ["2А", "4А"])
        self.assertEqual(job_run.params_json["selected_class_codes"], [])
        self.assertEqual(job_run.params_json["parallels"], [])

    # -- the check ------------------------------------------------------------------------

    def test_the_check_reports_who_would_receive_and_sends_nothing(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "dad@mail.ru", "mum@mail.ru")

        job_run = self._check()

        self.assertEqual(job_run.job_type, JOB_TYPE_CHECK)
        self.assertEqual(job_run.result_json["summary"]["ready"], 1)
        self.assertEqual(job_run.result_json["summary"]["letters"], 2)
        self.assertEqual(mail.outbox, [])

    def test_a_report_with_no_address_is_named(self):
        self._class("2А", 2)
        self._pdf("2А", "Егор Белышев")

        row = self._check().result_json["classes"][0]["students"][0]

        self.assertEqual(row["problem"], "нет адреса родителей")

    def test_a_family_waiting_for_a_report_that_was_never_built(self):
        """The class was built, this one student was not - and the family is waiting."""

        self._class("2А", 2)
        self._pdf("2А", "Анна Белова")
        self._contact("2А", "Анна Белова", "belova@mail.ru")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        students = self._check().result_json["classes"][0]["students"]
        waiting = [s for s in students if s["student"] == "Мария Иванова"]

        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]["problem"], "нет PDF-отчёта")

    def test_a_report_named_with_a_double_space_still_finds_the_family(self):
        """`1А Даниил  Надточий.pdf` is the same child as the contact `Даниил Надточий`."""

        self._class("2А", 2)
        self._pdf("2А", "Даниил  Надточий")
        self._contact("2А", "Даниил Надточий", "mum@mail.ru")

        job_run = self._check()
        students = job_run.result_json["classes"][0]["students"]

        self.assertEqual(len(students), 1)
        self.assertEqual(students[0]["emails"], ["mum@mail.ru"])
        self.assertEqual(students[0]["problem"], "")
        self.assertEqual(job_run.result_json["summary"]["students_total"], 1)

        self._send()
        self.assertEqual([m.to[0] for m in mail.outbox], ["mum@mail.ru"])

    def test_a_class_without_a_pdf_folder_says_what_to_do(self):
        self._class("2А", 2)

        row = self._check().result_json["classes"][0]

        self.assertIn("сохраните отчёты в pdf", row["reason"].lower())

    # -- sending --------------------------------------------------------------------------

    def test_each_parent_gets_their_own_letter_with_the_report(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "dad@mail.ru", "mum@mail.ru")

        job_run = self._send()

        self.assertEqual(job_run.job_type, JOB_TYPE_SEND)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual([m.to[0] for m in mail.outbox], ["dad@mail.ru", "mum@mail.ru"])
        self.assertEqual(mail.outbox[0].attachments[0][0], "2А Мария Иванова.pdf")
        self.assertIn("Мария Иванова", mail.outbox[0].subject)

    def test_a_student_without_an_address_is_simply_not_written_to(self):
        self._class("2А", 2)
        self._pdf("2А", "Егор Белышев")

        self._send()

        self.assertEqual(mail.outbox, [])

    def test_a_second_run_does_not_write_to_the_same_family_again(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        self._send()
        mail.outbox.clear()
        job_run = self._send()

        self.assertEqual(mail.outbox, [])
        self.assertEqual(job_run.result_json["summary"]["skipped_already_sent"], 1)

    def test_a_repeat_can_be_asked_for(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        self._send()
        mail.outbox.clear()
        self._send(resend=True)

        self.assertEqual(len(mail.outbox), 1)

    def test_a_test_address_takes_the_letters_instead_of_the_families(self):
        self._class("2А", 2)
        for student in ("Анна Белова", "Мария Иванова"):
            self._pdf("2А", student)
            self._contact("2А", student, f"{student.split()[0].lower()}@mail.ru")

        self._send(test_address="me@school.ge")

        self.assertEqual([m.to[0] for m in mail.outbox], ["me@school.ge", "me@school.ge"])

    def test_a_test_mailbox_gets_one_letter_per_child_not_one_per_parent(self):
        """Both parents get the same letter; two copies in one mailbox only fill it up."""

        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "dad@mail.ru", "mum@mail.ru")

        job_run = self._send(test_address="me@school.ge")

        self.assertEqual([m.to[0] for m in mail.outbox], ["me@school.ge"])
        self.assertEqual(job_run.result_json["summary"]["sent"], 1)
        self.assertEqual(job_run.result_json["summary"]["letters"], 1)

    # -- sending to the students picked in the table --------------------------------------

    def test_only_the_picked_students_are_written_to(self):
        self._class("2А", 2)
        for student in ("Анна Белова", "Мария Иванова", "Пётр Быков"):
            self._pdf("2А", student)
            self._contact("2А", student, f"{student.split()[0].lower()}@mail.ru")

        job_run = self._send(students=["2А|Мария Иванова"])

        self.assertEqual([m.to[0] for m in mail.outbox], ["мария@mail.ru"])
        self.assertEqual(
            [s["student"] for s in job_run.result_json["classes"][0]["students"]], ["Мария Иванова"]
        )
        self.assertEqual(job_run.params_json["students"], ["2А|Мария Иванова"])

    def test_picked_students_bring_their_own_classes(self):
        """The class boxes do not narrow a pick: the students named are the whole run."""

        self._class("2А", 2)
        self._class("7А", 7)
        self._pdf("2А", "Мария Иванова")
        self._pdf("7А", "Пётр Быков", root=self.senior_pdf_root)
        self._contact("2А", "Мария Иванова", "junior@mail.ru")
        self._contact("7А", "Пётр Быков", "senior@mail.ru")

        job_run = self._send(students=["2А|Мария Иванова", "7А|Пётр Быков"], class_codes=["2А"])

        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["junior@mail.ru", "senior@mail.ru"])
        self.assertEqual(job_run.params_json["class_codes"], ["2А", "7А"])

    def test_a_picked_family_already_written_to_is_still_skipped_without_resend(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        self._send()
        mail.outbox.clear()
        self._send(students=["2А|Мария Иванова"])
        self.assertEqual(mail.outbox, [])

        self._send(students=["2А|Мария Иванова"], resend=True)
        self.assertEqual([m.to[0] for m in mail.outbox], ["mum@mail.ru"])

    def test_enqueue_queues_the_run_once_it_is_committed(self):
        """No thread in the web process: the worker takes the run from the queue."""

        from jobs.tasks import run_job

        self._class("2А", 2)
        with patch.object(run_job, "delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                job_run = enqueue(JOB_TYPE_CHECK, module=self.module)

        delay.assert_called_once_with(str(job_run.id))
        self.assertEqual(job_run.status, JobRun.Status.PENDING)

    def test_running_the_same_send_run_twice_sends_each_letter_once(self):
        """A redelivered message finds the run already taken and sends nothing."""

        from jobs.tasks import run_job

        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")
        with patch.object(run_job, "delay"), self.captureOnCommitCallbacks(execute=True):
            job_run = enqueue(JOB_TYPE_SEND, module=self.module)

        with patch("pipeline.parent_reports._drive", return_value=self.drive):
            run_job.apply(args=[str(job_run.id)])
            run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual([m.to[0] for m in mail.outbox], ["mum@mail.ru"])
        self.assertEqual(job_run.status, JobRun.Status.SUCCESS)

    def test_a_pick_reaches_the_background_run(self):
        self._class("2А", 2)
        self._pdf("2А", "Анна Белова")
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Анна Белова", "anna@mail.ru")
        self._contact("2А", "Мария Иванова", "maria@mail.ru")

        with patch("pipeline.parent_reports.queue_job") as thread, patch(
            "pipeline.parent_reports._drive", return_value=self.drive
        ):
            job_run = enqueue(JOB_TYPE_SEND, module=self.module, students=["2А|Анна Белова"])
            run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual(job_run.params_json["class_codes"], ["2А"])
        self.assertEqual([m.to[0] for m in mail.outbox], ["anna@mail.ru"])

    def test_a_test_run_does_not_count_as_having_written_to_the_family(self):
        """Otherwise the real run would skip everyone it had only pretended to write to."""

        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        self._send(test_address="me@school.ge")
        mail.outbox.clear()
        self._send()

        self.assertEqual([m.to[0] for m in mail.outbox], ["mum@mail.ru"])

    # -- claiming each letter before SMTP --------------------------------------------------

    def _key(self, class_code, student, address):
        return _letter_key(module=self.module, class_code=class_code, student=student, address=address)

    def _email_events(self, **filters):
        return NotificationEvent.objects.filter(channel=NotificationEvent.Channel.EMAIL, **filters)

    def test_a_letter_another_run_has_claimed_is_not_sent_again(self):
        """Two runners on the same family: the one that claimed the letter first sends it."""

        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")
        other = JobRun.objects.create(job_type=JOB_TYPE_SEND, status=JobRun.Status.RUNNING)
        NotificationEvent.objects.create(
            job_run=other,
            teacher_name="Мария Иванова",
            channel=NotificationEvent.Channel.EMAIL,
            status=NotificationEvent.Status.PENDING,
            payload_hash=self._key("2А", "Мария Иванова", "mum@mail.ru"),
        )

        job_run = self._send()

        self.assertEqual(mail.outbox, [])
        self.assertEqual(job_run.result_json["summary"]["skipped_already_sent"], 1)

    def test_a_sent_letter_leaves_one_sent_event_and_no_claim(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        self._send()
        self._send()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            list(self._email_events().values_list("status", flat=True)), [NotificationEvent.Status.SENT]
        )

    def test_an_smtp_failure_turns_the_claim_into_an_error(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        with patch("pipeline.parent_reports.EmailMessage.send", side_effect=OSError("SMTP down")):
            self._send()

        event = self._email_events().get()
        self.assertEqual(event.status, NotificationEvent.Status.ERROR)
        self.assertIn("SMTP down", event.error_message)

        mail.outbox.clear()
        self._send()
        self.assertEqual([m.to[0] for m in mail.outbox], ["mum@mail.ru"])

    def test_a_test_run_releases_the_family_claim(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")

        self._send(test_address="me@school.ge")

        self.assertEqual(
            list(self._email_events().values_list("status", flat=True)), [NotificationEvent.Status.SKIPPED]
        )

    def test_a_redelivered_resend_run_does_not_write_twice(self):
        """A resend run started again with the same JobRun skips what it already sent."""

        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")
        self._send()
        mail.outbox.clear()
        resend_run = JobRun.objects.create(job_type=JOB_TYPE_SEND, status=JobRun.Status.PENDING)

        self._send(resend=True, job_run=resend_run)
        self._send(resend=True, job_run=resend_run)

        self.assertEqual(len(mail.outbox), 1)

    @override_settings(PARENT_SEND_ACTIVE_TIMEOUT_MINUTES=60)
    def test_an_abandoned_run_releases_its_claims(self):
        """The letter it was sending when it died may or may not have gone; it is not blocked forever."""

        self._class("2А", 2)
        abandoned = JobRun.objects.create(
            job_type=JOB_TYPE_SEND,
            status=JobRun.Status.RUNNING,
            started_at=timezone.now() - timedelta(minutes=61),
        )
        claim = NotificationEvent.objects.create(
            job_run=abandoned,
            teacher_name="Мария Иванова",
            channel=NotificationEvent.Channel.EMAIL,
            status=NotificationEvent.Status.PENDING,
            payload_hash=self._key("2А", "Мария Иванова", "mum@mail.ru"),
        )

        with patch("pipeline.parent_reports.queue_job"):
            enqueue(JOB_TYPE_SEND, module=self.module)

        claim.refresh_from_db()
        self.assertEqual(claim.status, NotificationEvent.Status.ERROR)

    def _pending_claim(self, job_run):
        return NotificationEvent.objects.create(
            job_run=job_run,
            teacher_name="Мария Иванова",
            channel=NotificationEvent.Channel.EMAIL,
            status=NotificationEvent.Status.PENDING,
            payload_hash=self._key("2А", "Мария Иванова", "mum@mail.ru"),
        )

    def test_a_run_that_fails_mid_letter_releases_its_claim(self):
        """A database error between the claim and its update must not block the family for good."""

        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")
        job_run = JobRun.objects.create(
            job_type=JOB_TYPE_SEND,
            status=JobRun.Status.PENDING,
            started_at=timezone.now(),
            params_json={"module_id": self.module.pk, "class_codes": ["2А"]},
        )

        with patch("pipeline.parent_reports._drive", return_value=self.drive), patch(
            # the scan asks first and gets an answer; the send loop asks after claiming and fails
            "pipeline.parent_reports._already_sent", side_effect=[False, DatabaseError("lock timeout")]
        ):
            run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual(job_run.status, JobRun.Status.FAILED)
        self.assertFalse(self._email_events(status=NotificationEvent.Status.PENDING).exists())

        self._send()
        self.assertEqual([m.to[0] for m in mail.outbox], ["mum@mail.ru"])

    def test_a_new_send_releases_claims_left_by_a_finished_run(self):
        self._class("2А", 2)
        finished = JobRun.objects.create(job_type=JOB_TYPE_SEND, status=JobRun.Status.FAILED)
        claim = self._pending_claim(finished)

        with patch("pipeline.parent_reports.queue_job"):
            enqueue(JOB_TYPE_SEND, module=self.module)

        claim.refresh_from_db()
        self.assertEqual(claim.status, NotificationEvent.Status.ERROR)

    def test_a_run_marked_abandoned_stops_sending_and_keeps_its_status(self):
        """The sweep fails a slow run that is in fact alive; that run must not go on writing."""

        self._class("2А", 2)
        for student in ("Анна Белова", "Мария Иванова"):
            self._pdf("2А", student)
            self._contact("2А", student, f"{student.split()[0].lower()}@mail.ru")
        job_run = JobRun.objects.create(
            job_type=JOB_TYPE_SEND, status=JobRun.Status.PENDING, started_at=timezone.now()
        )
        real_send = mail.EmailMessage.send

        def send_then_get_swept(message, *args, **kwargs):
            result = real_send(message, *args, **kwargs)
            JobRun.objects.filter(pk=job_run.pk).update(status=JobRun.Status.FAILED)
            return result

        with patch("pipeline.parent_reports.EmailMessage.send", send_then_get_swept):
            self._send(job_run=job_run, resend=True)

        job_run.refresh_from_db()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(job_run.status, JobRun.Status.FAILED)

    def test_a_run_swept_on_its_last_student_keeps_the_sweeps_failed_status(self):
        self._class("2А", 2)
        self._pdf("2А", "Мария Иванова")
        self._contact("2А", "Мария Иванова", "mum@mail.ru")
        job_run = JobRun.objects.create(
            job_type=JOB_TYPE_SEND, status=JobRun.Status.PENDING, started_at=timezone.now()
        )
        real_send = mail.EmailMessage.send

        def send_then_get_swept(message, *args, **kwargs):
            result = real_send(message, *args, **kwargs)
            JobRun.objects.filter(pk=job_run.pk).update(
                status=JobRun.Status.FAILED, result_json={"error": {"type": "abandoned"}}
            )
            return result

        with patch("pipeline.parent_reports.EmailMessage.send", send_then_get_swept):
            self._send(job_run=job_run)

        job_run.refresh_from_db()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(job_run.status, JobRun.Status.FAILED)
        self.assertEqual(job_run.result_json["error"]["type"], "abandoned")

    def test_a_selection_of_only_inactive_classes_is_refused(self):
        self._class("2А", 2)
        ClassGroup.objects.create(
            school_year=self.year, class_code="2Б", grade_number=2, tutor_name="Тьютор", is_active=False
        )

        with patch("pipeline.parent_reports.queue_job"):
            with self.assertRaises(EmptySelection):
                enqueue(JOB_TYPE_SEND, module=self.module, class_codes=["2Б"])

    def test_one_failed_letter_does_not_stop_the_rest(self):
        self._class("2А", 2)
        for student in ("Анна Белова", "Мария Иванова"):
            self._pdf("2А", student)
            self._contact("2А", student, f"{student.split()[0].lower()}@mail.ru")

        real_download = self.drive.download_file
        calls: list[str] = []

        def flaky(file_id):
            calls.append(file_id)
            if len(calls) == 1:
                raise RuntimeError("Drive said no")
            return real_download(file_id)

        self.drive.download_file = flaky
        job_run = self._send()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(job_run.result_json["summary"]["failed"], 1)
        self.assertEqual(job_run.status, JobRun.Status.PARTIAL)
        self.assertTrue(
            NotificationEvent.objects.filter(status=NotificationEvent.Status.ERROR).exists()
        )

    def test_the_two_halves_of_the_school_read_their_own_folders(self):
        self._class("2А", 2)
        self._class("7А", 7)
        self._pdf("2А", "Мария Иванова")
        self._pdf("7А", "Пётр Быков", root=self.senior_pdf_root)
        self._contact("2А", "Мария Иванова", "junior@mail.ru")
        self._contact("7А", "Пётр Быков", "senior@mail.ru")

        self._send()

        self.assertEqual(
            sorted(m.to[0] for m in mail.outbox), ["junior@mail.ru", "senior@mail.ru"]
        )


class ParentReportsPageTests(TestCase):
    def setUp(self):
        self.year = SchoolYear.objects.create(name="26/27", is_active=True)
        self.module = SchoolModule.objects.create(
            school_year=self.year,
            number=SchoolModule.Number.MODULE_1,
            starts_on=date(2026, 9, 1),
            ends_on=date(2026, 10, 2),
        )
        ClassGroup.objects.create(
            school_year=self.year, class_code="2А", grade_number=2, tutor_name="Тьютор"
        )
        self.user = User.objects.create_user(username="sender", password="p")
        for codename in ("view_jobrun", "run_full_pipeline"):
            self.user.user_permissions.add(Permission.objects.get(codename=codename))
        self.client.force_login(self.user)
        self.url = reverse("pipeline:parent_reports")

        self.started: list[tuple[str, dict]] = []
        patcher = patch("pipeline.parent_reports.enqueue", side_effect=self._enqueue)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _enqueue(self, job_type, **kwargs):
        self.started.append((job_type, kwargs))
        return JobRun.objects.create(job_type=job_type, status=JobRun.Status.PENDING)

    def _checked_class(self):
        return JobRun.objects.create(
            job_type=JOB_TYPE_CHECK,
            status=JobRun.Status.SUCCESS,
            params_json={"module_id": self.module.pk},
            result_json={
                "summary": {},
                "classes": [
                    {
                        "class_code": "2А",
                        "reason": "",
                        "students": [
                            {"student": "Анна Белова", "file_id": "f1", "file_name": "2А Анна Белова.pdf",
                             "emails": ["anna@mail.ru"], "sent": ["anna@mail.ru"], "problem": ""},
                            {"student": "Мария Иванова", "file_id": "f2", "file_name": "2А Мария Иванова.pdf",
                             "emails": ["maria@mail.ru"], "sent": [], "problem": ""},
                            {"student": "Егор Белышев", "file_id": "f3", "file_name": "2А Егор Белышев.pdf",
                             "emails": [], "sent": [], "problem": "нет адреса родителей"},
                        ],
                    }
                ],
            },
        )

    def test_rows_that_can_be_sent_have_a_tick_box(self):
        job_run = self._checked_class()

        response = self.client.get(self.url, {"run_id": job_run.id})

        self.assertContains(response, 'value="2А|Мария Иванова"')
        self.assertContains(response, 'value="2А|Анна Белова"')
        self.assertNotContains(response, 'value="2А|Егор Белышев"')
        self.assertContains(response, "Отправить отмеченным")

    def test_sending_to_the_ticked_rows_starts_a_send_for_them_only(self):
        response = self.client.post(
            self.url,
            {"module": self.module.pk, "send_selected": "1", "students": ["2А|Мария Иванова"]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.started), 1)
        job_type, kwargs = self.started[0]
        self.assertEqual(job_type, JOB_TYPE_SEND)
        self.assertEqual(kwargs["students"], ["2А|Мария Иванова"])

    def test_nothing_ticked_sends_nothing(self):
        response = self.client.post(self.url, {"module": self.module.pk, "send_selected": "1"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.started, [])
        self.assertContains(response, "Отметьте в таблице учеников")

    def test_the_class_buttons_ignore_stray_ticks(self):
        """Ticks only count for the «send ticked» button; the class send stays a class send."""

        self.client.post(
            self.url, {"module": self.module.pk, "send": "1", "students": ["2А|Мария Иванова"]}
        )

        self.assertEqual(self.started[0][1]["students"], [])

    def test_a_selection_that_matches_no_class_is_shown_on_the_form(self):
        with patch("pipeline.parent_reports.enqueue", side_effect=EmptySelection("no class")):
            response = self.client.post(
                self.url, {"module": self.module.pk, "send": "1", "parallels": ["2"], "class_codes": ["2А"]}
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не подходит ни один класс")

    def test_a_refused_send_points_to_the_run_that_is_still_going(self):
        active = JobRun.objects.create(job_type=JOB_TYPE_SEND, status=JobRun.Status.RUNNING)
        with patch("pipeline.parent_reports.enqueue", side_effect=SendAlreadyRunning(active)):
            response = self.client.post(self.url, {"module": self.module.pk, "send": "1"}, follow=True)

        self.assertRedirects(response, f"{self.url}?run_id={active.id}")
        self.assertContains(response, "Рассылка уже идёт")

    # -- the form follows the run on the page ----------------------------------------------

    def _module_2(self):
        ClassGroup.objects.create(school_year=self.year, class_code="4А", grade_number=4, tutor_name="Тьютор")
        return SchoolModule.objects.create(
            school_year=self.year,
            number=SchoolModule.Number.MODULE_2,
            starts_on=date(2026, 10, 5),
            ends_on=date(2026, 12, 18),
        )

    def _shown_form(self, job_run):
        return self.client.get(self.url, {"run_id": job_run.id}).context["form"]

    def _run(self, job_type, **params):
        return JobRun.objects.create(
            job_type=job_type,
            status=JobRun.Status.SUCCESS,
            started_at=timezone.now(),
            params_json=params,
            result_json={"summary": {}, "classes": []},
        )

    def test_the_form_shows_the_module_and_classes_of_the_check_on_the_page(self):
        """"Send selected" posts this form; it must not fall back to module 1 and every class."""

        module_2 = self._module_2()
        job_run = self._run(
            JOB_TYPE_CHECK, module_id=module_2.pk, class_codes=["4А"], selected_class_codes=["4А"],
            parallels=[], test_address="", resend=False, students=[],
        )

        form = self._shown_form(job_run)

        self.assertEqual(form["module"].value(), module_2.pk)
        self.assertEqual(form["class_codes"].value(), ["4А"])
        self.assertEqual(form["parallels"].value(), [])

    def test_a_test_address_send_keeps_its_test_address_in_the_form(self):
        job_run = self._run(
            JOB_TYPE_SEND, module_id=self.module.pk, class_codes=["2А"], selected_class_codes=[],
            parallels=[2], test_address="me@school.ge", resend=True, students=[],
        )

        form = self._shown_form(job_run)

        self.assertEqual(form["test_address"].value(), "me@school.ge")
        self.assertEqual(form["parallels"].value(), ["2"])
        self.assertTrue(form["resend"].value())

    def test_sending_selected_rows_from_a_test_run_stays_a_test(self):
        job_run = self._run(
            JOB_TYPE_SEND, module_id=self.module.pk, class_codes=["2А"], selected_class_codes=[],
            parallels=[], test_address="me@school.ge", resend=False, students=[],
        )
        page = self.client.get(self.url, {"run_id": job_run.id})

        self.assertContains(page, 'value="me@school.ge"')

    def test_a_run_from_before_the_selection_was_stored_keeps_only_its_module(self):
        module_2 = self._module_2()
        job_run = self._run(JOB_TYPE_CHECK, module_id=module_2.pk, class_codes=["4А"])

        form = self._shown_form(job_run)

        self.assertEqual(form["module"].value(), module_2.pk)
        self.assertFalse(form["class_codes"].value())
        self.assertFalse(form["test_address"].value())

    def test_a_run_from_another_school_year_cannot_send_its_rows(self):
        """The form cannot select that module, so "send selected" would use another one."""

        old_year = SchoolYear.objects.create(name="25/26", is_active=False)
        old_module = SchoolModule.objects.create(
            school_year=old_year,
            number=SchoolModule.Number.MODULE_1,
            starts_on=date(2025, 9, 1),
            ends_on=date(2025, 10, 2),
        )
        job_run = self._run(JOB_TYPE_SEND, module_id=old_module.pk, class_codes=["2А"])

        response = self.client.get(self.url, {"run_id": job_run.id})

        self.assertFalse(response.context["can_pick"])

    def test_a_run_for_a_class_that_is_no_longer_active_keeps_that_class_ticked(self):
        """Otherwise the box is missing, the form posts no restriction and the send goes to everyone."""

        ClassGroup.objects.create(
            school_year=self.year, class_code="2Б", grade_number=2, tutor_name="Тьютор", is_active=False
        )
        job_run = self._run(
            JOB_TYPE_CHECK, module_id=self.module.pk, class_codes=["2Б"], selected_class_codes=["2Б"],
            parallels=[], test_address="", resend=False, students=[],
        )

        page = self.client.get(self.url, {"run_id": job_run.id})
        self.assertContains(page, 'value="2Б"')
        self.assertEqual(page.context["form"]["class_codes"].value(), ["2Б"])

        self.client.post(self.url, {"module": self.module.pk, "send": "1", "class_codes": ["2Б"]})
        self.assertEqual(self.started[-1][1]["class_codes"], ["2Б"])

    def test_a_stored_class_spelt_differently_in_the_roster_stays_ticked(self):
        """The roster may now say 2а for 2А; the restriction must not vanish from the form."""

        job_run = self._run(
            JOB_TYPE_CHECK, module_id=self.module.pk, class_codes=["2а"], selected_class_codes=["2а"],
            parallels=[], test_address="", resend=False, students=[],
        )

        page = self.client.get(self.url, {"run_id": job_run.id})

        self.assertEqual(page.context["form"]["class_codes"].value(), ["2а"])
        self.assertContains(page, 'value="2а"')

    def test_letters_that_may_or_may_not_have_gone_are_listed_on_the_run(self):
        from jobs.tasks import INTERRUPTED_CLAIM

        job_run = self._run(JOB_TYPE_SEND, module_id=self.module.pk, class_codes=["2А"])
        job_run.status = JobRun.Status.FAILED
        job_run.save()
        for student, message in (
            ("Мария Иванова", INTERRUPTED_CLAIM),
            ("Анна Белова", "SMTP down"),
        ):
            NotificationEvent.objects.create(
                job_run=job_run,
                teacher_name=student,
                channel=NotificationEvent.Channel.EMAIL,
                status=NotificationEvent.Status.ERROR,
                payload_hash=student,
                error_message=message,
            )

        response = self.client.get(self.url, {"run_id": job_run.id})

        self.assertEqual(response.context["unconfirmed"], ["Мария Иванова"])
        self.assertContains(response, "могли уйти, а могли и нет")

"""The Redis lock stops two runs of the same job overlapping."""

from unittest import mock

from django.test import TestCase

from jobs import locks, tasks
from jobs.tests.helpers import clear_cache


class TaskLockTests(TestCase):
    def setUp(self):
        clear_cache()

    def test_second_run_of_the_same_task_is_skipped(self):
        with locks.task_lock("jobs.demo") as first:
            self.assertTrue(first)
            with locks.task_lock("jobs.demo") as second:
                self.assertFalse(second, "a concurrent run must not proceed")

    def test_different_tasks_do_not_block_each_other(self):
        with locks.task_lock("jobs.one") as first:
            self.assertTrue(first)
            with locks.task_lock("jobs.two") as second:
                self.assertTrue(second)

    def test_lock_is_released_after_the_block(self):
        with locks.task_lock("jobs.demo") as acquired:
            self.assertTrue(acquired)
        self.assertFalse(locks.is_locked("jobs.demo"))
        with locks.task_lock("jobs.demo") as again:
            self.assertTrue(again)

    def test_lock_is_released_even_when_the_body_raises(self):
        with self.assertRaises(RuntimeError):
            with locks.task_lock("jobs.demo"):
                raise RuntimeError("boom")
        # Otherwise one failure would block the job for the whole TTL.
        self.assertFalse(locks.is_locked("jobs.demo"))

    def test_lock_can_be_disabled(self):
        with mock.patch("jobs.conf.DISABLE_LOCKS", True):
            with locks.task_lock("jobs.demo") as first:
                self.assertTrue(first)
                with locks.task_lock("jobs.demo") as second:
                    self.assertTrue(second)


class LockedTaskTests(TestCase):
    """A task whose lock is already held must skip, not run the sweep."""

    def setUp(self):
        clear_cache()

    @mock.patch("jobs.tasks.radius_services.expire_due_vouchers")
    def test_task_returns_skipped_without_calling_the_service(self, expire):
        with locks.task_lock("jobs.expire_vouchers"):
            result = tasks.expire_vouchers()
        expire.assert_not_called()
        self.assertEqual(result, {"skipped": True})

    @mock.patch("jobs.tasks.accounting.ingest_accounting")
    def test_ingest_is_skipped_while_locked(self, ingest):
        with locks.task_lock("jobs.ingest_radius_accounting"):
            result = tasks.ingest_radius_accounting()
        ingest.assert_not_called()
        self.assertEqual(result, {"skipped": True})

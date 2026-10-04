"""Sequential invoice numbers, including under concurrency."""

import threading

from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from billing import numbers, services
from billing.models import BillCounter, Invoice

from .helpers import at_nairobi, make_product


class FormatTests(TransactionTestCase):
    def test_number_shape(self):
        self.assertEqual(numbers.format_number(2026, 1), "INV-2026-000001")
        self.assertEqual(numbers.format_number(2026, 123), "INV-2026-000123")
        self.assertEqual(numbers.format_number(2026, 1234567), "INV-2026-1234567")

    def test_year_round_trips(self):
        self.assertEqual(numbers.parse_year("INV-2026-000123"), 2026)

    def test_parse_rejects_a_non_number(self):
        for bad in ("", "nonsense", "INV-26-1", "INV-2026-1", None):
            with self.assertRaises(ValueError):
                numbers.parse_year(bad)


class SequenceTests(TransactionTestCase):
    def test_numbers_increment_by_one(self):
        product = make_product()
        made = []
        for _ in range(3):
            invoice = services.create_invoice(
                lines=[{"product": product, "qty": 1}], now=timezone.now())
            made.append(invoice.number)
        self.assertEqual(len(set(made)), 3, "every number must be unique")
        suffixes = [int(n.rsplit("-", 1)[1]) for n in made]
        self.assertEqual(suffixes, sorted(suffixes))
        self.assertEqual(suffixes[-1] - suffixes[0], 2)

    def test_sequence_restarts_each_year(self):
        product = make_product()
        dec = at_nairobi(2025, 12, 31, 9, 0)
        jan = at_nairobi(2026, 1, 1, 9, 0)
        first = services.create_invoice(lines=[{"product": product, "qty": 1}], now=dec)
        second = services.create_invoice(lines=[{"product": product, "qty": 1}], now=jan)
        self.assertTrue(first.number.startswith("INV-2025-"))
        self.assertTrue(second.number.startswith("INV-2026-"))
        self.assertEqual(second.number, "INV-2026-000001")

    def test_one_counter_row_per_year(self):
        product = make_product()
        this_year = timezone.now().year
        services.create_invoice(lines=[{"product": product, "qty": 1}],
                               now=timezone.now())
        services.create_invoice(lines=[{"product": product, "qty": 1}],
                               now=at_nairobi(2024, 5, 5))
        self.assertEqual(BillCounter.objects.count(), 2)
        self.assertEqual(
            sorted(BillCounter.objects.values_list("key", flat=True)),
            ["invoice:2024", f"invoice:{this_year}"],
        )


class ConcurrencyTests(TransactionTestCase):
    """Five threads allocating at once must not collide.

    This is the test the counter row exists for. Without SELECT ... FOR UPDATE two
    transactions read the same value and hand out the same number; the unique
    constraint would then turn a silent duplicate into a failed request.
    """

    reset_sequences = True
    workers = 5

    def test_concurrent_allocations_are_all_distinct(self):
        allocated = []
        failures = []
        barrier = threading.Barrier(self.workers)

        def worker():
            try:
                barrier.wait(timeout=30)
                with transaction.atomic():
                    allocated.append(numbers.allocate(timezone.now()))
            except Exception as exc:  # noqa: BLE001
                failures.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(self.workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertEqual(failures, [], f"allocation raised: {failures}")
        self.assertEqual(len(allocated), self.workers)
        self.assertEqual(len(set(allocated)), self.workers,
                         f"duplicate invoice numbers issued: {allocated}")
        # And the counter agrees with what was handed out.
        year = timezone.now().year
        counter = BillCounter.objects.get(key=f"invoice:{year}")
        self.assertEqual(counter.value, self.workers)

    def test_concurrent_invoices_all_get_a_row(self):
        """The same race, but through create_invoice, so the unique column bites."""
        product = make_product()
        created = []
        failures = []
        barrier = threading.Barrier(self.workers)

        def worker():
            try:
                barrier.wait(timeout=30)
                created.append(services.create_invoice(
                    lines=[{"product": product, "qty": 1}], now=timezone.now()))
            except Exception as exc:  # noqa: BLE001
                failures.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(self.workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertEqual(failures, [], f"create_invoice raised: {failures}")
        self.assertEqual(Invoice.objects.count(), self.workers)
        self.assertEqual(
            Invoice.objects.values("number").distinct().count(), self.workers)
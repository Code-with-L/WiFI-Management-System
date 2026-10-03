import logging
import signal
import time

from django.core.management.base import BaseCommand

from radius import accounting, services

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = ("Mirror radacct into SessionLog, close stale sessions, enforce cross-device data limits. "
            "Use --loop to run as a lightweight poller.")

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")
        parser.add_argument("--interval", type=int, default=15, help="seconds between cycles")
        parser.add_argument("--full", action="store_true", help="re-scan the whole radacct table")
        parser.add_argument("--with-expiry", action="store_true", help="also run the voucher expiry sweep")

    def _cycle(self, full, with_expiry):
        closed = accounting.close_stale_sessions()
        ingest = accounting.ingest_accounting(full=full)
        limits = services.enforce_data_limits()
        expired = services.expire_due_vouchers() if with_expiry else None
        self.stdout.write(
            f"stale_closed={closed} seen={ingest.seen} created={ingest.created} updated={ingest.updated} "
            f"skipped={ingest.skipped_unknown_user} limit_expired={limits.expired_vouchers}"
            + (f" time_expired={expired.expired_vouchers}" if expired else ""))

    def handle(self, *args, **opts):
        stop = {"flag": False}

        def _stop(*_):
            stop["flag"] = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        full = opts["full"]
        while True:
            try:
                self._cycle(full, opts["with_expiry"])
                full = False
            except Exception:
                if not opts["loop"]:
                    raise
                logger.exception("radius poller cycle failed; continuing")
            if not opts["loop"] or stop["flag"]:
                break
            for _ in range(opts["interval"]):
                if stop["flag"]:
                    return
                time.sleep(1)

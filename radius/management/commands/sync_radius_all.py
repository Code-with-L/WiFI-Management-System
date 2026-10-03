from django.core.management.base import BaseCommand

from radius import services


class Command(BaseCommand):
    help = "Rebuild radcheck/radreply/radius_voucherlimit from scratch from active vouchers (disaster recovery)."

    def add_arguments(self, parser):
        parser.add_argument("--chunk-size", type=int, default=2000)
        parser.add_argument("--no-disconnect-orphans", action="store_true",
                            help="Do not disconnect open sessions of users that lost access.")

    def handle(self, *args, **opts):
        stats = services.sync_all(chunk_size=opts["chunk_size"],
                                  disconnect_orphans=not opts["no_disconnect_orphans"])
        self.stdout.write(self.style.SUCCESS(
            f"synced={stats.synced} orphan_sessions_disconnected={stats.orphan_sessions_disconnected}"))

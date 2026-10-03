from django.core.management.base import BaseCommand

from radius import services


class Command(BaseCommand):
    help = "Expire vouchers past expires_at: mark expired, remove RADIUS rows, disconnect live sessions."

    def handle(self, *args, **opts):
        s = services.expire_due_vouchers()
        self.stdout.write(self.style.SUCCESS(
            f"expired={s.expired_vouchers} disconnected={s.sessions_disconnected} "
            f"disconnect_failures={s.disconnect_failures}"))

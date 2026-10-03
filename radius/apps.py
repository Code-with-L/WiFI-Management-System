from django.apps import AppConfig


class RadiusConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "radius"
    verbose_name = "FreeRADIUS integration"

    def ready(self):
        # Importing the module is what registers the post_save/post_delete
        # receivers. Bound to self so the import is not dead code.
        from . import signals

        self.signals = signals

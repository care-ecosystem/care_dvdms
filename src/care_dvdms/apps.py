import sys

from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _

PLUGIN_NAME = "care_dvdms"

BUILD_TIME_COMMANDS = {
    "collectstatic",
    "makemigrations",
    "migrate",
    "compilemessages",
    "makemessages",
    "spectacular",
    "test",
}


class CareCareDVDMSConfig(AppConfig):
    name = PLUGIN_NAME
    verbose_name = _("Care DVDMS")

    def ready(self):
        import care_dvdms.signals  # noqa: F401
        import care_dvdms.tasks    # noqa: F401

        from django.db.models.signals import post_migrate

        from care.security.permissions.base import PermissionController
        from care_dvdms.security.permissions import CareDVDMSPermissions
        from care_dvdms.security.sync import sync_dvdms_permissions

        PermissionController.register_permission_handler(CareDVDMSPermissions)

        # register_permission_handler does not invalidate the permission cache, so a
        # cache built before this point would never see the plugin's permissions.
        PermissionController.cache = {}

        post_migrate.connect(sync_dvdms_permissions, sender=self, dispatch_uid=PLUGIN_NAME)

        import care_dvdms.security.access  # noqa: F401

        if len(sys.argv) > 1 and sys.argv[1] in BUILD_TIME_COMMANDS:
            return

        from care_dvdms.settings import plugin_settings
        from care_dvdms.utils.default_supplier import validate_supplier_org_type

        plugin_settings.validate()
        validate_supplier_org_type()

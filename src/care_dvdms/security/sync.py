import logging

from django.db import transaction

logger = logging.getLogger(__name__)


def sync_dvdms_permissions(**kwargs):
    """
    Write the plugin's permissions and their role mappings to the database.

    Connected to post_migrate so it runs on every deployment. care's own
    sync_permissions_roles does the same thing, but only where the deploy script
    invokes it and only for permissions the PermissionController cache knows about;
    this reads the enum directly so the plugin is usable either way.

    Never raises: a failure here must not break migrate.
    """
    from care.security.models import PermissionModel, RoleModel, RolePermission

    from care_dvdms.security.permissions import CareDVDMSPermissions

    try:
        with transaction.atomic():
            for member in CareDVDMSPermissions:
                metadata = member.value
                permission = PermissionModel._base_manager.filter(slug=member.name).first()
                if permission is None:
                    permission = PermissionModel(slug=member.name)
                permission.name = metadata.name
                permission.description = metadata.description
                permission.context = metadata.context.value
                permission.temp_deleted = False
                permission.deleted = False
                permission.save()

                for role in metadata.roles:
                    role_obj = RoleModel.objects.filter(name=role.name).first()
                    if role_obj is None:
                        logger.warning(
                            "sync_dvdms_permissions skipped | permission=%s role=%s is missing",
                            member.name,
                            role.name,
                        )
                        continue
                    mapping = RolePermission._base_manager.filter(role=role_obj, permission=permission).first()
                    if mapping is None:
                        mapping = RolePermission(role=role_obj, permission=permission)
                    mapping.temp_deleted = False
                    mapping.deleted = False
                    mapping.save()
    except Exception:
        logger.exception("sync_dvdms_permissions failed")
    else:
        logger.info("sync_dvdms_permissions completed | permissions=%s", len(CareDVDMSPermissions))

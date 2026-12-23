import logging

from care.emr.models.organization import Organization

from care_dvdms.models.dvdms_supplier import DVDMSSupplier
from care_dvdms.settings import plugin_settings

logger = logging.getLogger(__name__)

SUPPLIER_ORG_NAME = "DVDMS Supplier"
SUPPLIER_ORG_DESCRIPTION = (
    "this Supplier is auto created for DVDMS related uses like indent creation , "
    "track indents and sync issued product details."
)


class DVDMSSupplierOrgConflict(Exception):
    """A root organization already holds the DVDMS supplier name under a different org type."""


def get_or_create_dvdms_supplier_org():
    """
    Return the shared DVDMS supplier organization, creating it on first use.

    Organization names are unique per (root_org, level_cache, name) and that check ignores
    org_type, so a root organization of another type could already hold this name. Reusing it
    would silently bind DVDMS to the wrong organization, so raise instead.
    """
    org_type = plugin_settings.DVDMS_SUPPLIER_ORG_TYPE
    existing = Organization.objects.filter(name=SUPPLIER_ORG_NAME, parent__isnull=True).first()
    if existing:
        if existing.org_type != org_type:
            msg = (
                f"Organization '{SUPPLIER_ORG_NAME}' already exists with org_type "
                f"'{existing.org_type}', expected '{org_type}'"
            )
            raise DVDMSSupplierOrgConflict(msg)
        return existing

    # Organization.save() populates the parent/level cache on insert, so this must go through
    # the model, never bulk_create.
    organization = Organization.objects.create(
        name=SUPPLIER_ORG_NAME,
        org_type=org_type,
        description=SUPPLIER_ORG_DESCRIPTION,
        system_generated=True,
    )
    logger.info("Created DVDMS supplier organization | external_id=%s", organization.external_id)
    return organization


def ensure_default_supplier_mapping(institute, user=None):
    """
    Give the institute a default supplier mapping if it has none, and return it. Call inside atomic.

    A facility that already picked its own supplier keeps it: only the absence of a default is
    filled. The warehouse details are left empty for the facility to supply.
    """
    default_mapping = DVDMSSupplier.objects.filter(institute=institute, is_default=True, deleted=False).first()
    if default_mapping:
        return default_mapping

    supplier = get_or_create_dvdms_supplier_org()

    # (institute, supplier) is unique while not deleted, so promote an existing non-default row
    # rather than creating a second one.
    mapping = DVDMSSupplier.objects.filter(institute=institute, supplier=supplier, deleted=False).first()
    if mapping:
        mapping.is_default = True
        mapping.updated_by = user
        mapping.save(update_fields=["is_default", "updated_by", "modified_date"])
        return mapping

    mapping = DVDMSSupplier.objects.create(
        institute=institute,
        supplier=supplier,
        eaushadhi_warehouse_id="",
        eaushadhi_warehouse_name="",
        is_default=True,
        created_by=user,
        updated_by=user,
    )
    logger.info(
        "Created default DVDMS supplier mapping | institute=%s supplier=%s",
        institute.external_id,
        supplier.external_id,
    )
    return mapping

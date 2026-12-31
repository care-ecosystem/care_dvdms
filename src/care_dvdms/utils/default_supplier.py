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


class DVDMSSupplierOrgError(Exception):
    """The shared DVDMS supplier organization cannot be used."""


class DVDMSSupplierOrgMissing(DVDMSSupplierOrgError):
    """The organization the migration creates is not there."""


class DVDMSSupplierOrgConflict(DVDMSSupplierOrgError):
    """A root organization holds the DVDMS supplier name under a different org type."""


def validate_supplier_org_type():
    """
    Fail at boot if DVDMS_SUPPLIER_ORG_TYPE is not an org type core understands.

    Core validates org_type against a fixed enum in its organization spec, so a value outside it
    would create an organization the core API can never read back, and would strand every supplier
    mapping already pointing at the default type. Import here, not at module level: the app
    registry has to be ready first.
    """
    from care.emr.resources.organization.spec import OrganizationTypeChoices

    org_type = plugin_settings.DVDMS_SUPPLIER_ORG_TYPE
    valid = {choice.value for choice in OrganizationTypeChoices}
    if org_type not in valid:
        msg = (
            f"DVDMS_SUPPLIER_ORG_TYPE '{org_type}' is not a core organization type "
            f"(expected one of {sorted(valid)}). This setting is fixed for the lifetime of an "
            f"environment - changing it strands every existing DVDMS supplier mapping."
        )
        raise ValueError(msg)


def get_dvdms_supplier_org():
    """
    Return the shared DVDMS supplier organization. Never creates it.

    The organization is created once, by migration 0017, so that every environment reaches the
    same single row instead of racing to create one per request - Organization names are unique
    only in core's spec layer, not in the database. A request path that finds it missing has a
    broken deployment and should say so rather than quietly making a second one.

    Only a live organization counts: record order lookups filter on supplier__deleted=False, so a
    soft-deleted one would 404 at order time while the mapping still looked healthy.
    """
    org_type = plugin_settings.DVDMS_SUPPLIER_ORG_TYPE
    organization = (
        Organization.objects.filter(name=SUPPLIER_ORG_NAME, parent__isnull=True, deleted=False)
        .order_by("id")
        .first()
    )
    if organization is None:
        msg = (
            f"Organization '{SUPPLIER_ORG_NAME}' does not exist. It is created by the "
            f"care_dvdms migrations - run them before using the plugin."
        )
        raise DVDMSSupplierOrgMissing(msg)
    if organization.org_type != org_type:
        msg = (
            f"Organization '{SUPPLIER_ORG_NAME}' already exists with org_type "
            f"'{organization.org_type}', expected '{org_type}'"
        )
        raise DVDMSSupplierOrgConflict(msg)
    return organization


def create_default_supplier_mapping(institute, user=None, warehouse=None):
    """
    Point the institute at the shared DVDMS supplier as its default. Call inside atomic.

    `warehouse` is an optional (eaushadhi_warehouse_id, eaushadhi_warehouse_name) pair carried
    over from the mapping being replaced, so a facility keeps its warehouse through an institute
    config change instead of being blocked until an admin re-enters it.

    Returns the existing default untouched if there already is one, which keeps the caller safe
    against the partial unique index on (institute, is_default).
    """
    existing = (
        DVDMSSupplier.objects.filter(institute=institute, is_default=True, deleted=False)
        .select_related("supplier")
        .first()
    )
    if existing:
        return existing

    supplier = get_dvdms_supplier_org()
    warehouse_id, warehouse_name = warehouse or ("", "")

    mapping = DVDMSSupplier.objects.create(
        institute=institute,
        supplier=supplier,
        eaushadhi_warehouse_id=warehouse_id,
        eaushadhi_warehouse_name=warehouse_name,
        is_default=True,
        created_by=user,
        updated_by=user,
    )
    logger.info(
        "Created default DVDMS supplier mapping | institute=%s supplier=%s warehouse=%s",
        institute.external_id,
        supplier.external_id,
        warehouse_id or "none",
    )
    return mapping

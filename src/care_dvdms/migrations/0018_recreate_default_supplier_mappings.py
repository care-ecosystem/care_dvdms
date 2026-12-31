from django.db import migrations
from django.db.models import F, Func, JSONField, Value
from django.utils import timezone

SUPPLIER_ORG_NAME = "DVDMS Supplier"
SUPPLIER_ORG_TYPE = "product_supplier"

#: Request orders past these never need a supplier again, so they are left as history.
OPEN_REQUEST_ORDER_STATUSES = ["draft", "pending", "in_progress"]

#: Record order statuses that free the request order up again - mirrors
#: care_dvdms.models.dvdms_record_order.INACTIVE_RECORD_ORDER_STATUSES.
INACTIVE_RECORD_ORDER_STATUSES = ["entered_in_error", "abandoned"]

#: In the default name of an order started from the DVDMS page. Nothing else marks an order as a DVDMS one
#: before it has a record order.
DVDMS_ORDER_NAME = "Order to DVDMS"

#: Key in RequestOrder.history holding the external id of the supplier a migration replaced.
PREVIOUS_SUPPLIER_KEY = "dvdms_previous_supplier_id"


def with_previous_supplier(organization):
    """`history` plus the replaced supplier, merged in the database so existing keys survive."""
    return Func(
        F("history"),
        Value({PREVIOUS_SUPPLIER_KEY: str(organization.external_id)}, output_field=JSONField()),
        template="(%(expressions)s)",
        arg_joiner=" || ",
        output_field=JSONField(),
    )


def recreate_default_supplier_mappings(apps, schema_editor):
    """Move every existing institute onto the shared DVDMS supplier organization.

    Each institute gets one fresh mapping pointing at that organization, carrying the warehouse
    the facility already uses; the mappings it replaces are marked deleted. Request orders that
    are still waiting for a record order are re-stamped with the new organization, because the
    frontend finds an institute's mapping by matching the organization on the request order -
    leaving them on a deleted mapping's organization would strand them.

    Only orders named like a DVDMS one, at a location mapped to a DVDMS store, are re-stamped. The
    replaced supplier can be a real one that the facility also buys from directly, and those orders
    must keep it. Plans are left alone: the DVDMS order list never shows them.

    Historical models carry a plain manager, not the one that hides soft-deleted rows, so every
    lookup below states deleted=False itself.
    """
    DVDMSInstitute = apps.get_model("care_dvdms", "DVDMSInstitute")
    DVDMSSupplier = apps.get_model("care_dvdms", "DVDMSSupplier")
    DVDMSStore = apps.get_model("care_dvdms", "DVDMSStore")
    DVDMSRecordOrder = apps.get_model("care_dvdms", "DVDMSRecordOrder")
    Organization = apps.get_model("emr", "Organization")
    RequestOrder = apps.get_model("emr", "RequestOrder")

    supplier_org = (
        Organization.objects.filter(name=SUPPLIER_ORG_NAME, parent__isnull=True, deleted=False)
        .order_by("id")
        .first()
    )
    if supplier_org is None:
        msg = f"Organization '{SUPPLIER_ORG_NAME}' is missing - migration 0017 should have created it"
        raise RuntimeError(msg)
    # org_type - binding mappings to the wrong type would break ordering with no way back.
    if supplier_org.org_type != SUPPLIER_ORG_TYPE:
        msg = (
            f"Organization '{SUPPLIER_ORG_NAME}' has org_type '{supplier_org.org_type}', "
            f"expected '{SUPPLIER_ORG_TYPE}' - refusing to move supplier mappings onto it"
        )
        raise RuntimeError(msg)

    now = timezone.now()

    for institute in DVDMSInstitute.objects.filter(deleted=False).iterator():
        mappings = list(DVDMSSupplier.objects.filter(institute=institute, deleted=False))

        # Already on the shared organization as its default: nothing to redo, and this is what
        # makes a re-run of this migration a no-op.
        if any(m.is_default and m.supplier_id == supplier_org.pk for m in mappings):
            continue

        # The facility's warehouse is a DVDMS-wide address and survives the swap. Prefer the
        # mapping it already defaults to, else any mapping that actually carries one.
        source = next((m for m in mappings if m.is_default and m.eaushadhi_warehouse_id), None) or next(
            (m for m in mappings if m.eaushadhi_warehouse_id), None
        )

        replaced_org_ids = {m.supplier_id for m in mappings if m.supplier_id != supplier_org.pk}

        if mappings:
            DVDMSSupplier.objects.filter(pk__in=[m.pk for m in mappings]).update(deleted=True, modified_date=now)

        DVDMSSupplier.objects.create(
            institute=institute,
            supplier=supplier_org,
            eaushadhi_warehouse_id=source.eaushadhi_warehouse_id if source else "",
            eaushadhi_warehouse_name=source.eaushadhi_warehouse_name if source else "",
            is_default=True,
        )

        if not replaced_org_ids:
            continue

        # Only orders still waiting for a record order - one that already has an active record
        # order carries the supplier on that record order instead.
        claimed = DVDMSRecordOrder.objects.filter(deleted=False).exclude(
            status__in=INACTIVE_RECORD_ORDER_STATUSES
        )
        dvdms_locations = DVDMSStore.objects.filter(institute=institute, deleted=False)
        for replaced_org in Organization.objects.filter(pk__in=replaced_org_ids):
            RequestOrder.objects.filter(
                supplier=replaced_org,
                destination__facility_id=institute.facility_id,
                destination_id__in=dvdms_locations.values("location_id"),
                status__in=OPEN_REQUEST_ORDER_STATUSES,
                intent="order",
                name__icontains=DVDMS_ORDER_NAME,
                deleted=False,
            ).exclude(id__in=claimed.values("order_id")).update(
                supplier=supplier_org, history=with_previous_supplier(replaced_org), modified_date=now
            )


class Migration(migrations.Migration):

    dependencies = [
        ('care_dvdms', '0017_create_dvdms_supplier_organization'),
    ]

    operations = [
        # No reverse: the mappings this replaces are soft-deleted, and a facility will have
        # started using the new one by the time anyone could roll back.
        migrations.RunPython(recreate_default_supplier_mappings, migrations.RunPython.noop),
    ]

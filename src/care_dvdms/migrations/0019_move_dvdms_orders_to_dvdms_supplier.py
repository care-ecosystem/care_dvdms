from django.db import migrations
from django.db.models import F, Func, JSONField, Q, Value
from django.utils import timezone

SUPPLIER_ORG_NAME = "DVDMS Supplier"
SUPPLIER_ORG_TYPE = "product_supplier"

#: Request orders the DVDMS order list shows without a record order, plus `in_progress`, which 0018 also moves.
LISTED_WITHOUT_RECORD_ORDER_STATUSES = ["draft", "pending", "in_progress", "entered_in_error", "abandoned"]

#: In the default name of an order started from the DVDMS page. Nothing else marks an order as a DVDMS one
#: before it has a record order.
DVDMS_ORDER_NAME = "Order to DVDMS"

#: Key in `history` holding the external id of the supplier a migration replaced.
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


def move_dvdms_orders_to_dvdms_supplier(apps, schema_editor):
    """Put every existing DVDMS order on the shared DVDMS supplier, so none drop out of the order list.

    The list shows the orders of the institute's current supplier, and 0018 left the orders that
    already had a record order on the replaced one.

    Record orders reach their supplier through their mapping, so the replaced mappings are
    re-pointed in place. Re-linking record orders to the new mapping instead could change their
    warehouse, which receiving an issue still depends on.

    Orders that never had a record order move only when named like a DVDMS one, at a location mapped
    to a DVDMS store: the replaced supplier can be a real one that the facility also buys from
    directly, and a wrong supplier on such an order is worse than a draft missing from the list.

    Safe to run again: a moved row is no longer on a replaced supplier.
    """
    DVDMSInstitute = apps.get_model("care_dvdms", "DVDMSInstitute")
    DVDMSSupplier = apps.get_model("care_dvdms", "DVDMSSupplier")
    DVDMSStore = apps.get_model("care_dvdms", "DVDMSStore")
    DVDMSRecordOrder = apps.get_model("care_dvdms", "DVDMSRecordOrder")
    Organization = apps.get_model("emr", "Organization")
    RequestOrder = apps.get_model("emr", "RequestOrder")

    # Historical managers do not hide soft-deleted rows, so deleted=False is stated where it matters.
    supplier_org = (
        Organization.objects.filter(name=SUPPLIER_ORG_NAME, parent__isnull=True, deleted=False)
        .order_by("id")
        .first()
    )
    if supplier_org is None or supplier_org.org_type != SUPPLIER_ORG_TYPE:
        msg = f"Organization '{SUPPLIER_ORG_NAME}' of type '{SUPPLIER_ORG_TYPE}' is missing - see migration 0017"
        raise RuntimeError(msg)

    now = timezone.now()

    for institute in DVDMSInstitute.objects.filter(deleted=False).iterator():
        # Soft-deleted mappings included: those are the ones 0018 replaced.
        replaced_mappings = DVDMSSupplier.objects.filter(institute=institute).exclude(supplier=supplier_org)
        replaced_org_ids = set(replaced_mappings.values_list("supplier_id", flat=True))
        if not replaced_org_ids:
            continue

        has_record_order = Q(
            id__in=DVDMSRecordOrder.objects.filter(institute=institute, deleted=False).values("order_id")
        )
        listed_without_record_order = Q(
            status__in=LISTED_WITHOUT_RECORD_ORDER_STATUSES,
            intent="order",
            name__icontains=DVDMS_ORDER_NAME,
            destination_id__in=DVDMSStore.objects.filter(institute=institute, deleted=False).values("location_id"),
        )

        for replaced_org in Organization.objects.filter(pk__in=replaced_org_ids):
            moved = {
                "supplier": supplier_org,
                "history": with_previous_supplier(replaced_org),
                "modified_date": now,
            }
            RequestOrder.objects.filter(
                has_record_order | listed_without_record_order,
                supplier=replaced_org,
                destination__facility_id=institute.facility_id,
                deleted=False,
            ).update(**moved)
            # Marked deleted because an institute can have only one live mapping per supplier.
            replaced_mappings.filter(supplier=replaced_org).update(deleted=True, **moved)


class Migration(migrations.Migration):

    dependencies = [
        ('care_dvdms', '0018_recreate_default_supplier_mappings'),
    ]

    operations = [
        # No reverse: orders created afterwards rely on the shared supplier. The replaced supplier is kept in `history`.
        migrations.RunPython(move_dvdms_orders_to_dvdms_supplier, migrations.RunPython.noop),
    ]

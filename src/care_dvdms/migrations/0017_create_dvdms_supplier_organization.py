from django.db import migrations

#: Mirrors care_dvdms.utils.default_supplier - a migration cannot import live code.
SUPPLIER_ORG_NAME = "DVDMS Supplier"
SUPPLIER_ORG_TYPE = "product_supplier"
SUPPLIER_ORG_DESCRIPTION = (
    "this Supplier is auto created for DVDMS related uses like indent creation , "
    "track indents and sync issued product details."
)


def create_supplier_organization(apps, schema_editor):
    """Create the one organization every DVDMS supplier mapping points at.

    Creating it here rather than on demand gives every environment a single row: organization
    names are unique only in core's spec layer, so two concurrent requests could otherwise each
    make their own. The next migration hangs every institute's mapping off this row.
    """
    Organization = apps.get_model("emr", "Organization")

    # Historical models carry a plain manager, not the one that hides soft-deleted rows, so
    # deleted=False is stated here rather than assumed.
    existing = (
        Organization.objects.filter(name=SUPPLIER_ORG_NAME, parent__isnull=True, deleted=False)
        .order_by("id")
        .first()
    )
    if existing:
        # Organization names are unique per (root_org, level_cache, name) and that check ignores
        if existing.org_type != SUPPLIER_ORG_TYPE:
            msg = (
                f"Organization '{SUPPLIER_ORG_NAME}' already exists with org_type "
                f"'{existing.org_type}', expected '{SUPPLIER_ORG_TYPE}'. Rename or retype it "
                f"before migrating - care_dvdms cannot share the name."
            )
            raise RuntimeError(msg)
        return

    # A root organization needs nothing beyond the field defaults - the model's save() only
    # populates the parent/level cache when a parent is set - so the historical model is enough.
    Organization.objects.create(
        name=SUPPLIER_ORG_NAME,
        org_type=SUPPLIER_ORG_TYPE,
        description=SUPPLIER_ORG_DESCRIPTION,
        system_generated=True,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('care_dvdms', '0016_alter_dvdmsrecorditemdelivery_status'),
    ]

    operations = [
        # No reverse: supplier mappings point at this organization, and the FK is PROTECT.
        migrations.RunPython(create_supplier_organization, migrations.RunPython.noop),
    ]

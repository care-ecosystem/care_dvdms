"""Keeping the stored issued items of an inward record in step with what DVDMS says was issued."""

import logging
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from care.emr.locks.billing import DeliveryOrderLock, lock_inventory_items
from care.emr.models.product import Product
from care.emr.models.supply_delivery import SupplyDelivery
from care.emr.resources.inventory.inventory_item.create_inventory_item import create_inventory_item
from care.emr.resources.inventory.inventory_item.sync_inventory_item import sync_inventory_item
from care.emr.resources.inventory.product.spec import ProductStatusOptions
from care.emr.resources.inventory.supply_delivery.delivery_order import SupplyDeliveryOrderStatusOptions
from care.emr.resources.inventory.supply_delivery.spec import (
    SupplyDeliveryConditionOptions,
    SupplyDeliveryStatusOptions,
)
from care.utils.time_util import care_now
from django.db import transaction

from care_dvdms.api.services.dvdms_acknowledge_services import fetch_acknowledge_details, parse_item_pk_key
from care_dvdms.models.dvdms_inward_item_record import DVDMSInwardItemRecord
from care_dvdms.models.dvdms_inward_record import DVDMSInwardRecord
from care_dvdms.models.dvdms_record_delivery import (
    DVDMSRecordDelivery,
    DVDMSRecordDeliveryStatus,
)
from care_dvdms.models.dvdms_record_item_delivery import DVDMSRecordItemDelivery, DVDMSRecordItemDeliveryStatus
from care_dvdms.models.dvdms_sync_log import (
    DVDMSSyncLog,
    DVDMSSyncRequestStatus,
    DVDMSSyncTriggeredBy,
    DVDMSSyncType,
)
from care_dvdms.utils.sync_errors import record_sync_failure, store_record_error

logger = logging.getLogger(__name__)


def _parse_dvdms_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%d-%b-%Y").date()
    except ValueError:
        logger.warning("Could not parse DVDMS date value: %s", value)
        return None


def _split_lots(lots, item_orders):
    """Split a drug's issued lots across its item orders, filling each up to its requested quantity in turn.

    Returns (lot, item, item_order, quantity) parts. Any over-issue goes to the last item order.
    """
    if not item_orders:
        return [(lot, item, None, Decimal(str(item.get("issueQyt") or 0))) for lot, item in lots]

    remaining = [Decimal(str(item_order.supply_request.quantity or 0)) for item_order in item_orders]
    last = len(item_orders) - 1
    index = 0
    parts = []
    for lot, item in lots:
        quantity = Decimal(str(item.get("issueQyt") or 0))
        while True:
            while index < last and remaining[index] <= 0:
                index += 1
            share = quantity if index == last else min(quantity, remaining[index])
            parts.append((lot, item, item_orders[index], share))
            remaining[index] -= share
            quantity -= share
            if quantity <= 0:
                break
    return parts


COMPLETED_RECORD_DELIVERY_STATUSES = frozenset(
    {
        DVDMSRecordDeliveryStatus.received,
        DVDMSRecordDeliveryStatus.acknowledged,
    }
)


def is_acknowledged(inward_record):
    """True once DVDMS has accepted the acknowledgement, after which the items CARE sent must not change."""
    log = inward_record.sync_log
    return (
        log is not None
        and log.sync_type == DVDMSSyncType.acknowledge_issue
        and log.request_status == DVDMSSyncRequestStatus.success
    )


def _lot_key(item):
    return (item.record_order_item_id, item.drug_id, item.brand_id, item.batch, item.manufacturer)


def _item_content(item):
    return (item.drug_name, item.expiry_date, Decimal(item.received_quantity).quantize(Decimal("0.01")))


def _issued_item_records(inward_record, data, user):
    """Unsaved item records for what DVDMS currently says was issued, one per lot and item order."""
    issue_no = inward_record.eaushadhi_issue_no
    item_orders_by_drug_id = defaultdict(list)
    if inward_record.outward_record:
        item_orders = inward_record.outward_record.record_order.item_orders
        for item_order in item_orders.select_related("drug", "supply_request").order_by("id"):
            item_orders_by_drug_id[item_order.drug.drug_id].append(item_order)

    # An item record is identified by its lot - drug, brand, batch and manufacturer.
    items_by_lot = {}
    for item in data.get("itemList", []):
        drug_id, brand_id = parse_item_pk_key(item["pkKey"])
        lot = (drug_id, brand_id, item.get("batchNo"), item.get("mfgName"))
        if lot in items_by_lot:
            msg = (
                f"Issued lines {items_by_lot[lot]['pkKey']} and {item['pkKey']} for issue {issue_no} "
                f"share a drug, brand, batch and manufacturer and cannot be stored separately"
            )
            raise ValueError(msg)
        items_by_lot[lot] = item

    lots_by_drug_id = defaultdict(list)
    # Sorted, so the same DVDMS data in any order gives the same rows.
    for lot, item in sorted(items_by_lot.items(), key=lambda entry: tuple(map(str, entry[0]))):
        lots_by_drug_id[lot[0]].append((lot, item))

    return [
        DVDMSInwardItemRecord(
            inward_record=inward_record,
            record_order_item=item_order,
            drug_id=drug_id,
            brand_id=brand_id,
            batch=item.get("batchNo"),
            manufacturer=item.get("mfgName"),
            drug_name=item.get("itemName", ""),
            expiry_date=_parse_dvdms_date(item.get("expiryDate")),
            received_quantity=quantity,
            created_by=user,
            updated_by=user,
        )
        for drug_id, lots in lots_by_drug_id.items()
        for (_, brand_id, _batch, _manufacturer), item, item_order, quantity in _split_lots(
            lots, item_orders_by_drug_id.get(drug_id, [])
        )
    ]


def _retire_item_deliveries(record_delivery, stale_items, user):
    """Drop the unreceived deliveries entered against items DVDMS has since changed, so they can be entered again.

    Returns True when at least one delivery entry was retired.
    """
    item_deliveries = list(
        DVDMSRecordItemDelivery.objects.filter(inward_record_item__in=stale_items).select_related("supply_delivery")
    )
    supply_deliveries = [item.supply_delivery for item in item_deliveries if item.supply_delivery]
    now = care_now()
    in_progress = SupplyDeliveryStatusOptions.in_progress.value
    open_supply_deliveries = [sd for sd in supply_deliveries if sd.status == in_progress]
    SupplyDelivery.objects.filter(pk__in=[sd.pk for sd in open_supply_deliveries]).update(
        status=SupplyDeliveryStatusOptions.abandoned.value, updated_by=user, modified_date=now
    )
    Product.objects.filter(pk__in=[sd.supplied_item_id for sd in open_supply_deliveries]).update(
        status=ProductStatusOptions.entered_in_error.value, updated_by=user, modified_date=now
    )
    DVDMSRecordItemDelivery.objects.filter(pk__in=[item.pk for item in item_deliveries]).update(
        deleted=True, updated_by=user, modified_date=now
    )
    if (
        record_delivery
        and record_delivery.status == DVDMSRecordDeliveryStatus.in_progress
        and not record_delivery.item_deliveries.exists()
    ):
        record_delivery.status = DVDMSRecordDeliveryStatus.pending
        record_delivery.updated_by = user
        record_delivery.save(update_fields=["status", "updated_by", "modified_date"])
    return bool(item_deliveries)


def sync_inward_items(inward_record, data, user, *, allow_received=False):
    """Make the stored issued items match what DVDMS sent in `data` (acknowledge details), item by item.

    An item is replaced, and only its delivery entry dropped, when it went away, its lot changed (item order, drug,
    brand, batch, manufacturer), or any stored field changed (name, expiry, quantity). Other items are kept.
    Returns `(changed, retired_any)`: stored items existed and some differed; at least one delivery entry was
    retired (so the user has something to enter again). While the delivery is `received` (acknowledgement
    in flight) nothing changes, except for the refetch that starts that acknowledgement (`allow_received`).
    """
    with transaction.atomic():
        inward_record = (
            DVDMSInwardRecord.objects.select_for_update(of=("self",))
            .select_related("outward_record__record_order", "sync_log")
            .get(pk=inward_record.pk)
        )
        record_delivery = DVDMSRecordDelivery.objects.select_for_update().filter(inward_record=inward_record).first()
        locked_statuses = COMPLETED_RECORD_DELIVERY_STATUSES
        if allow_received:
            locked_statuses = locked_statuses - {DVDMSRecordDeliveryStatus.received}
        delivery_locked = record_delivery is not None and record_delivery.status in locked_statuses
        if is_acknowledged(inward_record) or delivery_locked:
            return False, False
        fresh_by_lot = {_lot_key(item): item for item in _issued_item_records(inward_record, data, user)}
        existing_by_lot = {_lot_key(item): item for item in inward_record.items.all()}
        stale_items = [
            item
            for lot, item in existing_by_lot.items()
            if lot not in fresh_by_lot or _item_content(fresh_by_lot[lot]) != _item_content(item)
        ]
        added_items = [
            item
            for lot, item in fresh_by_lot.items()
            if lot not in existing_by_lot or _item_content(existing_by_lot[lot]) != _item_content(item)
        ]
        if not stale_items and not added_items:
            return False, False
        retired_any = _retire_item_deliveries(record_delivery, stale_items, user)
        DVDMSInwardItemRecord.objects.filter(pk__in=[item.pk for item in stale_items]).update(
            deleted=True, updated_by=user, modified_date=care_now()
        )
        DVDMSInwardItemRecord.objects.bulk_create(added_items)
        return bool(existing_by_lot), retired_any


UNUSABLE_SUPPLY_DELIVERY_CODE = "SUPPLY_DELIVERY_NOT_USABLE"
UNUSABLE_SUPPLY_DELIVERY_MESSAGE = (
    "An item has accepted stock but its supply delivery was abandoned or entered in error. "
    "Link a new supply delivery to it first"
)


class UnusableSupplyDeliveryError(ValueError):
    """Accepted stock has no supply delivery that can take it into inventory."""


def find_unusable_supply_delivery(item_deliveries):
    """Return the first item delivery whose accepted stock has no usable supply delivery, else None.

    Usable is `in_progress`, or `completed` (already taken in by an earlier run). Nothing accepted needs none.
    """
    unusable = (SupplyDeliveryStatusOptions.abandoned.value, SupplyDeliveryStatusOptions.entered_in_error.value)
    for item in item_deliveries:
        if item.quantity_accepted > 0 and (item.supply_delivery is None or item.supply_delivery.status in unusable):
            return item
    return None


def complete_record_delivery(record_delivery, user):
    """Take an acknowledged delivery into inventory and mark it complete. Safe to run again."""
    order_id = record_delivery.delivery_order_id
    with DeliveryOrderLock([order_id]) as lock:
        order = lock.orders[order_id]
        if order.origin_id:
            msg = f"Delivery order {order.external_id} has an origin; DVDMS deliveries are external"
            raise ValueError(msg)
        item_deliveries = record_delivery.item_deliveries.select_related("supply_delivery__supplied_item")
        # Never skip accepted stock silently: DVDMS has already been told it was accepted.
        if find_unusable_supply_delivery(item_deliveries):
            raise UnusableSupplyDeliveryError(UNUSABLE_SUPPLY_DELIVERY_MESSAGE)
        open_supply_deliveries = [
            item.supply_delivery
            for item in item_deliveries
            if item.supply_delivery and item.supply_delivery.status == SupplyDeliveryStatusOptions.in_progress.value
        ]
        destination_items = {
            sd.pk: create_inventory_item(sd.supplied_item, order.destination) for sd in open_supply_deliveries
        }
        with lock_inventory_items(destination_items.values()):
            for sd in open_supply_deliveries:
                sd.supplied_inventory_item = destination_items[sd.pk]
                sd.status = SupplyDeliveryStatusOptions.completed.value
                sd.supplied_item_condition = SupplyDeliveryConditionOptions.normal.value
                sd.updated_by = user
                sd.save(
                    update_fields=[
                        "supplied_inventory_item",
                        "status",
                        "supplied_item_condition",
                        "updated_by",
                        "modified_date",
                    ]
                )
                sync_inventory_item(inventory_item=sd.supplied_inventory_item)
        item_deliveries.update(status=DVDMSRecordItemDeliveryStatus.active, updated_by=user, modified_date=care_now())
        if order.status != SupplyDeliveryOrderStatusOptions.completed.value:
            order.status = SupplyDeliveryOrderStatusOptions.completed.value
            order.updated_by = user
            order.save(update_fields=["status", "updated_by", "modified_date"])
        record_delivery.status = DVDMSRecordDeliveryStatus.acknowledged
        record_delivery.updated_by = user
        record_delivery.save(update_fields=["status", "updated_by", "modified_date"])


ISSUE_CHANGED = "ISSUE_CHANGED"


def _clear_fetch_error(inward_record, user):
    with transaction.atomic():
        locked = DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(pk=inward_record.pk)
        error = (locked.meta or {}).get("error") or {}
        if error.get("sync_type") == DVDMSSyncType.fetch_issue and error.get("code") != ISSUE_CHANGED:
            store_record_error(locked, user, None)


def record_issue_change(inward_record, user, retired):
    """Warn on the inward record that DVDMS changed items the user had entered; else clear a resolved warning."""
    with transaction.atomic():
        locked = DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(pk=inward_record.pk)
        if retired:
            error = {
                "code": ISSUE_CHANGED,
                "message": "DVDMS changed some items of this issue. Enter those items again.",
                "sync_type": DVDMSSyncType.fetch_issue,
                "failed_at": care_now().isoformat(),
            }
            store_record_error(locked, user, error)
        else:
            clear_issue_change_if_resolved(inward_record, user)


def clear_issue_change_if_resolved(inward_record, user):
    """Clear the ISSUE_CHANGED warning once every live item of the inward record has a delivery entry."""
    with transaction.atomic():
        locked = DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(pk=inward_record.pk)
        if ((locked.meta or {}).get("error") or {}).get("code") == ISSUE_CHANGED:
            if not locked.items.filter(item_delivery__isnull=True).exists():
                store_record_error(locked, user, None)


def store_fetch_failure(record, user, error):
    """Store a fetch failure on `record`, but never over an unresolved ISSUE_CHANGED warning."""
    with transaction.atomic():
        if isinstance(record, DVDMSInwardRecord):
            record = DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(pk=record.pk)
            if ((record.meta or {}).get("error") or {}).get("code") == ISSUE_CHANGED:
                return
        store_record_error(record, user, error)


def refetch_inward_items(institute, inward_record, user, *, allow_received=False, on_changed=None):
    """Re-fetch an issue from DVDMS and sync its items now. Returns `changed` from `sync_inward_items`.

    `on_changed` runs in the same transaction as the sync when items changed.
    """
    store_id = inward_record.outward_record.record_order.institute_supplier.eaushadhi_warehouse_id
    issue_no = inward_record.eaushadhi_issue_no
    sync_log = DVDMSSyncLog.objects.create(
        institute=institute,
        triggered_by=DVDMSSyncTriggeredBy.user,
        sync_type=DVDMSSyncType.fetch_issue,
        request_status=DVDMSSyncRequestStatus.pending,
        request_payload={"issueNo": issue_no, "storeId": store_id},
        created_by=user,
        updated_by=user,
    )
    try:
        data = fetch_acknowledge_details(issue_no, store_id)
        with transaction.atomic():
            changed, retired_any = sync_inward_items(inward_record, data, user, allow_received=allow_received)
            _clear_fetch_error(inward_record, user)
            record_issue_change(inward_record, user, retired_any)
            if changed and on_changed:
                on_changed()
    except Exception as exc:
        store_fetch_failure(inward_record, user, record_sync_failure(sync_log, exc))
        raise
    _mark_sync_success(sync_log, data)
    return changed


def _mark_sync_success(sync_log, data):
    sync_log.request_status = DVDMSSyncRequestStatus.success
    sync_log.response_payload = data
    sync_log.save(update_fields=["request_status", "response_payload", "modified_date"])

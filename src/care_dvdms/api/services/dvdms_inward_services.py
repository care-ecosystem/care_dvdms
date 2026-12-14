"""Keeping the stored issued items of an inward record in step with what DVDMS says was issued."""

import logging
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from care.emr.models.product import Product
from care.emr.models.supply_delivery import SupplyDelivery
from care.emr.resources.inventory.product.spec import ProductStatusOptions
from care.emr.resources.inventory.supply_delivery.spec import SupplyDeliveryStatusOptions
from care.utils.time_util import care_now
from django.db import transaction

from care_dvdms.api.services.dvdms_acknowledge_services import fetch_acknowledge_details, parse_item_pk_key
from care_dvdms.models.dvdms_inward_item_record import DVDMSInwardItemRecord
from care_dvdms.models.dvdms_inward_record import DVDMSInwardRecord
from care_dvdms.models.dvdms_record_delivery import (
    DVDMSRecordDelivery,
    DVDMSRecordDeliveryStatus,
)
from care_dvdms.models.dvdms_record_item_delivery import DVDMSRecordItemDeliveryStatus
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
        DVDMSRecordDeliveryStatus.acknowledgement_failed,
    }
)


class IssueChangedAfterCompletionError(Exception):
    """DVDMS changed an issue whose stock was already added, so CARE cannot redo the delivery."""


_ITEM_SIGNATURE_FIELDS = (
    "record_order_item_id",
    "drug_id",
    "brand_id",
    "batch",
    "manufacturer",
    "drug_name",
    "expiry_date",
    "received_quantity",
)


def _item_signature(item):
    signature = [getattr(item, field) for field in _ITEM_SIGNATURE_FIELDS]
    signature[-1] = Decimal(signature[-1]).quantize(Decimal("0.01"))
    return tuple(signature)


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
    for lot, item in items_by_lot.items():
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


def _retire_draft_delivery(inward_record, user):
    """Drop the unreceived delivery built on an issue DVDMS has since changed, so it can be entered again.

    The CARE delivery order and record delivery stay; only what hangs off the old items is retired.
    """
    record_delivery = DVDMSRecordDelivery.objects.select_for_update().filter(inward_record=inward_record).first()
    if record_delivery is None:
        return
    item_deliveries = list(record_delivery.item_deliveries.select_related("supply_delivery"))
    supply_deliveries = [item.supply_delivery for item in item_deliveries if item.supply_delivery]
    if (
        record_delivery.status in COMPLETED_RECORD_DELIVERY_STATUSES
        or any(item.status != DVDMSRecordItemDeliveryStatus.draft for item in item_deliveries)
        or any(sd.status == SupplyDeliveryStatusOptions.completed.value for sd in supply_deliveries)
    ):
        raise IssueChangedAfterCompletionError

    now = care_now()
    in_progress = SupplyDeliveryStatusOptions.in_progress.value
    open_supply_deliveries = [sd for sd in supply_deliveries if sd.status == in_progress]
    SupplyDelivery.objects.filter(pk__in=[sd.pk for sd in open_supply_deliveries]).update(
        status=SupplyDeliveryStatusOptions.abandoned.value, updated_by=user, modified_date=now
    )
    Product.objects.filter(pk__in=[sd.supplied_item_id for sd in open_supply_deliveries]).update(
        status=ProductStatusOptions.entered_in_error.value, updated_by=user, modified_date=now
    )
    record_delivery.item_deliveries.update(deleted=True, updated_by=user, modified_date=now)
    if record_delivery.status == DVDMSRecordDeliveryStatus.in_progress:
        record_delivery.status = DVDMSRecordDeliveryStatus.pending
        record_delivery.updated_by = user
        record_delivery.save(update_fields=["status", "updated_by", "modified_date"])


def sync_inward_items(inward_record, data, user):
    """Make the stored issued items match what DVDMS sent in `data` (acknowledge details).

    Returns True when stored items existed and differed: they are soft-deleted and replaced, and any
    delivery entered against them is retired. Raises IssueChangedAfterCompletionError when stock was already added.
    """
    with transaction.atomic():
        inward_record = (
            DVDMSInwardRecord.objects.select_for_update(of=("self",))
            .select_related("outward_record__record_order")
            .get(pk=inward_record.pk)
        )
        fresh = _issued_item_records(inward_record, data, user)
        existing = list(inward_record.items.all())
        if {_item_signature(item) for item in existing} == {_item_signature(item) for item in fresh}:
            return False
        _retire_draft_delivery(inward_record, user)
        inward_record.items.update(deleted=True, updated_by=user, modified_date=care_now())
        DVDMSInwardItemRecord.objects.bulk_create(fresh)
        return bool(existing)


def _clear_fetch_error(inward_record, user):
    with transaction.atomic():
        locked = DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(pk=inward_record.pk)
        if (locked.meta or {}).get("error", {}).get("sync_type") == DVDMSSyncType.fetch_issue:
            store_record_error(locked, user, None)


def refetch_inward_items(institute, inward_record, user):
    """Re-fetch an issue from DVDMS and sync its items now. Returns what `sync_inward_items` returns."""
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
        changed = sync_inward_items(inward_record, data, user)
        _clear_fetch_error(inward_record, user)
    except IssueChangedAfterCompletionError:
        _mark_sync_success(sync_log, data)
        raise
    except Exception as exc:
        store_record_error(inward_record, user, record_sync_failure(sync_log, exc))
        raise
    _mark_sync_success(sync_log, data)
    return changed


def _mark_sync_success(sync_log, data):
    sync_log.request_status = DVDMSSyncRequestStatus.success
    sync_log.response_payload = data
    sync_log.save(update_fields=["request_status", "response_payload", "modified_date"])

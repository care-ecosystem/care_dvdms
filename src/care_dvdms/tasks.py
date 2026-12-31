# Celery tasks for background processing.
# This file is auto-imported in apps.py ready().

import logging

import requests
from care.users.models import User
from care.utils.lock import ObjectLocked
from care.utils.shortcuts import get_object_or_404
from care.utils.time_util import care_now
from celery import Task, shared_task
from django.db import transaction

from care_dvdms.api.services.dvdms_acknowledge_services import (
    build_acknowledge_save_payload,
    fetch_acknowledge_details,
    save_acknowledgement,
)
from care_dvdms.api.services.dvdms_client import describe_error
from care_dvdms.api.services.dvdms_indent_services import build_save_indent_payload, save_indent
from care_dvdms.api.services.dvdms_inward_services import (
    ISSUE_CHANGED,
    UNUSABLE_SUPPLY_DELIVERY_CODE,
    UNUSABLE_SUPPLY_DELIVERY_MESSAGE,
    complete_record_delivery,
    find_unusable_supply_delivery,
    is_acknowledged,
    record_issue_change,
    refetch_inward_items,
    store_fetch_failure,
    sync_inward_items,
)
from care_dvdms.models.dvdms_institute import DVDMSInstitute
from care_dvdms.models.dvdms_inward_record import DVDMSInwardRecord
from care_dvdms.models.dvdms_outward_record_order import (
    DVDMSOutwardRecordOrder,
    DVDMSOutwardRecordOrderStatus,
)
from care_dvdms.models.dvdms_record_delivery import DVDMSRecordDelivery, DVDMSRecordDeliveryStatus
from care_dvdms.models.dvdms_record_item_delivery import DVDMSRecordItemDeliveryStatus
from care_dvdms.models.dvdms_record_order import (
    INACTIVE_RECORD_ORDER_STATUSES,
    DVDMSRecordOrder,
    DVDMSRecordOrderStatus,
)
from care_dvdms.models.dvdms_sync_log import (
    DVDMSSyncLog,
    DVDMSSyncRequestStatus,
    DVDMSSyncTriggeredBy,
    DVDMSSyncType,
)
from care_dvdms.settings import plugin_settings as settings
from care_dvdms.utils.sync_errors import record_sync_failure, store_record_error

logger = logging.getLogger(__name__)

ACKNOWLEDGEMENT_RETRY_EXCEPTIONS = (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout)


def _upsert_outward_record(record_order, sync_log, user, outward_status, indent_no=None, meta=None):
    meta = meta if meta is not None else {}
    outward_record, created = DVDMSOutwardRecordOrder.objects.get_or_create(
        record_order=record_order,
        defaults={
            "status": outward_status,
            "eaushadhi_indent_no": indent_no,
            "sync_log": sync_log,
            "meta": meta,
            "created_by": user,
            "updated_by": user,
        },
    )
    if not created:
        outward_record.status = outward_status
        outward_record.sync_log = sync_log
        outward_record.meta = meta
        outward_record.updated_by = user
        update_fields = ["status", "sync_log", "meta", "updated_by", "modified_date"]
        if indent_no is not None:
            outward_record.eaushadhi_indent_no = indent_no
            update_fields.append("eaushadhi_indent_no")
        outward_record.save(update_fields=update_fields)
    return outward_record


def _set_record_order_status(record_order, new_status):
    """Set the status unless the record order was entered in error / abandoned meanwhile."""
    with transaction.atomic():
        locked = DVDMSRecordOrder.objects.select_for_update().get(pk=record_order.pk)
        if locked.status in INACTIVE_RECORD_ORDER_STATUSES:
            logger.warning(
                "Record order %s is %s - not moving it to %s", locked.external_id, locked.status, new_status
            )
            record_order.status = locked.status
            return False
        locked.status = new_status
        locked.save(update_fields=["status", "modified_date"])
    record_order.status = new_status
    return True


@shared_task(
    bind=True,
    name="care_dvdms.tasks.save_indent_task",
    max_retries=int(settings.DVDMS_API_RETRY_COUNT),
    autoretry_for=(requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def save_indent_task(self, institute_id, record_order_id, user_id):
    logger.info(
        "Celery Task Triggered: save_indent_task | institute_id=%s record_order_id=%s attempt=%s",
        institute_id,
        record_order_id,
        self.request.retries + 1,
    )

    institute = get_object_or_404(DVDMSInstitute, external_id=institute_id)
    record_order = get_object_or_404(DVDMSRecordOrder, external_id=record_order_id, institute=institute)
    user = get_object_or_404(User, external_id=user_id)

    if record_order.status in INACTIVE_RECORD_ORDER_STATUSES:
        logger.warning("save_indent_task skipped | record_order=%s is %s", record_order_id, record_order.status)
        return

    payload = build_save_indent_payload(record_order)

    sync_log = DVDMSSyncLog.objects.create(
        institute=institute,
        triggered_by=DVDMSSyncTriggeredBy.user,
        sync_type=DVDMSSyncType.save_indent,
        request_status=DVDMSSyncRequestStatus.pending,
        request_payload=payload,
        created_by=user,
        updated_by=user,
    )

    try:
        indent_no, response, http_status_code = save_indent(payload)
    except Exception as exc:
        error = record_sync_failure(sync_log, exc, attempt=self.request.retries + 1)
        logger.warning(
            "save_indent_task failed | record_order=%s code=%s status=%s message=%s",
            record_order_id,
            error["code"],
            error["status_code"],
            error["message"],
        )

        _set_record_order_status(record_order, DVDMSRecordOrderStatus.failed)

        _upsert_outward_record(
            record_order,
            sync_log,
            user,
            DVDMSOutwardRecordOrderStatus.failed,
            meta={"error": error},
        )
        raise
    else:
        sync_log.request_status = DVDMSSyncRequestStatus.success
        sync_log.response_payload = response
        sync_log.http_status_code = http_status_code
        sync_log.save(update_fields=["request_status", "response_payload", "http_status_code", "modified_date"])

        _set_record_order_status(record_order, DVDMSRecordOrderStatus.approved)

        _upsert_outward_record(
            record_order, sync_log, user, DVDMSOutwardRecordOrderStatus.submitted, indent_no=indent_no
        )


@transaction.atomic
def _upsert_inward_record(institute, outward_record, sync_log, user, issue_no, meta=None):
    existing = (
        DVDMSInwardRecord.objects.select_for_update(of=("self",))
        .filter(institute=institute, eaushadhi_issue_no=issue_no)
        .first()
    )
    if existing and existing.sync_log and existing.sync_log.sync_type == DVDMSSyncType.acknowledge_issue:
        # A late prefill must not replace the acknowledgement result the acknowledgement task relies on.
        return existing
    if meta is None:
        # An unresolved "issue changed" warning outlives a refetch; it clears once the items are entered again.
        kept = (existing.meta or {}).get("error") if existing else None
        meta = {"error": kept} if kept and kept.get("code") == ISSUE_CHANGED else {}
    fields = {"outward_record": outward_record, "sync_log": sync_log, "meta": meta}
    inward_record, _ = DVDMSInwardRecord.objects.update_or_create(
        institute=institute,
        eaushadhi_issue_no=issue_no,
        defaults={**fields, "updated_by": user},
        create_defaults={**fields, "created_by": user, "updated_by": user},
    )
    return inward_record


@shared_task(
    bind=True,
    name="care_dvdms.tasks.prefill_inward_record_task",
    max_retries=int(settings.DVDMS_API_RETRY_COUNT),
    autoretry_for=(requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def prefill_inward_record_task(self, institute_id, outward_record_id, user_id, issue_no=None):
    logger.info(
        "Celery Task Triggered: prefill_inward_record_task | "
        "institute_id=%s outward_record_id=%s issue_no=%s attempt=%s",
        institute_id,
        outward_record_id,
        issue_no,
        self.request.retries + 1,
    )

    institute = get_object_or_404(DVDMSInstitute, external_id=institute_id)
    outward_record = get_object_or_404(
        DVDMSOutwardRecordOrder.objects.select_related("record_order__institute_store"),
        external_id=outward_record_id,
        record_order__institute=institute,
    )
    user = get_object_or_404(User, external_id=user_id)

    to_store_id = outward_record.record_order.institute_supplier.eaushadhi_warehouse_id
    if not issue_no:
        logger.info(
            "prefill_inward_record_task: no issue_no in indent status for indent_no=%s",
            outward_record.eaushadhi_indent_no,
        )
        return

    request_payload = {"issueNo": issue_no, "storeId": to_store_id}
    sync_log = DVDMSSyncLog.objects.create(
        institute=institute,
        triggered_by=DVDMSSyncTriggeredBy.user,
        sync_type=DVDMSSyncType.fetch_issue,
        request_status=DVDMSSyncRequestStatus.pending,
        request_payload=request_payload,
        created_by=user,
        updated_by=user,
    )

    try:
        data = fetch_acknowledge_details(issue_no, to_store_id)
    except Exception as exc:
        error = record_sync_failure(sync_log, exc, attempt=self.request.retries + 1)
        logger.warning(
            "prefill_inward_record_task failed | issue_no=%s code=%s status=%s message=%s",
            issue_no,
            error["code"],
            error["status_code"],
            error["message"],
        )
        # The inward record only exists once this call has succeeded at least once, so an earlier
        # failure is kept on the outward record instead - the UI reads whichever it is showing.
        existing_inward = DVDMSInwardRecord.objects.filter(
            institute=institute, eaushadhi_issue_no=issue_no, deleted=False
        ).first()
        store_fetch_failure(existing_inward or outward_record, user, error)
        raise
    else:
        sync_log.request_status = DVDMSSyncRequestStatus.success
        sync_log.response_payload = data
        sync_log.save(update_fields=["request_status", "response_payload", "modified_date"])

        # One transaction, so a reader never sees the new items without the warning.
        with transaction.atomic():
            inward_record = _upsert_inward_record(institute, outward_record, sync_log, user, issue_no)
            _, retired_any = sync_inward_items(inward_record, data, user)
            record_issue_change(inward_record, user, retired_any)


def _set_record_delivery_status(record_delivery, new_status, user):
    record_delivery.status = new_status
    record_delivery.updated_by = user
    record_delivery.save(update_fields=["status", "updated_by", "modified_date"])


CARE_COMPLETION_FAILED = "CARE_COMPLETION_FAILED"


def _store_completion_failure(inward_record, user, exc):
    """The delivery stays `received` (DVDMS accepted it); the error tells the user CARE could not add the stock."""
    error = {
        **describe_error(exc),
        "code": CARE_COMPLETION_FAILED,
        "sync_type": "complete_delivery",
        "failed_at": care_now().isoformat(),
    }
    store_record_error(inward_record, user, error)


class CompleteRecordDeliveryTask(Task):
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Retries on a busy order or stock row ran out."""
        inward_record = DVDMSInwardRecord.objects.filter(external_id=kwargs["inward_record_id"]).first()
        if inward_record is not None:
            _store_completion_failure(inward_record, None, exc)


@shared_task(
    bind=True,
    base=CompleteRecordDeliveryTask,
    name="care_dvdms.tasks.complete_record_delivery_task",
    max_retries=5,
    autoretry_for=(ObjectLocked,),
    retry_backoff=True,
    retry_backoff_max=60,
    retry_jitter=True,
)
def complete_record_delivery_task(self, institute_id, inward_record_id, user_id):
    """DVDMS has acknowledged the issue: take the delivery into inventory.

    A failure leaves the delivery `received` with an error on the inward record; completing it again only
    retries the stock. A busy order or stock row is retried first.
    """
    logger.info(
        "Celery Task Triggered: complete_record_delivery_task | institute_id=%s inward_record_id=%s attempt=%s",
        institute_id,
        inward_record_id,
        self.request.retries + 1,
    )

    institute = get_object_or_404(DVDMSInstitute, external_id=institute_id)
    user = get_object_or_404(User, external_id=user_id)

    with transaction.atomic():
        inward_record = get_object_or_404(
            DVDMSInwardRecord.objects.select_for_update(of=("self",)).select_related("record_delivery", "sync_log"),
            external_id=inward_record_id,
            institute=institute,
        )
        record_delivery = inward_record.record_delivery
        if record_delivery.status != DVDMSRecordDeliveryStatus.received or not is_acknowledged(inward_record):
            logger.info(
                "complete_record_delivery_task: inward_record=%s is not awaiting stock, skipping", inward_record_id
            )
            return

        try:
            with transaction.atomic():
                complete_record_delivery(record_delivery, user)
        except ObjectLocked:
            raise
        except Exception as exc:
            logger.exception("complete_record_delivery_task failed | inward_record=%s", inward_record_id)
            _store_completion_failure(inward_record, user, exc)
        else:
            if (inward_record.meta or {}).get("error"):
                store_record_error(inward_record, user, None)


def _dispatch_record_delivery_completion(institute_id, inward_record_id, user_id):
    transaction.on_commit(
        lambda: complete_record_delivery_task.delay(
            institute_id=institute_id, inward_record_id=inward_record_id, user_id=user_id
        )
    )


def _release_delivery(record_delivery, user):
    """Take the delivery out of `received` again, so the user can fix the items and mark it received again.

    A delivery stuck in `received` can be restarted while an earlier refetch is still running, so the state is
    re-read under lock rather than trusted from the caller: only an attempt that still owns an unacknowledged
    `received` delivery releases it. A late failure must never reopen a delivery DVDMS has since accepted.
    """
    with transaction.atomic():
        # Lock order everywhere: inward record, then record delivery. Re-locking a held row is a no-op.
        inward_record = (
            DVDMSInwardRecord.objects.select_for_update(of=("self",))
            .select_related("sync_log")
            .get(pk=record_delivery.inward_record_id)
        )
        locked = DVDMSRecordDelivery.objects.select_for_update().get(pk=record_delivery.pk)
        if locked.status != DVDMSRecordDeliveryStatus.received or is_acknowledged(inward_record):
            logger.info(
                "_release_delivery: record_delivery=%s is no longer awaiting a check (status=%s), leaving it alone",
                locked.external_id,
                locked.status,
            )
            return
        has_items = locked.item_deliveries.exists()
        new_status = DVDMSRecordDeliveryStatus.in_progress if has_items else DVDMSRecordDeliveryStatus.pending
        _set_record_delivery_status(locked, new_status, user)
        record_delivery.status = locked.status


@shared_task(
    bind=True,
    name="care_dvdms.tasks.refetch_issue_task",
    max_retries=int(settings.DVDMS_API_RETRY_COUNT),
    autoretry_for=ACKNOWLEDGEMENT_RETRY_EXCEPTIONS,
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def refetch_issue_task(self, institute_id, inward_record_id, user_id):
    """First step after the user marks a delivery received: check DVDMS has not changed the issue.

    Unchanged: queue the acknowledgement. Changed, or the check failed for good: release the delivery; the reason is
    already on the inward record. Nothing is acknowledged and no stock is added.
    """
    logger.info(
        "Celery Task Triggered: refetch_issue_task | institute_id=%s inward_record_id=%s attempt=%s",
        institute_id,
        inward_record_id,
        self.request.retries + 1,
    )

    institute = get_object_or_404(DVDMSInstitute, external_id=institute_id)
    user = get_object_or_404(User, external_id=user_id)
    inward_record = get_object_or_404(
        DVDMSInwardRecord.objects.select_related(
            "outward_record__record_order__institute_supplier", "record_delivery", "sync_log"
        ),
        external_id=inward_record_id,
        institute=institute,
    )
    record_delivery = inward_record.record_delivery
    if record_delivery.status != DVDMSRecordDeliveryStatus.received or is_acknowledged(inward_record):
        logger.info("refetch_issue_task: inward_record=%s delivery is not awaiting a check, skipping", inward_record_id)
        return

    try:
        # Released in the same transaction as the sync, so the user never sees new items on a received delivery.
        changed = refetch_inward_items(
            institute,
            inward_record,
            user,
            allow_received=True,
            on_changed=lambda: _release_delivery(record_delivery, user),
        )
    except Exception as exc:
        if isinstance(exc, ACKNOWLEDGEMENT_RETRY_EXCEPTIONS) and self.request.retries < self.max_retries:
            raise
        with transaction.atomic():
            _release_delivery(record_delivery, user)
        raise

    if changed:
        return

    _dispatch_acknowledgement(institute_id, inward_record_id, user_id)


def _dispatch_issue_refetch(institute_id, inward_record_id, user_id):
    transaction.on_commit(
        lambda: refetch_issue_task.delay(institute_id=institute_id, inward_record_id=inward_record_id, user_id=user_id)
    )


def _dispatch_acknowledgement(institute_id, inward_record_id, user_id):
    transaction.on_commit(
        lambda: save_acknowledgement_task.delay(
            institute_id=institute_id, inward_record_id=inward_record_id, user_id=user_id
        )
    )


@shared_task(
    bind=True,
    name="care_dvdms.tasks.save_acknowledgement_task",
    max_retries=int(settings.DVDMS_API_RETRY_COUNT),
    autoretry_for=ACKNOWLEDGEMENT_RETRY_EXCEPTIONS,
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def save_acknowledgement_task(self, institute_id, inward_record_id, user_id):
    logger.info(
        "Celery Task Triggered: save_acknowledgement_task | institute_id=%s inward_record_id=%s attempt=%s",
        institute_id,
        inward_record_id,
        self.request.retries + 1,
    )

    institute = get_object_or_404(DVDMSInstitute, external_id=institute_id)
    user = get_object_or_404(User, external_id=user_id)

    with transaction.atomic():
        inward_record = get_object_or_404(
            DVDMSInwardRecord.objects.select_for_update(of=("self",))
            .select_related("outward_record__record_order__institute_store", "record_delivery", "sync_log")
            .prefetch_related("items__item_delivery__supply_delivery"),
            external_id=inward_record_id,
            institute=institute,
        )
        record_delivery = inward_record.record_delivery
        if record_delivery.status != DVDMSRecordDeliveryStatus.received:
            logger.info(
                "save_acknowledgement_task: inward_record=%s delivery is not received, skipping", inward_record_id
            )
            return

        last_sync_log = inward_record.sync_log
        if (
            last_sync_log is not None
            and last_sync_log.sync_type == DVDMSSyncType.acknowledge_issue
            and last_sync_log.request_status == DVDMSSyncRequestStatus.success
        ):
            logger.info(
                "save_acknowledgement_task: inward_record=%s already acknowledged, skipping",
                inward_record_id,
            )
            _dispatch_record_delivery_completion(institute_id, inward_record_id, user_id)
            return

        items = inward_record.items.all()
        if not items or any(not hasattr(item, "item_delivery") for item in items):
            logger.info(
                "save_acknowledgement_task: inward_record=%s has no items with a delivery yet, releasing",
                inward_record_id,
            )
            _release_delivery(record_delivery, user)
            return

        if find_unusable_supply_delivery(item.item_delivery for item in items):
            logger.warning(
                "save_acknowledgement_task: inward_record=%s has accepted stock without a usable supply delivery, "
                "releasing without acknowledging",
                inward_record_id,
            )
            _release_delivery(record_delivery, user)
            store_record_error(
                inward_record,
                user,
                {
                    "code": UNUSABLE_SUPPLY_DELIVERY_CODE,
                    "message": UNUSABLE_SUPPLY_DELIVERY_MESSAGE,
                    "sync_type": DVDMSSyncType.acknowledge_issue,
                    "failed_at": care_now().isoformat(),
                },
            )
            return

        sync_log = DVDMSSyncLog.objects.create(
            institute=institute,
            triggered_by=DVDMSSyncTriggeredBy.user,
            sync_type=DVDMSSyncType.acknowledge_issue,
            request_status=DVDMSSyncRequestStatus.pending,
            created_by=user,
            updated_by=user,
        )

        request_exc = None
        try:
            payload = build_acknowledge_save_payload(inward_record)
            sync_log.request_payload = payload
            sync_log.save(update_fields=["request_payload", "modified_date"])
            response, http_status_code = save_acknowledgement(payload)
        except Exception as exc:
            request_exc = exc
            error = record_sync_failure(sync_log, exc, attempt=self.request.retries + 1)
            logger.warning(
                "save_acknowledgement_task failed | inward_record=%s code=%s status=%s message=%s",
                inward_record_id,
                error["code"],
                error["status_code"],
                error["message"],
            )
        else:
            error = None
            sync_log.request_status = DVDMSSyncRequestStatus.success
            sync_log.response_payload = response
            sync_log.http_status_code = http_status_code
            sync_log.save(update_fields=["request_status", "response_payload", "http_status_code", "modified_date"])

        will_retry = (
            isinstance(request_exc, ACKNOWLEDGEMENT_RETRY_EXCEPTIONS) and self.request.retries < self.max_retries
        )
        if request_exc is not None and not will_retry:
            _set_record_delivery_status(record_delivery, DVDMSRecordDeliveryStatus.acknowledgement_failed, user)
            record_delivery.item_deliveries.update(
                status=DVDMSRecordItemDeliveryStatus.reversed, updated_by=user, modified_date=care_now()
            )

        inward_record.sync_log = sync_log
        if not will_retry:
            inward_record.meta = {"error": error} if error else {}
        inward_record.updated_by = user
        inward_record.save(update_fields=["sync_log", "meta", "updated_by", "modified_date"])

    if request_exc is not None:
        raise request_exc

    _dispatch_record_delivery_completion(institute_id, inward_record_id, user_id)

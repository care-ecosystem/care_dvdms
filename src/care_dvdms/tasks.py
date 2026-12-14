# Celery tasks for background processing.
# This file is auto-imported in apps.py ready().

import logging

import requests
from care.users.models import User
from care.utils.shortcuts import get_object_or_404
from celery import shared_task
from django.db import transaction

from care_dvdms.api.services.dvdms_acknowledge_services import (
    build_acknowledge_save_payload,
    fetch_acknowledge_details,
    save_acknowledgement,
)
from care_dvdms.api.services.dvdms_indent_services import build_save_indent_payload, save_indent
from care_dvdms.api.services.dvdms_inward_services import IssueChangedAfterCompletionError, sync_inward_items
from care_dvdms.models.dvdms_institute import DVDMSInstitute
from care_dvdms.models.dvdms_inward_record import DVDMSInwardRecord
from care_dvdms.models.dvdms_outward_record_order import (
    DVDMSOutwardRecordOrder,
    DVDMSOutwardRecordOrderStatus,
)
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
    fields = {"outward_record": outward_record, "sync_log": sync_log, "meta": meta if meta is not None else {}}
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
        store_record_error(existing_inward or outward_record, user, error)
        raise
    else:
        sync_log.request_status = DVDMSSyncRequestStatus.success
        sync_log.response_payload = data
        sync_log.save(update_fields=["request_status", "response_payload", "modified_date"])

        inward_record = _upsert_inward_record(institute, outward_record, sync_log, user, issue_no)

        try:
            sync_inward_items(inward_record, data, user)
        except IssueChangedAfterCompletionError:
            logger.warning("prefill_inward_record_task: issue %s changed after stock was added, left as is", issue_no)


@shared_task(
    bind=True,
    name="care_dvdms.tasks.save_acknowledgement_task",
    max_retries=int(settings.DVDMS_API_RETRY_COUNT),
    autoretry_for=(requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def save_acknowledgement_task(self, institute_id, inward_record_id, user_id, is_retry=False):
    logger.info(
        "Celery Task Triggered: save_acknowledgement_task | institute_id=%s inward_record_id=%s attempt=%s",
        institute_id,
        inward_record_id,
        self.request.retries + 1,
    )

    from care_dvdms.api.viewsets.dvdms_record_delivery import _sync_acknowledgement_status

    institute = get_object_or_404(DVDMSInstitute, external_id=institute_id)
    user = get_object_or_404(User, external_id=user_id)

    with transaction.atomic():
        inward_record = get_object_or_404(
            DVDMSInwardRecord.objects.select_for_update(of=("self",))
            .select_related("outward_record__record_order__institute_store", "record_delivery", "sync_log")
            .prefetch_related("items__item_delivery"),
            external_id=inward_record_id,
            institute=institute,
        )
        record_delivery = inward_record.record_delivery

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
            _sync_acknowledgement_status(record_delivery, last_sync_log, user)
            return

        if (
            not is_retry
            and self.request.retries == 0
            and last_sync_log is not None
            and last_sync_log.sync_type == DVDMSSyncType.acknowledge_issue
            and last_sync_log.request_status == DVDMSSyncRequestStatus.failure
        ):
            logger.info(
                "save_acknowledgement_task: inward_record=%s previous acknowledgement failed, "
                "not auto-retrying - use retry_acknowledgement to force another attempt",
                inward_record_id,
            )
            _sync_acknowledgement_status(record_delivery, last_sync_log, user)
            return

        items = inward_record.items.all()
        if not items or any(not hasattr(item, "item_delivery") for item in items):
            logger.info(
                "save_acknowledgement_task: inward_record=%s has no items with a delivery yet, skipping",
                inward_record_id,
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

        _sync_acknowledgement_status(record_delivery, sync_log, user)

        inward_record.sync_log = sync_log
        inward_record.meta = {"error": error} if error else {}
        inward_record.updated_by = user
        inward_record.save(update_fields=["sync_log", "meta", "updated_by", "modified_date"])

    if request_exc is not None:
        raise request_exc

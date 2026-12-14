from care.emr.api.viewsets.base import EMRBaseViewSet
from care.emr.models.supply_delivery import DeliveryOrder
from care.security.authorization.base import AuthorizationController
from care.utils.shortcuts import get_object_or_404
from django.db import IntegrityError
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.filters import OrderingFilter
from rest_framework.response import Response

from care_dvdms.api.services.dvdms_client import describe_error
from care_dvdms.api.services.dvdms_inward_services import (
    COMPLETED_RECORD_DELIVERY_STATUSES,
    IssueChangedAfterCompletionError,
    refetch_inward_items,
)
from care_dvdms.api.specs.dvdms_record_delivery import (
    DVDMSRecordDeliveryCreateSpec,
    DVDMSRecordDeliveryDetailSpec,
    DVDMSRecordDeliveryListSpec,
    DVDMSRecordDeliveryUpdateSpec,
)
from care_dvdms.api.viewsets.dvdms_record_item_delivery import _dispatch_acknowledgement
from care_dvdms.models.dvdms_institute import DVDMSInstitute
from care_dvdms.models.dvdms_inward_record import DVDMSInwardRecord
from care_dvdms.models.dvdms_record_delivery import (
    DVDMSRecordDelivery,
    DVDMSRecordDeliveryStatus,
)
from care_dvdms.models.dvdms_record_order import DVDMSRecordOrder
from care_dvdms.models.dvdms_sync_log import DVDMSSyncRequestStatus, DVDMSSyncType

ACKNOWLEDGEMENT_STATUS_BY_SYNC_STATUS = {
    DVDMSSyncRequestStatus.success: DVDMSRecordDeliveryStatus.acknowledged,
    DVDMSSyncRequestStatus.failure: DVDMSRecordDeliveryStatus.acknowledgement_failed,
}

SELECT_RELATED_FIELDS = (
    "inward_record",
    "delivery_order",
    "delivery_order__destination",
    "delivery_order__supplier",
    "record_order",
    "record_order__order",
    "created_by",
    "updated_by",
)


def _sync_acknowledgement_status(record_delivery, sync_log, user=None):
    if sync_log.sync_type != DVDMSSyncType.acknowledge_issue:
        return
    if record_delivery.status not in COMPLETED_RECORD_DELIVERY_STATUSES:
        return

    next_status = ACKNOWLEDGEMENT_STATUS_BY_SYNC_STATUS.get(sync_log.request_status)
    if next_status is None or record_delivery.status == next_status:
        return

    record_delivery.status = next_status
    update_fields = ["status", "modified_date"]
    if user is not None:
        record_delivery.updated_by = user
        update_fields.append("updated_by")
    record_delivery.save(update_fields=update_fields)


class DVDMSRecordDeliveryFilters(filters.FilterSet):
    delivery_order = filters.UUIDFilter(field_name="delivery_order__external_id")


@extend_schema(tags=["DVDMS: Record Delivery"])
class DVDMSRecordDeliveryViewSet(EMRBaseViewSet):
    """
    ViewSet for managing DVDMS record deliveries under an inward record.
    Nested under: /institute/{institute_id}/record_inwards/{record_inward_id}/delivery/
    """

    database_model = DVDMSRecordDelivery
    lookup_field = "external_id"
    filterset_class = DVDMSRecordDeliveryFilters
    filter_backends = [filters.DjangoFilterBackend, OrderingFilter]
    ordering_fields = ["created_date", "modified_date"]

    def get_institute(self):
        institute_id = self.kwargs.get("institute_id")
        if not institute_id:
            raise NotFound("institute_id is required")
        return get_object_or_404(DVDMSInstitute, external_id=institute_id, deleted=False)

    def get_inward_record(self, institute):
        record_inward_id = self.kwargs.get("record_inward_id")
        if not record_inward_id:
            raise NotFound("record_inward_id is required")
        return get_object_or_404(
            DVDMSInwardRecord,
            external_id=record_inward_id,
            institute=institute,
            deleted=False,
        )

    def _authorize_facility(self, institute):
        if not AuthorizationController.call("can_use_dvdms_integration", self.request.user, institute.facility):
            raise PermissionDenied("You are not authorized to use DVDMS plugin for this facility")

    def _authorize_manage_facility(self, institute):
        if not AuthorizationController.call("can_manage_dvdms_integration", self.request.user, institute.facility):
            raise PermissionDenied("You are not authorized to manage DVDMS plugin for this facility")

    def get_queryset(self):
        institute = self.get_institute()
        self._authorize_facility(institute)
        inward_record = self.get_inward_record(institute)
        return DVDMSRecordDelivery.objects.filter(inward_record=inward_record, deleted=False).select_related(
            *SELECT_RELATED_FIELDS
        )

    def list(self, request, *args, **kwargs):
        """GET .../delivery/ - List record deliveries for an inward record"""
        queryset = self.filter_queryset(self.get_queryset())
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request)
        results = [DVDMSRecordDeliveryListSpec.serialize(o).to_json() for o in page]
        return paginator.get_paginated_response(results)

    def retrieve(self, request, *args, **kwargs):
        """GET .../delivery/{record_delivery_id}/ - Get record delivery with item-level details"""
        record_delivery = get_object_or_404(
            self.get_queryset().prefetch_related(
                "item_deliveries",
                "item_deliveries__inward_record_item",
                "item_deliveries__supply_delivery",
                "item_deliveries__supply_delivery__supplied_item",
                "item_deliveries__supply_delivery__supplied_item__product_knowledge",
            ),
            external_id=self.kwargs.get(self.lookup_field),
        )
        result = DVDMSRecordDeliveryDetailSpec.serialize(record_delivery)
        return Response(result.to_json(), status=status.HTTP_200_OK)

    def create(self, request, *args, **kwargs):
        """POST .../delivery/ - Create a record delivery"""
        institute = self.get_institute()
        self._authorize_manage_facility(institute)
        inward_record = self.get_inward_record(institute)

        spec = DVDMSRecordDeliveryCreateSpec(**request.data)

        record_order = None
        if spec.record_order:
            record_order = get_object_or_404(
                DVDMSRecordOrder,
                external_id=spec.record_order,
                institute=institute,
                deleted=False,
            )
            if inward_record.outward_record is None or record_order.id != inward_record.outward_record.record_order_id:
                return Response(
                    {"error": "record_order does not match the record order for this inward record"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif inward_record.outward_record is not None:
            record_order = inward_record.outward_record.record_order
        delivery_order = get_object_or_404(
            DeliveryOrder,
            external_id=spec.delivery_order,
            destination__facility=institute.facility,
        )

        try:
            record_delivery = DVDMSRecordDelivery.objects.create(
                inward_record=inward_record,
                record_order=record_order,
                delivery_order=delivery_order,
                status=spec.status,
                created_by=request.user,
                updated_by=request.user,
            )
        except IntegrityError:
            return Response(
                {
                    "error": "delivery_order is already linked to an inward_record",
                    "code": "DELIVERY_ORDER_ALREADY_LINKED",
                },
                status=status.HTTP_409_CONFLICT,
            )

        result = DVDMSRecordDeliveryListSpec.serialize(record_delivery)
        return Response(result.to_json(), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        """PATCH .../delivery/{record_delivery_id}/ - Update record delivery status"""
        institute = self.get_institute()
        self._authorize_manage_facility(institute)

        record_delivery_id = self.kwargs.get(self.lookup_field)
        spec = DVDMSRecordDeliveryUpdateSpec(**request.data)

        record_delivery = get_object_or_404(
            self.get_queryset(),
            external_id=record_delivery_id,
        )

        should_acknowledge = (
            spec.status == DVDMSRecordDeliveryStatus.received
            and record_delivery.status != DVDMSRecordDeliveryStatus.received
        )

        record_delivery.status = spec.status
        record_delivery.updated_by = request.user
        record_delivery.save(update_fields=["status", "updated_by", "modified_date"])

        if should_acknowledge:
            _dispatch_acknowledgement(institute, record_delivery.inward_record, request.user)

        result = DVDMSRecordDeliveryListSpec.serialize(record_delivery)
        return Response(result.to_json(), status=status.HTTP_200_OK)

    def retry_acknowledgement(self, request, *args, **kwargs):
        """POST .../delivery/{record_delivery_id}/retry-acknowledgement/ - Retry sending the acknowledgement to DVDMS"""
        institute = self.get_institute()
        self._authorize_manage_facility(institute)
        inward_record = self.get_inward_record(institute)

        record_delivery = get_object_or_404(self.get_queryset(), external_id=self.kwargs.get(self.lookup_field))

        last_sync_log = inward_record.sync_log
        already_acknowledged = (
            last_sync_log is not None
            and last_sync_log.sync_type == DVDMSSyncType.acknowledge_issue
            and last_sync_log.request_status == DVDMSSyncRequestStatus.success
        )

        if already_acknowledged:
            _sync_acknowledgement_status(record_delivery, last_sync_log, request.user)
        elif record_delivery.status != DVDMSRecordDeliveryStatus.received:
            record_delivery.status = DVDMSRecordDeliveryStatus.received
            record_delivery.updated_by = request.user
            record_delivery.save(update_fields=["status", "updated_by", "modified_date"])

        _dispatch_acknowledgement(institute, inward_record, request.user, is_retry=True)

        return Response(status=status.HTTP_202_ACCEPTED)

    def validate_issue(self, request, *args, **kwargs):
        """POST .../delivery/{record_delivery_id}/validate-issue/ - Re-fetch the issue from DVDMS before completing.

        200 when DVDMS still matches what was entered. 409 ISSUE_CHANGED when it does not: the stored items
        are replaced and the draft delivery is cleared, so the user has to enter it again.
        """
        institute = self.get_institute()
        self._authorize_manage_facility(institute)
        inward_record = self.get_inward_record(institute)
        record_delivery = get_object_or_404(self.get_queryset(), external_id=self.kwargs.get(self.lookup_field))

        if record_delivery.status in COMPLETED_RECORD_DELIVERY_STATUSES:
            return Response(
                {"error": "This delivery is already completed", "code": "DELIVERY_ALREADY_RECEIVED"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if inward_record.outward_record is None:
            return Response(
                {"error": "This issue is not linked to an indent", "code": "OUTWARDS_RECORD_NOT_FOUND"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            changed = refetch_inward_items(institute, inward_record, request.user)
        except IssueChangedAfterCompletionError:
            return Response(
                {
                    "error": "DVDMS changed this issue after stock was added",
                    "code": "ISSUE_CHANGED_AFTER_COMPLETION",
                },
                status=status.HTTP_409_CONFLICT,
            )
        except Exception as exc:
            error = describe_error(exc)
            return Response(
                {"error": error["message"], "code": error["code"]},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if changed:
            return Response(
                {"error": "DVDMS changed this issue. Enter the delivery items again.", "code": "ISSUE_CHANGED"},
                status=status.HTTP_409_CONFLICT,
            )
        return Response({"changed": False}, status=status.HTTP_200_OK)

from datetime import timedelta

from care.emr.api.viewsets.base import EMRBaseViewSet
from care.emr.models.supply_delivery import DeliveryOrder
from care.security.authorization.base import AuthorizationController
from care.utils.shortcuts import get_object_or_404
from care.utils.time_util import care_now
from django.db import IntegrityError, transaction
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.filters import OrderingFilter
from rest_framework.response import Response

from care_dvdms.api.services.dvdms_inward_services import (
    COMPLETED_RECORD_DELIVERY_STATUSES,
    UNUSABLE_SUPPLY_DELIVERY_CODE,
    UNUSABLE_SUPPLY_DELIVERY_MESSAGE,
    clear_issue_change_if_resolved,
    find_unusable_supply_delivery,
    is_acknowledged,
)
from care_dvdms.api.specs.dvdms_record_delivery import (
    DVDMSRecordDeliveryCreateSpec,
    DVDMSRecordDeliveryDetailSpec,
    DVDMSRecordDeliveryListSpec,
    DVDMSRecordDeliveryUpdateSpec,
)
from care_dvdms.models.dvdms_institute import DVDMSInstitute
from care_dvdms.models.dvdms_inward_record import DVDMSInwardRecord
from care_dvdms.models.dvdms_record_delivery import (
    DVDMSRecordDelivery,
    DVDMSRecordDeliveryStatus,
)
from care_dvdms.models.dvdms_record_order import DVDMSRecordOrder
from care_dvdms.tasks import _dispatch_issue_refetch, _dispatch_record_delivery_completion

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


CREATE_STATUSES = (DVDMSRecordDeliveryStatus.pending, DVDMSRecordDeliveryStatus.in_progress)
STUCK_RECEIVED_AFTER = timedelta(minutes=15)
START_STATUSES = (
    DVDMSRecordDeliveryStatus.pending,
    DVDMSRecordDeliveryStatus.in_progress,
    DVDMSRecordDeliveryStatus.acknowledgement_failed,
)
UPDATE_STATUSES = (
    DVDMSRecordDeliveryStatus.pending,
    DVDMSRecordDeliveryStatus.in_progress,
    DVDMSRecordDeliveryStatus.cancelled,
)


def _invalid_status(allowed):
    return Response(
        {
            "error": f"Status must be one of: {', '.join(allowed)}",
            "code": "INVALID_RECORD_DELIVERY_STATUS",
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


def _in_progress_error():
    return Response(
        {"error": "This delivery is already being acknowledged", "code": "ACKNOWLEDGEMENT_IN_PROGRESS"},
        status=status.HTTP_409_CONFLICT,
    )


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
        if spec.status not in CREATE_STATUSES:
            return _invalid_status(CREATE_STATUSES)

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

        if spec.status == DVDMSRecordDeliveryStatus.received:
            error = self._start_completion(institute, record_delivery, request.user)
            if error:
                return error
            return Response(DVDMSRecordDeliveryListSpec.serialize(record_delivery).to_json(), status=status.HTTP_200_OK)

        if spec.status not in UPDATE_STATUSES:
            return _invalid_status((*UPDATE_STATUSES, DVDMSRecordDeliveryStatus.received))

        with transaction.atomic():
            locked = DVDMSRecordDelivery.objects.select_for_update().get(pk=record_delivery.pk)
            if locked.status in COMPLETED_RECORD_DELIVERY_STATUSES:
                return Response(
                    {"error": "This delivery is already completed", "code": "DELIVERY_ALREADY_RECEIVED"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            locked.status = spec.status
            locked.updated_by = request.user
            locked.save(update_fields=["status", "updated_by", "modified_date"])
        record_delivery.status = locked.status

        result = DVDMSRecordDeliveryListSpec.serialize(record_delivery)
        return Response(result.to_json(), status=status.HTTP_200_OK)

    def _restart_stuck(self, institute, record_delivery, user):
        """A `received` delivery nothing has moved for a long time lost its task: start the chain again."""
        with transaction.atomic():
            locked = DVDMSRecordDelivery.objects.select_for_update().get(pk=record_delivery.pk)
            is_stuck = care_now() - locked.modified_date >= STUCK_RECEIVED_AFTER
            if locked.status != DVDMSRecordDeliveryStatus.received or not is_stuck:
                return _in_progress_error()
            locked.updated_by = user
            locked.save(update_fields=["updated_by", "modified_date"])
            inward_record = record_delivery.inward_record
            _dispatch_issue_refetch(str(institute.external_id), str(inward_record.external_id), str(user.external_id))
        return None

    def _start_completion(self, institute, record_delivery, user):
        """Mark the delivery `received`, then hand it to the refetch task.

        The tasks run in order: refetch the issue, acknowledge to DVDMS, and only then take the items into
        inventory. A delivery already `received` whose acknowledgement DVDMS accepted only retries the stock step.
        Returns an error response, or None once the task is queued.
        """
        inward_record = record_delivery.inward_record
        if record_delivery.status == DVDMSRecordDeliveryStatus.received:
            if not is_acknowledged(inward_record):
                return self._restart_stuck(institute, record_delivery, user)
            _dispatch_record_delivery_completion(
                str(institute.external_id), str(inward_record.external_id), str(user.external_id)
            )
            return None
        if record_delivery.status not in START_STATUSES:
            return Response(
                {"error": "This delivery can no longer be completed", "code": "DELIVERY_ALREADY_RECEIVED"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if inward_record.outward_record is None:
            return Response(
                {"error": "This issue is not linked to an indent", "code": "OUTWARDS_RECORD_NOT_FOUND"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            # Lock order everywhere: inward record, then record delivery, then item deliveries.
            DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(pk=inward_record.pk)
            locked = DVDMSRecordDelivery.objects.select_for_update().get(pk=record_delivery.pk)
            if locked.status not in START_STATUSES:
                return _in_progress_error()
            items = inward_record.items.select_related("item_delivery__supply_delivery")
            if not items or any(not hasattr(item, "item_delivery") for item in items):
                return Response(
                    {"error": "Enter a delivery for every issued item first", "code": "ITEMS_NOT_ENTERED"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            unusable = find_unusable_supply_delivery(item.item_delivery for item in items)
            if unusable:
                return Response(
                    {
                        "error": UNUSABLE_SUPPLY_DELIVERY_MESSAGE,
                        "code": UNUSABLE_SUPPLY_DELIVERY_CODE,
                        "inward_record_item": str(unusable.inward_record_item.external_id),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            clear_issue_change_if_resolved(inward_record, user)
            locked.status = DVDMSRecordDeliveryStatus.received
            locked.updated_by = user
            locked.save(update_fields=["status", "updated_by", "modified_date"])
            _dispatch_issue_refetch(str(institute.external_id), str(inward_record.external_id), str(user.external_id))
        record_delivery.status = locked.status
        return None

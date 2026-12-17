from care.emr.api.viewsets.base import EMRBaseViewSet
from care.emr.models.supply_delivery import SupplyDelivery
from care.emr.resources.inventory.supply_delivery.spec import SupplyDeliveryStatusOptions
from care.security.authorization.base import AuthorizationController
from care.utils.shortcuts import get_object_or_404
from django.db import IntegrityError, transaction
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.filters import OrderingFilter
from rest_framework.response import Response

from care_dvdms.api.services.dvdms_inward_services import clear_issue_change_if_resolved
from care_dvdms.api.specs.dvdms_record_item_delivery import (
    DVDMSRecordItemDeliveryCreateSpec,
    DVDMSRecordItemDeliveryListSpec,
    DVDMSRecordItemDeliveryUpdateSpec,
)
from care_dvdms.models.dvdms_institute import DVDMSInstitute
from care_dvdms.models.dvdms_inward_item_record import DVDMSInwardItemRecord, DVDMSInwardItemRecordStatus
from care_dvdms.models.dvdms_inward_record import DVDMSInwardRecord
from care_dvdms.models.dvdms_record_delivery import DVDMSRecordDelivery, DVDMSRecordDeliveryStatus
from care_dvdms.models.dvdms_record_item_delivery import DVDMSRecordItemDelivery, DVDMSRecordItemDeliveryStatus

RETIRED_SUPPLY_DELIVERY_STATUSES = (
    SupplyDeliveryStatusOptions.abandoned.value,
    SupplyDeliveryStatusOptions.entered_in_error.value,
)


def _validate_quantities(dispatched, accepted, damaged, short):
    if any(value < 0 for value in (dispatched, accepted, damaged, short)):
        return Response(
            {
                "error": "quantity_dispatched, quantity_accepted, quantity_damaged, quantity_short cannot be negative",
                "code": "QUANTITY_NEGATIVE",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if accepted + damaged + short > dispatched:
        return Response(
            {
                "error": "quantity_accepted + quantity_damaged + quantity_short cannot exceed quantity_dispatched",
                "code": "QUANTITY_OVERFLOW",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _validate_supply_delivery_link(accepted, supply_delivery):
    if (accepted > 0) != (supply_delivery is not None):
        return Response(
            {
                "error": "A supply delivery is needed exactly when quantity_accepted is above 0",
                "code": "SUPPLY_DELIVERY_QUANTITY_MISMATCH",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _validate_retired(supply_delivery):
    if supply_delivery and supply_delivery.status not in RETIRED_SUPPLY_DELIVERY_STATUSES:
        return Response(
            {
                "error": "Abandon the current supply delivery before replacing or removing it",
                "code": "CURRENT_SUPPLY_DELIVERY_ACTIVE",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _derive_inward_item_status(dispatched, accepted, damaged, short):
    if accepted == dispatched and damaged == 0 and short == 0:
        return DVDMSInwardItemRecordStatus.received
    if accepted == 0 and damaged == 0:
        return DVDMSInwardItemRecordStatus.rejected
    if damaged == dispatched:
        return DVDMSInwardItemRecordStatus.damaged
    return DVDMSInwardItemRecordStatus.partially_received


def _sync_inward_item_status(item_delivery):
    inward_record_item = item_delivery.inward_record_item
    inward_record_item.status = _derive_inward_item_status(
        item_delivery.quantity_dispatched,
        item_delivery.quantity_accepted,
        item_delivery.quantity_damaged,
        item_delivery.quantity_short,
    )
    inward_record_item.save(update_fields=["status", "modified_date"])


EDITABLE_DELIVERY_STATUSES = (
    DVDMSRecordDeliveryStatus.pending,
    DVDMSRecordDeliveryStatus.in_progress,
    DVDMSRecordDeliveryStatus.acknowledgement_failed,
)


def _not_editable_error():
    return Response(
        {
            "error": "This delivery is being acknowledged or is completed, so its items can no longer be changed",
            "code": "DELIVERY_NOT_EDITABLE",
        },
        status=status.HTTP_409_CONFLICT,
    )


SELECT_RELATED_FIELDS = (
    "record_delivery",
    "inward_record_item",
    "supply_delivery",
    "supply_delivery__supplied_item",
    "supply_delivery__supplied_item__product_knowledge",
    "created_by",
    "updated_by",
)


@extend_schema(tags=["DVDMS: Record Item Delivery"])
class DVDMSRecordItemDeliveryViewSet(EMRBaseViewSet):
    """
    ViewSet for managing DVDMS record item deliveries under a record delivery.
    Nested under: /institute/{institute_id}/record_inwards/{record_inward_id}/delivery/{record_delivery_id}/items/
    """

    database_model = DVDMSRecordItemDelivery
    lookup_field = "external_id"
    filter_backends = [OrderingFilter]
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

    def get_record_delivery(self, inward_record):
        record_delivery_id = self.kwargs.get("record_delivery_id")
        if not record_delivery_id:
            raise NotFound("record_delivery_id is required")
        return get_object_or_404(
            DVDMSRecordDelivery,
            external_id=record_delivery_id,
            inward_record=inward_record,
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
        record_delivery = self.get_record_delivery(inward_record)
        return DVDMSRecordItemDelivery.objects.filter(record_delivery=record_delivery, deleted=False).select_related(
            *SELECT_RELATED_FIELDS
        )

    def create(self, request, *args, **kwargs):
        """POST .../items/ - Create a record item delivery"""
        institute = self.get_institute()
        self._authorize_manage_facility(institute)
        inward_record = self.get_inward_record(institute)
        record_delivery = self.get_record_delivery(inward_record)

        spec = DVDMSRecordItemDeliveryCreateSpec(**request.data)

        error = _validate_quantities(
            spec.quantity_dispatched, spec.quantity_accepted, spec.quantity_damaged, spec.quantity_short
        )
        if error:
            return error
        error = _validate_supply_delivery_link(spec.quantity_accepted, spec.supply_delivery)
        if error:
            return error

        try:
            with transaction.atomic():
                # An issue refresh replaces the inward items under this lock, so check the item after taking it.
                DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(pk=inward_record.pk)
                locked_delivery = DVDMSRecordDelivery.objects.select_for_update().get(pk=record_delivery.pk)
                if locked_delivery.status not in EDITABLE_DELIVERY_STATUSES:
                    return _not_editable_error()
                inward_record_item = get_object_or_404(
                    DVDMSInwardItemRecord,
                    external_id=spec.inward_record_item,
                    inward_record=inward_record,
                    deleted=False,
                )
                supply_delivery = (
                    get_object_or_404(
                        SupplyDelivery,
                        external_id=spec.supply_delivery,
                        order=record_delivery.delivery_order,
                    )
                    if spec.supply_delivery
                    else None
                )
                item_delivery = DVDMSRecordItemDelivery.objects.create(
                    record_delivery=record_delivery,
                    inward_record_item=inward_record_item,
                    supply_delivery=supply_delivery,
                    quantity_dispatched=spec.quantity_dispatched,
                    quantity_accepted=spec.quantity_accepted,
                    quantity_damaged=spec.quantity_damaged,
                    quantity_short=spec.quantity_short,
                    created_by=request.user,
                    updated_by=request.user,
                )
                if locked_delivery.status == DVDMSRecordDeliveryStatus.pending:
                    locked_delivery.status = DVDMSRecordDeliveryStatus.in_progress
                    locked_delivery.updated_by = request.user
                    locked_delivery.save(update_fields=["status", "updated_by", "modified_date"])
                clear_issue_change_if_resolved(inward_record, request.user)
        except IntegrityError:
            return Response(
                {
                    "error": "An active delivery already exists for this record_item",
                    "code": "RECORD_ITEM_ALREADY_HAS_DELIVERY",
                },
                status=status.HTTP_409_CONFLICT,
            )

        _sync_inward_item_status(item_delivery)

        result = DVDMSRecordItemDeliveryListSpec.serialize(item_delivery)
        return Response(result.to_json(), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        """PATCH .../items/{item_delivery_id}/ - Update a record item delivery"""
        institute = self.get_institute()
        self._authorize_manage_facility(institute)

        item_delivery_id = self.kwargs.get(self.lookup_field)
        spec = DVDMSRecordItemDeliveryUpdateSpec(**request.data)

        item_delivery = get_object_or_404(
            self.get_queryset(),
            external_id=item_delivery_id,
        )

        try:
            with transaction.atomic():
                # Lock order everywhere: inward record, record delivery, then the item delivery. An issue refresh
                # retires items under these locks, so load the item delivery again after taking them: a retired
                # one is gone (plain 404, same as an unknown id).
                DVDMSInwardRecord.objects.select_for_update(of=("self",)).get(
                    pk=item_delivery.record_delivery.inward_record_id
                )
                locked_delivery = DVDMSRecordDelivery.objects.select_for_update().get(
                    pk=item_delivery.record_delivery_id
                )
                item_delivery = get_object_or_404(
                    self.get_queryset(),
                    external_id=item_delivery_id,
                    inward_record_item__deleted=False,
                )
                error = self._apply_update(request, spec, item_delivery, locked_delivery)
        except IntegrityError:
            return Response(
                {
                    "error": "This supply delivery is already linked to another record item delivery",
                    "code": "SUPPLY_DELIVERY_ALREADY_LINKED",
                },
                status=status.HTTP_409_CONFLICT,
            )
        if error:
            return error

        _sync_inward_item_status(item_delivery)

        result = DVDMSRecordItemDeliveryListSpec.serialize(item_delivery)
        return Response(result.to_json(), status=status.HTTP_200_OK)

    def _apply_update(self, request, spec, item_delivery, locked_delivery):
        """Validate and save the update with the inward record and record delivery locked. Returns an error or None."""

        is_content_change = spec.supply_delivery is not None or any(
            value is not None for value in (spec.quantity_accepted, spec.quantity_damaged, spec.quantity_short)
        )
        editable = (DVDMSRecordItemDeliveryStatus.draft, DVDMSRecordItemDeliveryStatus.reversed)
        if is_content_change and item_delivery.status not in editable:
            return Response(
                {
                    "error": "Only draft or reversed record item deliveries can be edited",
                    "code": "RECORD_ITEM_DELIVERY_NOT_DRAFT",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        update_fields = ["updated_by", "modified_date"]
        if spec.supply_delivery is not None:
            error = _validate_retired(item_delivery.supply_delivery)
            if error:
                return error
            # An order-less inward item has no supply request to match, so only the order and status are checked.
            order_item = item_delivery.inward_record_item.record_order_item
            supply_request_filter = {"supply_request_id": order_item.supply_request_id} if order_item else {}
            item_delivery.supply_delivery = get_object_or_404(
                SupplyDelivery.objects.select_related("supplied_item__product_knowledge"),
                external_id=spec.supply_delivery,
                order_id=item_delivery.record_delivery.delivery_order_id,
                status=SupplyDeliveryStatusOptions.in_progress.value,
                **supply_request_filter,
            )
            update_fields.append("supply_delivery")
        if spec.quantity_accepted is not None:
            item_delivery.quantity_accepted = spec.quantity_accepted
            update_fields.append("quantity_accepted")
        if spec.quantity_damaged is not None:
            item_delivery.quantity_damaged = spec.quantity_damaged
            update_fields.append("quantity_damaged")
        if spec.quantity_short is not None:
            item_delivery.quantity_short = spec.quantity_short
            update_fields.append("quantity_short")
        if spec.status is not None:
            item_delivery.status = spec.status
            update_fields.append("status")
        elif is_content_change and item_delivery.status == DVDMSRecordItemDeliveryStatus.reversed:
            item_delivery.status = DVDMSRecordItemDeliveryStatus.draft
            update_fields.append("status")

        if (
            item_delivery.quantity_accepted == 0
            and item_delivery.supply_delivery is not None
            and spec.supply_delivery is None
        ):
            error = _validate_retired(item_delivery.supply_delivery)
            if error:
                return error
            item_delivery.supply_delivery = None
            update_fields.append("supply_delivery")

        error = _validate_quantities(
            item_delivery.quantity_dispatched,
            item_delivery.quantity_accepted,
            item_delivery.quantity_damaged,
            item_delivery.quantity_short,
        ) or (
            is_content_change
            and _validate_supply_delivery_link(item_delivery.quantity_accepted, item_delivery.supply_delivery)
        )
        if error:
            return error

        item_delivery.updated_by = request.user
        if locked_delivery.status not in EDITABLE_DELIVERY_STATUSES:
            return _not_editable_error()
        item_delivery.save(update_fields=update_fields)
        clear_issue_change_if_resolved(item_delivery.record_delivery.inward_record, request.user)
        return None

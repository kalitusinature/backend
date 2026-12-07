from rest_framework import generics, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .models import ServiceInquiry
from .service_inquiry_serializers import (
    ServiceInquiryCreateSerializer,
    ServiceInquirySerializer,
)
from .staff_api_views import StaffApiMixin, StaffReservationPagination


class ServiceInquiryCreate(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "service_inquiry_create"

    def post(self, request):
        serializer = ServiceInquiryCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        inquiry = serializer.save()
        return Response(
            {
                "detail": "Your inquiry has been received.",
                "id": inquiry.pk,
            },
            status=status.HTTP_201_CREATED,
        )


class StaffServiceInquiryList(StaffApiMixin, generics.ListAPIView):
    serializer_class = ServiceInquirySerializer
    pagination_class = StaffReservationPagination

    def get_queryset(self):
        queryset = ServiceInquiry.objects.all()
        service_type = self.request.query_params.get("service_type")
        if not service_type:
            return queryset

        valid_types = {choice for choice, _ in ServiceInquiry.ServiceType.choices}
        if service_type not in valid_types:
            raise ValidationError(
                {"service_type": "Select a valid service type."}
            )
        return queryset.filter(service_type=service_type)

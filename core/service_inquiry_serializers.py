from rest_framework import serializers

from .models import ServiceInquiry


class ServiceInquiryCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ServiceInquiry
        fields = ("service_type", "name", "email", "phone", "message")


class ServiceInquirySerializer(serializers.ModelSerializer):
    service_type_label = serializers.CharField(
        source="get_service_type_display",
        read_only=True,
    )

    class Meta:
        model = ServiceInquiry
        fields = (
            "id",
            "service_type",
            "service_type_label",
            "name",
            "email",
            "phone",
            "message",
            "created_at",
        )
        read_only_fields = fields

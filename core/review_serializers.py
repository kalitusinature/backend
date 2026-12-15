from rest_framework import serializers

from .models import CustomerReview
from .staff_api_serializers import ImageFileField


class CustomerReviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerReview
        fields = (
            "id",
            "reviewer_name",
            "reviewer_photo_url",
            "rating",
            "comment",
            "created_at",
        )
        read_only_fields = fields


class PublicRecentReviewSerializer(serializers.ModelSerializer):
    target_name = serializers.SerializerMethodField()
    target_type = serializers.SerializerMethodField()
    target_image_url = serializers.SerializerMethodField()

    class Meta:
        model = CustomerReview
        fields = (
            "id",
            "reviewer_name",
            "rating",
            "comment",
            "created_at",
            "target_name",
            "target_type",
            "target_image_url",
            "reviewer_photo_url",
        )
        read_only_fields = fields

    def get_target_name(self, review):
        return review.lodge.name if review.lodge_id else review.product.name

    def get_target_type(self, review):
        return "cottage" if review.lodge_id else "food"

    def get_target_image_url(self, review):
        return review.lodge.image_url if review.lodge_id else review.product.image_url


class ReviewAccessSubmitSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=1024)
    rating = serializers.IntegerField(min_value=1, max_value=5)
    comment = serializers.CharField(max_length=2000, trim_whitespace=True)
    image_file = ImageFileField(required=False, write_only=True)
    photo_consent = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        if attrs.get("image_file") and not attrs.get("photo_consent"):
            raise serializers.ValidationError(
                {"photo_consent": "Consent is required to display your photo publicly."}
            )
        return attrs

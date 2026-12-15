from rest_framework import serializers

from .models import CustomerReview


class CustomerReviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerReview
        fields = ("id", "reviewer_name", "rating", "comment", "created_at")
        read_only_fields = fields


class PublicRecentReviewSerializer(serializers.ModelSerializer):
    target_name = serializers.SerializerMethodField()
    target_type = serializers.SerializerMethodField()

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
        )
        read_only_fields = fields

    def get_target_name(self, review):
        return review.lodge.name if review.lodge_id else review.product.name

    def get_target_type(self, review):
        return "cottage" if review.lodge_id else "food"


class ReviewAccessSubmitSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=1024)
    rating = serializers.IntegerField(min_value=1, max_value=5)
    comment = serializers.CharField(max_length=2000, trim_whitespace=True)

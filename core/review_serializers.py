from rest_framework import serializers

from .category_utils import farm_category_ids, visible_category_ids
from .models import CustomerReview, Product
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


class ReviewRequestCreateSerializer(serializers.Serializer):
    customer_id = serializers.IntegerField(
        min_value=1,
        required=False,
        allow_null=True,
    )
    customer_name = serializers.CharField(
        max_length=120,
        required=False,
        allow_blank=True,
        trim_whitespace=True,
    )
    email = serializers.EmailField(max_length=254, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=40, required=False, allow_blank=True)
    target_type = serializers.ChoiceField(
        choices=("accommodation", "food", "farm", "service"),
    )
    target_id = serializers.IntegerField(min_value=1)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs.get("customer_id") and not attrs.get("customer_name", "").strip():
            raise serializers.ValidationError(
                {"customer_name": "Enter a name or select an existing customer."}
            )
        return attrs


class PublicReviewSubmitSerializer(serializers.Serializer):
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())
    reviewer_name = serializers.CharField(max_length=120, trim_whitespace=True)
    email = serializers.EmailField(max_length=254, required=False, allow_blank=True)
    rating = serializers.IntegerField(min_value=1, max_value=5)
    comment = serializers.CharField(max_length=2000, trim_whitespace=True)
    submission_key = serializers.UUIDField()
    website = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        write_only=True,
    )

    def validate_product(self, product):
        farm_ids = farm_category_ids()
        public_category_ids = visible_category_ids().difference(farm_ids)
        if (
            not product.is_available
            or not product.is_menu_visible
            or product.category_id in farm_ids
            or product.categories.filter(pk__in=farm_ids).exists()
            or not product.categories.filter(pk__in=public_category_ids).exists()
        ):
            raise serializers.ValidationError(
                "Choose a product currently listed on the public menu."
            )
        return product

    def validate(self, attrs):
        if attrs.get("website"):
            raise serializers.ValidationError(
                {"website": "This submission could not be accepted."}
            )
        return attrs


class StaffCustomerReviewSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(
        source="product.name",
        read_only=True,
        allow_null=True,
    )
    lodge_name = serializers.CharField(
        source="lodge.name",
        read_only=True,
        allow_null=True,
    )

    class Meta:
        model = CustomerReview
        fields = (
            "id",
            "reviewer_name",
            "email",
            "product_id",
            "product_name",
            "lodge_id",
            "lodge_name",
            "rating",
            "comment",
            "status",
            "created_at",
        )
        read_only_fields = fields

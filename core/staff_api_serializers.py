import logging
import json
import uuid
from urllib.parse import urlsplit

import cloudinary
import cloudinary.uploader
from django.conf import settings
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum
from rest_framework import serializers
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import (
    Category,
    Lodge,
    LodgeBlockout,
    LodgeImage,
    LodgeReservation,
    Order,
    OrderItem,
    Payment,
    Product,
    ResortConfiguration,
    SalesDocument,
    SalesDocumentLine,
)
from .category_utils import (
    category_descendant_ids,
    category_product_counts,
    category_tree_metadata,
)
from .reservation_rules import BOOKED_RESERVATION_STATUSES, validate_lodge_stay

MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}
logger = logging.getLogger(__name__)
User = get_user_model()


def _category_tree_for_context(context):
    tree = context.get("_staff_category_tree")
    if tree is None:
        tree = category_tree_metadata()
        context["_staff_category_tree"] = tree
    return tree


def _verified_payment_total(target) -> int:
    prefetched = getattr(target, "_prefetched_objects_cache", {})
    if "payments" in prefetched:
        return sum(
            payment.amount_ugx
            for payment in prefetched["payments"]
            if payment.status == Payment.Status.VERIFIED
        )
    return (
        target.payments.filter(status=Payment.Status.VERIFIED).aggregate(
            total=Sum("amount_ugx")
        )["total"]
        or 0
    )


def _new_image_public_id(resource: str) -> str:
    return f"kalitusi/{resource}/{uuid.uuid4()}"


def _configure_cloudinary():
    credentials = (
        settings.CLOUDINARY_NAME,
        settings.CLOUDINARY_KEY,
        settings.CLOUDINARY_SECRET,
    )
    if not all(credentials):
        return False
    cloudinary.config(
        cloud_name=settings.CLOUDINARY_NAME,
        api_key=settings.CLOUDINARY_KEY,
        api_secret=settings.CLOUDINARY_SECRET,
        secure=True,
    )
    return True


class ImageFileField(serializers.FileField):
    def __init__(self, **kwargs):
        kwargs.setdefault("allow_empty_file", False)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        image = super().to_internal_value(data)
        if image.size > MAX_IMAGE_BYTES:
            raise serializers.ValidationError(
                "Images must be 10 MB or smaller."
            )
        if image.content_type not in IMAGE_CONTENT_TYPES:
            raise serializers.ValidationError("Upload a PNG, JPEG, or WebP image.")
        return image


def _upload_cloudinary_image(image, public_id):
    if not _configure_cloudinary():
        raise serializers.ValidationError(
            {
                "image_file": (
                    "Set CLOUDINARY_NAME, CLOUDINARY_KEY, and CLOUDINARY_SECRET "
                    "on the backend to enable uploads."
                )
            }
        )

    try:
        result = cloudinary.uploader.upload(
            image,
            public_id=public_id,
            overwrite=False,
            invalidate=True,
            resource_type="image",
        )
    except cloudinary.exceptions.Error as error:
        raise serializers.ValidationError(
            {"image_file": "Cloudinary could not store this image. Try again."}
        ) from error

    if not result.get("secure_url") or not result.get("public_id"):
        raise serializers.ValidationError(
            {"image_file": "Cloudinary returned an incomplete upload result."}
        )
    return result


def _delete_cloudinary_image(public_id):
    if not _configure_cloudinary():
        logger.error(
            "Could not delete Cloudinary image %s: credentials are not set.",
            public_id,
        )
        return

    try:
        result = cloudinary.uploader.destroy(
            public_id,
            invalidate=True,
            resource_type="image",
        )
    except cloudinary.exceptions.Error as error:
        logger.error(
            "Cloudinary image deletion failed for %s (%s).",
            public_id,
            type(error).__name__,
        )
        return

    if result.get("result") not in {"ok", "not found"}:
        logger.error(
            "Cloudinary did not delete image %s (result: %s).",
            public_id,
            result.get("result", "unknown"),
        )


class StaffLoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)


class StaffPasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class StaffPasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField(max_length=128)
    token = serializers.CharField(max_length=256)
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)


class StaffAccountSerializer(serializers.ModelSerializer):
    must_change_password = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "username",
            "email",
            "first_name",
            "last_name",
            "is_superuser",
            "must_change_password",
        )
        read_only_fields = ("username", "is_superuser", "must_change_password")

    def get_must_change_password(self, user):
        profile = getattr(user, "staff_profile", None)
        return bool(profile and profile.must_change_password)


class StaffUserSerializer(serializers.ModelSerializer):
    must_change_password = serializers.SerializerMethodField()
    roles = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "is_active",
            "is_superuser",
            "date_joined",
            "last_login",
            "must_change_password",
            "roles",
        )
        read_only_fields = fields

    def get_must_change_password(self, user):
        profile = getattr(user, "staff_profile", None)
        return bool(profile and profile.must_change_password)

    def get_roles(self, user):
        return list(user.groups.order_by("name").values_list("name", flat=True))


class StaffCreateSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    email = serializers.EmailField(required=False, allow_blank=True)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    roles = serializers.ListField(
        child=serializers.CharField(max_length=150), required=False, default=list
    )

    def validate_username(self, value):
        if User._default_manager.filter(username=value).exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return value

    def validate_roles(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Choose each role only once.")
        existing = set(Group.objects.filter(name__in=value).values_list("name", flat=True))
        missing = sorted(set(value) - existing)
        if missing:
            raise serializers.ValidationError(
                f"Unknown role(s): {', '.join(missing)}."
            )
        return value


class StaffCurrentPasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_current_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("The current password is incorrect.")
        return value


class StaffAccountPasswordSerializer(StaffCurrentPasswordSerializer):
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        user = self.context["request"].user
        if attrs["current_password"] == attrs["new_password"]:
            raise serializers.ValidationError(
                {"new_password": "Choose a password different from your current one."}
            )
        try:
            password_validation.validate_password(attrs["new_password"], user=user)
        except DjangoValidationError as error:
            raise serializers.ValidationError(
                {"new_password": error.messages}
            ) from error
        return attrs


class StaffStatusSerializer(serializers.Serializer):
    is_active = serializers.BooleanField(required=False)
    roles = serializers.ListField(
        child=serializers.CharField(max_length=150), required=False
    )

    def validate_roles(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Choose each role only once.")
        existing = set(Group.objects.filter(name__in=value).values_list("name", flat=True))
        missing = sorted(set(value) - existing)
        if missing:
            raise serializers.ValidationError(
                f"Unknown role(s): {', '.join(missing)}."
            )
        return value


class StaffRoleCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)

    def validate_name(self, value):
        value = value.strip()
        if Group.objects.filter(name__iexact=value).exists():
            raise serializers.ValidationError("A role with this name already exists.")
        return value


class ResortConfigurationSerializer(serializers.ModelSerializer):
    image_file = ImageFileField(required=False, write_only=True)
    remove_logo = serializers.BooleanField(required=False, write_only=True)

    class Meta:
        model = ResortConfiguration
        fields = (
            "business_name",
            "trading_name",
            "business_logo_url",
            "business_address",
            "district",
            "city",
            "country",
            "business_phone",
            "business_email",
            "website",
            "registration_number",
            "tax_identification_number",
            "business_description",
            "authorized_representative",
            "default_currency",
            "date_format",
            "time_format",
            "time_zone",
            "financial_year_start_month",
            "number_locale",
            "image_file",
            "remove_logo",
            "updated_at",
        )
        read_only_fields = ("business_logo_url", "updated_at")

    def validate_business_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("Business name cannot be blank.")
        return value.strip()

    def validate_default_currency(self, value):
        if value != "UGX":
            raise serializers.ValidationError(
                "Only UGX is supported until multi-currency conversion is available."
            )
        return value

    def validate_number_locale(self, value):
        if value not in {"en-UG", "en-US"}:
            raise serializers.ValidationError("Choose a supported number locale.")
        return value

    def validate_time_zone(self, value):
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise serializers.ValidationError("Choose a valid time zone.") from error
        return value

    def validate(self, attrs):
        if attrs.get("image_file") and attrs.get("remove_logo"):
            raise serializers.ValidationError(
                {"remove_logo": "Upload a logo or remove the current logo, not both."}
            )
        return attrs


class StaffCategorySerializer(serializers.ModelSerializer):
    parent = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.all(),
        allow_null=True,
        required=False,
    )
    is_active = serializers.BooleanField(source="is_visible", required=False)
    path = serializers.SerializerMethodField()
    item_count = serializers.SerializerMethodField()
    total_item_count = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "parent",
            "path",
            "image_url",
            "icon",
            "sort_order",
            "is_visible",
            "is_active",
            "item_count",
            "total_item_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "path",
            "item_count",
            "total_item_count",
            "created_at",
            "updated_at",
        )
        extra_kwargs = {
            "slug": {"required": False, "allow_blank": True},
        }

    def get_item_count(self, category):
        count = getattr(category, "item_count", None)
        return count if count is not None else category.menu_items.count()

    def get_path(self, category):
        paths = _category_tree_for_context(self.context)["paths"]
        return paths.get(category.pk, f"/{category.slug}")

    def get_total_item_count(self, category):
        counts = self.context.get("_staff_category_product_counts")
        if counts is None:
            tree = _category_tree_for_context(self.context)
            counts = category_product_counts(tree["parent_by_id"])
            self.context["_staff_category_product_counts"] = counts
        return counts.get(category.pk, 0)

    def validate_slug(self, value):
        if value and Category.objects.filter(slug=value).exclude(
            pk=getattr(self.instance, "pk", None)
        ).exists():
            raise serializers.ValidationError("This URL slug is already in use.")
        return value

    def validate(self, attrs):
        parent = attrs.get(
            "parent",
            self.instance.parent if self.instance is not None else None,
        )
        if parent and self.instance:
            current_id = parent.pk
            visited = set()
            while current_id is not None:
                if current_id == self.instance.pk:
                    raise serializers.ValidationError(
                        {"parent": "A category cannot be moved under itself or its descendants."}
                    )
                if current_id in visited:
                    raise serializers.ValidationError(
                        {"parent": "The category hierarchy is invalid."}
                    )
                visited.add(current_id)
                current_id = Category.objects.filter(
                    pk=current_id
                ).values_list("parent_id", flat=True).first()
        return attrs


class CategoryIdsField(serializers.Field):
    default_error_messages = {
        "invalid": "Provide a list of category identifiers.",
        "empty": "Assign the menu item to at least one category.",
        "duplicate": "A category can only be selected once.",
        "missing": "One or more selected categories do not exist.",
    }

    def to_internal_value(self, data):
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as error:
                raise serializers.ValidationError(self.error_messages["invalid"]) from error
        if not isinstance(data, (list, tuple)):
            raise serializers.ValidationError(self.error_messages["invalid"])
        if not data:
            raise serializers.ValidationError(self.error_messages["empty"])
        try:
            ids = [int(value) for value in data]
        except (TypeError, ValueError) as error:
            raise serializers.ValidationError(self.error_messages["invalid"]) from error
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError(self.error_messages["duplicate"])
        categories = {
            category.pk: category
            for category in Category.objects.filter(pk__in=ids)
        }
        if len(categories) != len(ids):
            raise serializers.ValidationError(self.error_messages["missing"])
        return [categories[category_id] for category_id in ids]

    def to_representation(self, value):
        return [category.pk for category in value.all()]


class LodgeImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = LodgeImage
        fields = ("id", "image_url", "sort_order")
        read_only_fields = fields


class StaffLodgeSerializer(serializers.ModelSerializer):
    image_file = ImageFileField(required=False, write_only=True)
    image_files = serializers.ListField(
        child=ImageFileField(), required=False, allow_empty=True, write_only=True
    )
    remove_image_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=True,
        write_only=True,
    )
    images = LodgeImageSerializer(many=True, read_only=True)
    checkin_weekdays = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=6),
        required=False,
        allow_empty=True,
    )

    class Meta:
        model = Lodge
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "capacity",
            "min_nights",
            "max_nights",
            "min_advance_days",
            "max_advance_days",
            "checkin_weekdays",
            "image_url",
            "image_file",
            "image_files",
            "remove_image_ids",
            "images",
            "is_active",
        )
        read_only_fields = ("id", "slug", "images")

    def validate(self, attrs):
        instance = self.instance
        min_nights = attrs.get("min_nights", instance.min_nights if instance else 1)
        max_nights = attrs.get("max_nights", instance.max_nights if instance else 30)
        min_advance = attrs.get(
            "min_advance_days", instance.min_advance_days if instance else 0
        )
        max_advance = attrs.get(
            "max_advance_days", instance.max_advance_days if instance else 365
        )
        weekdays = attrs.get(
            "checkin_weekdays", instance.checkin_weekdays if instance else []
        )
        errors = {}
        if max_nights < min_nights:
            errors["max_nights"] = "Maximum stay must be at least the minimum stay."
        if max_advance < min_advance:
            errors["max_advance_days"] = (
                "Maximum booking notice must be at least the minimum notice."
            )
        if len(weekdays) != len(set(weekdays)):
            errors["checkin_weekdays"] = "Each check-in weekday may only be selected once."
        remove_ids = attrs.get("remove_image_ids") or []
        if remove_ids and len(remove_ids) != len(set(remove_ids)):
            errors["remove_image_ids"] = "Duplicate image IDs are not allowed."
        if instance and remove_ids:
            valid_ids = set(instance.images.values_list("id", flat=True))
            invalid = [image_id for image_id in remove_ids if image_id not in valid_ids]
            if invalid:
                errors["remove_image_ids"] = "One or more images do not belong to this lodge."
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def _extract_uploads(self, validated_data):
        uploads = []
        single = validated_data.pop("image_file", None)
        if single:
            uploads.append(single)
        uploads.extend(validated_data.pop("image_files", None) or [])
        return uploads

    def _create_uploaded_images(self, lodge, uploads):
        if not uploads:
            return
        existing_max = (
            lodge.images.order_by("-sort_order", "-id")
            .values_list("sort_order", flat=True)
            .first()
        )
        next_order = (existing_max or 0) + 1
        for index, image_file in enumerate(uploads):
            result = _upload_cloudinary_image(
                image_file, _new_image_public_id("lodges")
            )
            LodgeImage.objects.create(
                lodge=lodge,
                image_url=result["secure_url"],
                image_public_id=result.get("public_id", ""),
                sort_order=next_order + index,
            )

    def _remove_images(self, lodge, remove_ids):
        if not remove_ids:
            return
        images = list(lodge.images.filter(id__in=remove_ids))
        lodge.images.filter(id__in=[image.id for image in images]).delete()
        for image in images:
            if image.image_public_id:
                public_id = image.image_public_id
                transaction.on_commit(lambda public_id=public_id: _delete_cloudinary_image(public_id))

    @transaction.atomic
    def create(self, validated_data):
        uploads = self._extract_uploads(validated_data)
        validated_data.pop("remove_image_ids", None)
        lodge = super().create(validated_data)
        self._create_uploaded_images(lodge, uploads)
        lodge.sync_cover_image()
        return lodge

    @transaction.atomic
    def update(self, instance, validated_data):
        uploads = self._extract_uploads(validated_data)
        remove_ids = validated_data.pop("remove_image_ids", None) or []
        old_public_id = instance.image_public_id

        # Ignore direct cover URL edits when managed image records are involved.
        if uploads or remove_ids or instance.images.exists():
            validated_data.pop("image_url", None)

        image_url_changed = (
            "image_url" in validated_data
            and validated_data["image_url"] != instance.image_url
        )
        if image_url_changed and old_public_id:
            validated_data["image_public_id"] = ""

        lodge = super().update(instance, validated_data)

        if remove_ids:
            self._remove_images(lodge, remove_ids)
        if uploads:
            self._create_uploaded_images(lodge, uploads)
        if uploads or remove_ids or lodge.images.exists():
            lodge.sync_cover_image()

        if image_url_changed and old_public_id and not lodge.images.exists():
            transaction.on_commit(lambda: _delete_cloudinary_image(old_public_id))
        return lodge


class StaffLodgeBlockoutSerializer(serializers.ModelSerializer):
    lodge_name = serializers.CharField(source="lodge.name", read_only=True)

    class Meta:
        model = LodgeBlockout
        fields = (
            "id",
            "lodge",
            "lodge_name",
            "start_date",
            "end_date",
            "reason",
            "created_at",
        )
        read_only_fields = ("id", "lodge_name", "created_at")

    def validate(self, attrs):
        instance = self.instance
        lodge = attrs.get("lodge", instance.lodge if instance else None)
        start_date = attrs.get(
            "start_date", instance.start_date if instance else None
        )
        end_date = attrs.get("end_date", instance.end_date if instance else None)
        errors = {}
        if start_date and end_date and end_date <= start_date:
            errors["end_date"] = "End date must be after start date."
        if lodge and start_date and end_date and end_date > start_date:
            occupied = LodgeReservation.objects.filter(
                lodge=lodge,
                status__in=BOOKED_RESERVATION_STATUSES,
                check_in__lt=end_date,
                check_out__gt=start_date,
            ).exists()
            if occupied:
                errors["start_date"] = (
                    "This period overlaps an active reservation. Resolve it first."
                )
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class StaffProductSerializer(serializers.ModelSerializer):
    category_id = serializers.PrimaryKeyRelatedField(
        source="category", queryset=Category.objects.all(), required=False
    )
    category_name = serializers.CharField(source="category.name", read_only=True)
    category_ids = CategoryIdsField(source="categories", required=False)
    categories = serializers.SerializerMethodField()
    image_file = ImageFileField(required=False, write_only=True)

    class Meta:
        model = Product
        fields = (
            "id",
            "name",
            "slug",
            "sku",
            "barcode",
            "category_id",
            "category_name",
            "category_ids",
            "categories",
            "description",
            "price_ugx",
            "purchase_cost_ugx",
            "product_type",
            "unit_of_measure",
            "track_stock",
            "allow_sales",
            "allow_purchase",
            "recipe_enabled",
            "batch_tracking",
            "expiry_tracking",
            "minimum_stock_level",
            "preferred_supplier",
            "default_purchase_unit",
            "default_consumption_unit",
            "default_selling_unit",
            "stock_deduction_stage",
            "image_url",
            "image_file",
            "is_available",
            "is_menu_visible",
            "is_featured",
            "sort_order",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "slug", "category_name", "created_at", "updated_at")

    def get_categories(self, product):
        categories = product.categories.all()
        category_paths = _category_tree_for_context(self.context)["paths"]
        return [
            {
                "id": category.pk,
                "name": category.name,
                "slug": category.slug,
                "path": category_paths.get(category.pk, f"/{category.slug}"),
                "parent": category.parent_id,
                "is_visible": category.is_visible,
                "sort_order": category.sort_order,
            }
            for category in categories
        ]

    def validate(self, attrs):
        categories = attrs.get("categories")
        category = attrs.get("category")
        if categories:
            if category and category not in categories:
                raise serializers.ValidationError(
                    {"category_id": "The primary category must also be selected."}
                )
            if category is None:
                attrs["category"] = categories[0]
        elif category is None and self.instance is None:
            raise serializers.ValidationError(
                {"category_ids": "Assign the menu item to at least one category."}
            )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        image_file = validated_data.pop("image_file", None)
        categories = validated_data.pop("categories", None)
        product = super().create(validated_data)
        product.categories.set(categories or [product.category])
        if image_file:
            result = _upload_cloudinary_image(
                image_file, _new_image_public_id("products")
            )
            product.image_url = result["secure_url"]
            product.image_public_id = result["public_id"]
            product.save(
                update_fields=("image_url", "image_public_id", "updated_at")
            )
        return product

    @transaction.atomic
    def update(self, instance, validated_data):
        image_file = validated_data.pop("image_file", None)
        categories = validated_data.pop("categories", None)
        if categories is None and "category" in validated_data:
            categories = [validated_data["category"]]
        old_public_id = instance.image_public_id

        if image_file:
            product = super().update(instance, validated_data)
            if categories is not None:
                product.categories.set(categories)
            result = _upload_cloudinary_image(
                image_file, _new_image_public_id("products")
            )
            product.image_url = result["secure_url"]
            product.image_public_id = result["public_id"]
            product.save(
                update_fields=("image_url", "image_public_id", "updated_at")
            )
            if old_public_id and old_public_id != product.image_public_id:
                transaction.on_commit(
                    lambda: _delete_cloudinary_image(old_public_id)
                )
            return product

        image_url_changed = (
            "image_url" in validated_data
            and validated_data["image_url"] != instance.image_url
        )
        if image_url_changed and old_public_id:
            validated_data["image_public_id"] = ""

        product = super().update(instance, validated_data)
        if categories is not None:
            product.categories.set(categories)
        if image_url_changed and old_public_id:
            transaction.on_commit(lambda: _delete_cloudinary_image(old_public_id))
        return product


class StaffOrderItemSerializer(serializers.ModelSerializer):
    product_image_url = serializers.CharField(
        source="product.image_url",
        read_only=True,
        default="",
    )

    class Meta:
        model = OrderItem
        fields = (
            "id",
            "product_name",
            "product_image_url",
            "unit_price_ugx",
            "quantity",
            "line_total_ugx",
        )


class StaffSalesDocumentLineInputSerializer(serializers.Serializer):
    description = serializers.CharField(max_length=160)
    quantity = serializers.IntegerField(min_value=1, max_value=999)
    unit_cost_ugx = serializers.IntegerField(min_value=0, max_value=2_147_483_647)
    charge_mode = serializers.ChoiceField(
        choices=SalesDocumentLine.ChargeMode.choices,
        required=False,
        default=SalesDocumentLine.ChargeMode.QUANTITY,
    )
    product_id = serializers.PrimaryKeyRelatedField(
        source="product",
        queryset=Product.objects.all(),
        required=False,
        allow_null=True,
    )


class StaffSalesDocumentCreateSerializer(serializers.Serializer):
    document_type = serializers.ChoiceField(choices=SalesDocument.DocumentType.choices)
    customer_name = serializers.CharField(
        max_length=120, required=False, allow_blank=True, default=""
    )
    company_name = serializers.CharField(
        max_length=160, required=False, allow_blank=True, default=""
    )
    customer_email = serializers.EmailField(required=False, allow_blank=True, default="")
    customer_phone = serializers.CharField(
        max_length=40, required=False, allow_blank=True, default=""
    )
    service = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    location = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    document_date = serializers.DateField()
    due_date = serializers.DateField(required=False, allow_null=True)
    start_date = serializers.DateField(required=False, allow_null=True)
    end_date = serializers.DateField(required=False, allow_null=True)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    booking_details = serializers.JSONField(required=False, default=dict)
    payment_method = serializers.ChoiceField(choices=Payment.Method.choices)
    amount_paid_ugx = serializers.IntegerField(
        min_value=0, max_value=2_147_483_647, required=False, default=0
    )
    lodge_id = serializers.PrimaryKeyRelatedField(
        source="lodge",
        queryset=Lodge.objects.all(),
        required=False,
        allow_null=True,
    )
    reservation_id = serializers.PrimaryKeyRelatedField(
        source="reservation",
        queryset=LodgeReservation.objects.select_related("lodge").all(),
        required=False,
        allow_null=True,
    )
    items = StaffSalesDocumentLineInputSerializer(
        many=True,
        required=False,
        allow_empty=True,
        default=list,
    )

    def validate(self, attrs):
        category = self.context["category"]
        reservation = attrs.get("reservation")
        lodge = attrs.get("lodge")
        start_date = attrs.get("start_date")
        end_date = attrs.get("end_date")
        errors = {}

        if category == SalesDocument.Category.MENU:
            if reservation or lodge or start_date or end_date:
                errors["category"] = "Menu documents cannot include cottage booking details."
            if any(item.get("product") and not item["product"].is_available for item in attrs["items"]):
                errors["items"] = "Unavailable menu products cannot be added to a new document."
        elif category == SalesDocument.Category.OTHERS:
            if reservation or lodge:
                errors["category"] = "Others documents cannot include cottage or reservation records."
            booking_details = attrs.get("booking_details", {})
            if booking_details is None:
                booking_details = {}
                attrs["booking_details"] = booking_details
            if not isinstance(booking_details, dict):
                errors["booking_details"] = "Booking details must be an object."
                booking_details = {}
                attrs["booking_details"] = booking_details
            for field, booking_key in (
                ("start_date", "arrival_date"),
                ("end_date", "departure_date"),
            ):
                if attrs.get(field) or not booking_details.get(booking_key):
                    continue
                try:
                    attrs[field] = serializers.DateField().run_validation(
                        booking_details[booking_key]
                    )
                except serializers.ValidationError:
                    errors[field] = "Enter a valid booking date."
            start_date = attrs.get("start_date")
            end_date = attrs.get("end_date")
            if not start_date or not end_date:
                if not start_date:
                    errors["start_date"] = "Arrival date is required."
                if not end_date:
                    errors["end_date"] = "Departure date is required."
            elif start_date and end_date and end_date <= start_date:
                errors["end_date"] = "Departure must be after arrival."
            booking_details = attrs.get("booking_details", {})
            staff_id = booking_details.get("responsible_person_id")
            if staff_id not in (None, ""):
                try:
                    staff_id = serializers.IntegerField(min_value=1).run_validation(
                        staff_id
                    )
                except serializers.ValidationError:
                    errors["booking_details"] = (
                        "Choose an active staff member as the responsible person."
                    )
                else:
                    staff_member = User._default_manager.filter(
                        pk=staff_id,
                        is_staff=True,
                        is_active=True,
                    ).first()
                    if not staff_member:
                        errors["booking_details"] = (
                            "Choose an active staff member as the responsible person."
                        )
                    else:
                        booking_details["responsible_person_id"] = staff_member.pk
                        booking_details["responsible_person_name"] = (
                            staff_member.get_full_name().strip()
                            or staff_member.get_username()
                        )
            else:
                booking_details.pop("responsible_person_name", None)
            payment_reference = booking_details.get("payment_reference", "")
            if not isinstance(payment_reference, str) or len(payment_reference) > 100:
                errors["booking_details"] = (
                    "Payment reference must be 100 characters or fewer."
                )
            payment_date = booking_details.get("payment_received_date")
            if payment_date not in (None, ""):
                try:
                    booking_details["payment_received_date"] = (
                        serializers.DateField().run_validation(payment_date).isoformat()
                    )
                except serializers.ValidationError:
                    errors["booking_details"] = "Enter a valid payment received date."
            vehicles = booking_details.get("vehicles", [])
            if not isinstance(vehicles, list):
                legacy_vehicle_count = vehicles
                legacy_tent_count = booking_details.get("rooftop_tents", "")
                if (
                    legacy_vehicle_count not in (None, "")
                    and (
                        isinstance(legacy_vehicle_count, bool)
                        or not str(legacy_vehicle_count).isdecimal()
                        or int(legacy_vehicle_count) > 20
                    )
                ):
                    errors["booking_details"] = (
                        "Enter a whole vehicle count from 0 to 20."
                    )
                if (
                    legacy_tent_count not in (None, "")
                    and (
                        isinstance(legacy_tent_count, bool)
                        or not str(legacy_tent_count).isdecimal()
                        or int(legacy_tent_count) > 99
                    )
                ):
                    errors["booking_details"] = (
                        "Enter a whole rooftop-tent count from 0 to 99."
                    )
            elif len(vehicles) > 20 or any(
                not isinstance(vehicle, dict) for vehicle in vehicles
            ):
                errors["booking_details"] = "Enter up to 20 valid vehicle records."
            else:
                for vehicle in vehicles:
                    registration = vehicle.get("registration_number", "")
                    if not isinstance(registration, str) or len(registration) > 40:
                        errors["booking_details"] = (
                            "Vehicle registration or identifier must be 40 characters or fewer."
                        )
                        break
                    if not isinstance(vehicle.get("has_rooftop_tent", False), bool):
                        errors["booking_details"] = (
                            "Select Yes or No for each vehicle's rooftop tent."
                        )
                        break
                    tent_count = vehicle.get("rooftop_tents", 0)
                    if (
                        not isinstance(tent_count, int)
                        or isinstance(tent_count, bool)
                        or tent_count < 0
                        or tent_count > 99
                        or (
                            vehicle.get("has_rooftop_tent", False)
                            and tent_count < 1
                        )
                        or (
                            not vehicle.get("has_rooftop_tent", False)
                            and tent_count != 0
                        )
                    ):
                        errors["booking_details"] = (
                            "Rooftop tent counts must be between 0 and 99."
                        )
                        break
            if start_date and end_date and end_date > start_date:
                booking_nights = (end_date - start_date).days
                if any(
                    item["charge_mode"] == SalesDocumentLine.ChargeMode.ONE_TIME
                    and item["quantity"] != 1
                    for item in attrs["items"]
                ):
                    errors["items"] = "One-time charges must have a quantity of one."
                if any(
                    item["charge_mode"] == SalesDocumentLine.ChargeMode.DAYS_NIGHTS
                    and item["quantity"] != booking_nights
                    for item in attrs["items"]
                ):
                    errors["items"] = (
                        "Days/Nights quantities must match the booking dates."
                    )
        else:
            if reservation:
                if lodge and lodge.pk != reservation.lodge_id:
                    errors["lodge_id"] = "The selected cottage does not match the reservation."
                attrs["lodge"] = reservation.lodge
                attrs["customer_name"] = reservation.guest_name
                attrs["customer_email"] = attrs.get("customer_email") or reservation.email
                attrs["customer_phone"] = reservation.phone
                attrs["service"] = reservation.lodge.name
                attrs["document_date"] = reservation.check_in
                attrs["start_date"] = reservation.check_in
                attrs["end_date"] = reservation.check_out
            elif not lodge or not start_date or not end_date:
                errors["reservation_id"] = (
                    "Choose a reservation or provide a cottage, check-in, and check-out date."
                )
            elif end_date <= start_date:
                errors["end_date"] = "Check-out must be after check-in."

        total = sum(
            item["quantity"] * item["unit_cost_ugx"] for item in attrs["items"]
        )
        if total > 2_147_483_647:
            errors["items"] = "The document total is too large."
        if attrs["amount_paid_ugx"] > total:
            errors["amount_paid_ugx"] = "Amount paid cannot exceed the document total."
        if (
            attrs["document_type"] == SalesDocument.DocumentType.RECEIPT
            and attrs["amount_paid_ugx"] < 1
        ):
            errors["amount_paid_ugx"] = "A receipt requires an amount paid greater than zero."
        if (
            attrs["document_type"] == SalesDocument.DocumentType.RECEIPT
            and not attrs["items"]
        ):
            errors["items"] = "A receipt requires at least one line item."
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def create(self, validated_data):
        items = validated_data.pop("items")
        total = sum(
            item["quantity"] * item["unit_cost_ugx"] for item in items
        )
        document = SalesDocument.objects.create(
            **validated_data,
            category=self.context["category"],
            total_ugx=total,
            created_by=self.context["request"].user,
        )
        SalesDocumentLine.objects.bulk_create(
            [
                SalesDocumentLine(
                    document=document,
                    product=item.get("product"),
                    description=item["description"],
                    quantity=item["quantity"],
                    unit_cost_ugx=item["unit_cost_ugx"],
                    charge_mode=item["charge_mode"],
                    line_total_ugx=item["quantity"] * item["unit_cost_ugx"],
                )
                for item in items
            ]
        )
        if document.amount_paid_ugx:
            from purchasing.models import CashFinanceTransaction
            from purchasing.services import (
                cash_finance_account_for_payment_method,
                record_cash_finance_transaction,
            )

            cash_account = cash_finance_account_for_payment_method(
                document.payment_method
            )
            record_cash_finance_transaction(
                account=cash_account,
                transaction_type=CashFinanceTransaction.TransactionType.RECEIPT,
                idempotency_key=f"sales-document:{document.pk}",
                transaction_date=(
                    serializers.DateField().run_validation(
                        document.booking_details.get("payment_received_date")
                    )
                    if document.booking_details.get("payment_received_date")
                    else document.document_date
                ),
                description=(
                    f"Receipt recorded for sales document {document.pk}"
                    + (
                        f" · Ref {document.booking_details['payment_reference']}"
                        if document.booking_details.get("payment_reference")
                        else ""
                    )
                ),
                amount=document.amount_paid_ugx,
                actor=self.context["request"].user,
                related_party=document.customer_name,
            )
        return document


class StaffSalesDocumentLineSerializer(serializers.ModelSerializer):
    product_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = SalesDocumentLine
        fields = (
            "id",
            "product_id",
            "description",
            "quantity",
            "charge_mode",
            "unit_cost_ugx",
            "line_total_ugx",
        )


class StaffSalesDocumentSerializer(serializers.ModelSerializer):
    items = StaffSalesDocumentLineSerializer(many=True, read_only=True)
    lodge_name = serializers.CharField(source="lodge.name", read_only=True, default="")
    reservation_reference = serializers.CharField(
        source="reservation.reference", read_only=True, default=""
    )
    balance_ugx = serializers.SerializerMethodField()
    invoice_email_status = serializers.SerializerMethodField()

    class Meta:
        model = SalesDocument
        fields = (
            "id",
            "number",
            "category",
            "document_type",
            "customer_name",
            "company_name",
            "customer_email",
            "customer_phone",
            "service",
            "location",
            "document_date",
            "due_date",
            "start_date",
            "end_date",
            "note",
            "booking_details",
            "payment_method",
            "amount_paid_ugx",
            "total_ugx",
            "balance_ugx",
            "lodge",
            "lodge_name",
            "reservation",
            "reservation_reference",
            "created_at",
            "items",
            "invoice_email_status",
            "invoice_email_recipient",
            "invoice_email_last_attempt_at",
            "invoice_email_sent_at",
            "invoice_email_error",
        )
        read_only_fields = fields

    def get_balance_ugx(self, document):
        return max(document.total_ugx - document.amount_paid_ugx, 0)

    def get_invoice_email_status(self, document):
        if document.invoice_email_status == SalesDocument.InvoiceEmailStatus.SENDING:
            return SalesDocument.InvoiceEmailStatus.PENDING
        return document.invoice_email_status


class StaffOrderSerializer(serializers.ModelSerializer):
    items = StaffOrderItemSerializer(many=True, read_only=True)
    amount_paid_ugx = serializers.SerializerMethodField()
    balance_ugx = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = (
            "id",
            "number",
            "status",
            "order_type",
            "location",
            "guest_name",
            "phone",
            "email",
            "payment_method",
            "payment_status",
            "amount_paid_ugx",
            "balance_ugx",
            "note",
            "cancellation_reason",
            "total_ugx",
            "created_at",
            "items",
        )

    def get_amount_paid_ugx(self, order):
        amount_paid = _verified_payment_total(order)
        if (
            amount_paid == 0
            and order.payment_status == Order.PaymentStatus.PAID
        ):
            return order.total_ugx
        return amount_paid

    def get_balance_ugx(self, order):
        return max(order.total_ugx - self.get_amount_paid_ugx(order), 0)


class StaffOrderUpdateSerializer(serializers.ModelSerializer):
    cancellation_reason = serializers.CharField(
        required=False, allow_blank=True, max_length=1000
    )

    class Meta:
        model = Order
        fields = ("status", "cancellation_reason")

    def validate(self, attrs):
        order = self.instance
        if order is None:
            return attrs
        if order.order_type == Order.OrderType.EXTERNAL_BUSINESS:
            raise serializers.ValidationError(
                {"detail": "Use the External Business Orders workflow for this order."}
            )
        if "payment_status" in self.initial_data:
            raise serializers.ValidationError(
                {
                    "payment_status": (
                        "Record a verified payment through the payment receipts API."
                    )
                }
            )

        status_value = attrs.get("status", order.status)
        if (
            status_value == Order.Status.CANCELLED
            and order.status != Order.Status.CANCELLED
            and not attrs.get("cancellation_reason", order.cancellation_reason).strip()
        ):
            raise serializers.ValidationError(
                {"cancellation_reason": "A reason is required to cancel the order."}
            )
        allowed_transitions = {
            Order.Status.NEW: {Order.Status.ACCEPTED, Order.Status.CANCELLED},
            Order.Status.ACCEPTED: {
                Order.Status.PREPARING,
                Order.Status.CANCELLED,
            },
            Order.Status.PREPARING: {Order.Status.READY, Order.Status.CANCELLED},
            Order.Status.READY: {Order.Status.COMPLETED, Order.Status.CANCELLED},
            Order.Status.COMPLETED: set(),
            Order.Status.CANCELLED: set(),
        }
        if (
            status_value != order.status
            and status_value not in allowed_transitions.get(order.status, set())
        ):
            raise serializers.ValidationError(
                {"status": "This order cannot move to the requested status."}
            )

        return attrs


class StaffReservationSerializer(serializers.ModelSerializer):
    lodge_name = serializers.CharField(source="lodge.name", read_only=True)
    amount_paid_ugx = serializers.SerializerMethodField()
    balance_ugx = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()

    class Meta:
        model = LodgeReservation
        fields = (
            "id",
            "reference",
            "status",
            "lodge",
            "lodge_name",
            "guest_name",
            "email",
            "phone",
            "check_in",
            "check_out",
            "adults",
            "children",
            "total_due_ugx",
            "nightly_rate_ugx",
            "amount_paid_ugx",
            "balance_ugx",
            "payment_status",
            "note",
            "cancellation_reason",
            "occasion",
            "source",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_amount_paid_ugx(self, reservation):
        return _verified_payment_total(reservation)

    def get_balance_ugx(self, reservation):
        return max(
            reservation.total_due_ugx - self.get_amount_paid_ugx(reservation),
            0,
        )

    def get_payment_status(self, reservation):
        if reservation.total_due_ugx == 0:
            return Order.PaymentStatus.UNPAID
        if self.get_balance_ugx(reservation) == 0:
            return Order.PaymentStatus.PAID
        if self.get_amount_paid_ugx(reservation):
            return Order.PaymentStatus.PARTIAL
        return Order.PaymentStatus.UNPAID


class StaffReservationCreateSerializer(serializers.ModelSerializer):
    lodge = serializers.PrimaryKeyRelatedField(queryset=Lodge.objects.all())
    lodge_name = serializers.CharField(source="lodge.name", read_only=True)
    nightly_rate_ugx = serializers.IntegerField(
        min_value=1, max_value=2_147_483_647, required=False, allow_null=True
    )
    phone = serializers.RegexField(
        regex=r"^\+?[0-9][0-9\s().-]{5,38}[0-9]$", max_length=40
    )

    class Meta:
        model = LodgeReservation
        fields = (
            "id",
            "reference",
            "lodge",
            "lodge_name",
            "guest_name",
            "email",
            "phone",
            "check_in",
            "check_out",
            "adults",
            "children",
            "total_due_ugx",
            "nightly_rate_ugx",
            "note",
            "occasion",
            "source",
            "status",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "reference", "lodge_name", "created_at", "updated_at")
        extra_kwargs = {
            "email": {"required": False, "allow_blank": True},
            "adults": {"required": False},
            "children": {"required": False},
            "note": {"required": False},
            "occasion": {"required": False},
            "source": {"required": False, "default": LodgeReservation.Source.STAFF},
            "status": {"required": False, "default": LodgeReservation.Status.PENDING},
            "total_due_ugx": {"required": False, "default": 0},
            "nightly_rate_ugx": {"required": False, "allow_null": True},
        }

    def validate(self, attrs):
        status_value = attrs.get("status", LodgeReservation.Status.PENDING)
        nightly_rate = attrs.get("nightly_rate_ugx")
        if status_value == LodgeReservation.Status.CONFIRMED and not nightly_rate:
            raise serializers.ValidationError(
                {"nightly_rate_ugx": "Enter the cottage price per night to confirm this reservation."}
            )
        if nightly_rate is not None:
            nights = (attrs["check_out"] - attrs["check_in"]).days
            total_due = nightly_rate * nights
            if total_due > 2_147_483_647:
                raise serializers.ValidationError(
                    {"nightly_rate_ugx": "The calculated reservation total is too large."}
                )
            attrs["total_due_ugx"] = total_due
        validate_lodge_stay(
            lodge=attrs["lodge"],
            check_in=attrs["check_in"],
            check_out=attrs["check_out"],
            adults=attrs.get("adults", 1),
            children=attrs.get("children", 0),
            status=status_value,
        )
        return attrs


class StaffReservationUpdateSerializer(serializers.ModelSerializer):
    nightly_rate_ugx = serializers.IntegerField(
        min_value=1, max_value=2_147_483_647, required=False, allow_null=True
    )
    cancellation_reason = serializers.CharField(
        required=False, allow_blank=True, max_length=1000
    )
    lodge = serializers.PrimaryKeyRelatedField(
        queryset=Lodge.objects.all(), required=False
    )
    status = serializers.ChoiceField(
        choices=LodgeReservation.Status.choices, required=False
    )
    phone = serializers.RegexField(
        regex=r"^\+?[0-9][0-9\s().-]{5,38}[0-9]$", max_length=40, required=False
    )

    class Meta:
        model = LodgeReservation
        fields = (
            "id",
            "reference",
            "status",
            "lodge",
            "lodge_name",
            "guest_name",
            "email",
            "phone",
            "check_in",
            "check_out",
            "adults",
            "children",
            "total_due_ugx",
            "nightly_rate_ugx",
            "note",
            "cancellation_reason",
            "occasion",
            "source",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "reference",
            "lodge_name",
            "created_at",
            "updated_at",
        )

    lodge_name = serializers.CharField(source="lodge.name", read_only=True)

    def validate(self, attrs):
        reservation = self.instance
        if reservation is None:
            return attrs

        if (
            attrs.get("status", reservation.status)
            == LodgeReservation.Status.CANCELLED
            and reservation.status != LodgeReservation.Status.CANCELLED
            and not attrs.get(
                "cancellation_reason", reservation.cancellation_reason
            ).strip()
        ):
            raise serializers.ValidationError(
                {
                    "cancellation_reason": (
                        "A reason is required to cancel the reservation."
                    )
                }
            )

        lodge = attrs.get("lodge", reservation.lodge)
        check_in = attrs.get("check_in", reservation.check_in)
        check_out = attrs.get("check_out", reservation.check_out)
        adults = attrs.get("adults", reservation.adults)
        children = attrs.get("children", reservation.children)
        nightly_rate = attrs.get("nightly_rate_ugx", reservation.nightly_rate_ugx)
        next_status = attrs.get("status", reservation.status)
        if (
            next_status == LodgeReservation.Status.CONFIRMED
            and reservation.status != LodgeReservation.Status.CONFIRMED
            and nightly_rate is None
        ):
            raise serializers.ValidationError(
                {"nightly_rate_ugx": "Enter the cottage price per night to confirm this reservation."}
            )
        if nightly_rate is not None:
            total_due = nightly_rate * (check_out - check_in).days
            if total_due > 2_147_483_647:
                raise serializers.ValidationError(
                    {"nightly_rate_ugx": "The calculated reservation total is too large."}
                )
            attrs["nightly_rate_ugx"] = nightly_rate
            attrs["total_due_ugx"] = total_due
        else:
            total_due = attrs.get("total_due_ugx", reservation.total_due_ugx)
        if total_due < _verified_payment_total(reservation):
            raise serializers.ValidationError(
                {
                    "total_due_ugx": (
                        "The reservation total cannot be less than payments already received."
                    )
                }
            )

        validate_lodge_stay(
            lodge=lodge,
            check_in=check_in,
            check_out=check_out,
            adults=adults,
            children=children,
            status=attrs.get("status", reservation.status),
            exclude_reservation_id=reservation.pk,
        )
        return attrs


class StaffPaymentCreateSerializer(serializers.Serializer):
    order_id = serializers.IntegerField(min_value=1, required=False)
    reservation_id = serializers.IntegerField(min_value=1, required=False)
    amount_ugx = serializers.IntegerField(min_value=1)
    method = serializers.ChoiceField(choices=Payment.Method.choices)
    transaction_reference = serializers.CharField(
        max_length=120, allow_blank=False, trim_whitespace=True
    )

    def validate(self, attrs):
        if "status" in self.initial_data:
            raise serializers.ValidationError(
                {"status": "Payment verification is recorded by authenticated staff."}
            )
        if bool(attrs.get("order_id")) == bool(attrs.get("reservation_id")):
            raise serializers.ValidationError(
                "Provide exactly one order_id or reservation_id."
            )
        attrs["transaction_reference"] = attrs["transaction_reference"].strip()
        return attrs


class StaffPaymentReceiptSerializer(serializers.ModelSerializer):
    receipt_number = serializers.CharField(source="receipt.number", read_only=True)
    customer_name = serializers.SerializerMethodField()
    customer_email = serializers.SerializerMethodField()
    order_number = serializers.SerializerMethodField()
    reservation_reference = serializers.SerializerMethodField()
    method_label = serializers.CharField(source="get_method_display", read_only=True)
    total_due_ugx = serializers.IntegerField(
        source="receipt.total_due_ugx", read_only=True
    )
    paid_to_date_ugx = serializers.IntegerField(
        source="receipt.paid_to_date_ugx", read_only=True
    )
    balance_ugx = serializers.IntegerField(
        source="receipt.balance_ugx", read_only=True
    )
    payment_status = serializers.SerializerMethodField()

    class Meta:
        model = Payment
        fields = (
            "id",
            "receipt_number",
            "customer_name",
            "customer_email",
            "order_number",
            "reservation_reference",
            "method",
            "method_label",
            "transaction_reference",
            "amount_ugx",
            "total_due_ugx",
            "paid_to_date_ugx",
            "balance_ugx",
            "payment_status",
            "verified_at",
        )

    def get_customer_name(self, payment):
        if (
            payment.order_id
            and payment.order.order_type == Order.OrderType.EXTERNAL_BUSINESS
        ):
            return payment.order.business_name
        return (payment.order or payment.reservation).guest_name

    def get_customer_email(self, payment):
        return (payment.order or payment.reservation).email

    def get_order_number(self, payment):
        return payment.order.number if payment.order_id else None

    def get_reservation_reference(self, payment):
        return payment.reservation.reference if payment.reservation_id else None

    def get_payment_status(self, payment):
        return (
            Order.PaymentStatus.PAID
            if payment.receipt.balance_ugx == 0
            else Order.PaymentStatus.PARTIAL
        )


PUSH_ENDPOINT_SUFFIXES = (
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "push.apple.com",
    "notify.windows.com",
)


class PushEndpointField(serializers.URLField):
    def __init__(self, **kwargs):
        kwargs.setdefault("max_length", 2048)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        endpoint = super().to_internal_value(data)
        parsed = urlsplit(endpoint)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme != "https" or not any(
            hostname == suffix or hostname.endswith(f".{suffix}")
            for suffix in PUSH_ENDPOINT_SUFFIXES
        ):
            raise serializers.ValidationError(
                "Use a secure browser push-service endpoint."
            )
        return endpoint


class StaffPushSubscriptionSerializer(serializers.Serializer):
    endpoint = PushEndpointField()
    keys = serializers.DictField(child=serializers.CharField(max_length=255))

    def validate_keys(self, value):
        if not value.get("p256dh") or not value.get("auth"):
            raise serializers.ValidationError(
                "Both p256dh and auth subscription keys are required."
            )
        return value


class StaffPushSubscriptionDeleteSerializer(serializers.Serializer):
    endpoint = PushEndpointField()

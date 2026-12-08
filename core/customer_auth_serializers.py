from django.contrib.auth import get_user_model, password_validation
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers


User = get_user_model()


class CustomerSignupSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=40)
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_email(self, value):
        return value.strip().casefold()

    def validate(self, attrs):
        candidate = User(
            username=attrs["email"],
            email=attrs["email"],
        )
        try:
            password_validation.validate_password(attrs["password"], user=candidate)
        except DjangoValidationError as error:
            raise serializers.ValidationError(
                {"password": error.messages}
            ) from error
        return attrs


class CustomerLoginSerializer(serializers.Serializer):
    identifier = serializers.CharField(max_length=254)
    password = serializers.CharField(trim_whitespace=False, write_only=True)


class CustomerGoogleLoginSerializer(serializers.Serializer):
    credential = serializers.CharField(
        max_length=8192,
        trim_whitespace=False,
        write_only=True,
    )


class StaffLoginHandoffSerializer(serializers.Serializer):
    code = serializers.CharField(min_length=32, max_length=128, trim_whitespace=False)

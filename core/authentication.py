from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.authtoken.models import Token


STAFF_TOKEN_LIFETIME = timedelta(days=90)


class StaffTokenAuthentication(TokenAuthentication):
    def authenticate_credentials(self, key):
        user, token = super().authenticate_credentials(key)
        if token.created + STAFF_TOKEN_LIFETIME <= timezone.now():
            raise AuthenticationFailed("Your staff session has expired. Please sign in again.")
        return user, token


@transaction.atomic
def issue_staff_token(user):
    type(user)._default_manager.select_for_update().get(pk=user.pk)
    Token.objects.filter(user=user).delete()
    return Token.objects.create(user=user)

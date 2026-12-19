from rest_framework.permissions import BasePermission

from core.models import StaffProfile
from core.page_access import page_access_for_request, user_has_page_access

MANAGER = "Purchasing Manager"
PROCUREMENT = "Procurement Officer"
STOREKEEPER = "Storekeeper"
ACCOUNTANT = "Purchasing Accountant"

PURCHASING_ROLES = (MANAGER, PROCUREMENT, STOREKEEPER, ACCOUNTANT)
READ_ROLES = PURCHASING_ROLES


class PurchasingRolePermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not user.is_staff:
            return False
        if user.is_superuser:
            return True
        if StaffProfile.objects.filter(
            user=user, must_change_password=True
        ).exists():
            return False
        pages = page_access_for_request(request)
        if pages is not None:
            return user_has_page_access(user, pages)
        roles_by_method = getattr(view, "roles_by_method", {})
        allowed_roles = roles_by_method.get(
            request.method, getattr(view, "required_roles", READ_ROLES)
        )
        return user.groups.filter(name__in=allowed_roles).exists()


class PurchasingSuperuserPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_staff
            and user.is_superuser
        )

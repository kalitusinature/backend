from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .models import ResortConfiguration


class SystemTimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        time_zone = cache.get("system_settings.time_zone")
        if time_zone is None:
            time_zone = (
                ResortConfiguration.objects.filter(pk=1)
                .values_list("time_zone", flat=True)
                .first()
                or settings.TIME_ZONE
            )
            cache.set("system_settings.time_zone", time_zone, 300)
        with timezone.override(time_zone):
            return self.get_response(request)

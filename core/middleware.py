import logging

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from redis.exceptions import RedisError

from .models import ResortConfiguration


logger = logging.getLogger(__name__)


class SystemTimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            time_zone = cache.get("system_settings.time_zone")
        except (RedisError, ValueError):
            logger.exception(
                "Could not read the system time zone from the cache; "
                "using the configured default."
            )
            time_zone = settings.TIME_ZONE
        else:
            if time_zone is None:
                time_zone = (
                    ResortConfiguration.objects.filter(pk=1)
                    .values_list("time_zone", flat=True)
                    .first()
                    or settings.TIME_ZONE
                )
                try:
                    cache.set("system_settings.time_zone", time_zone, 300)
                except (RedisError, ValueError):
                    logger.exception(
                        "Could not cache the system time zone; "
                        "continuing with the resolved time zone."
                    )

        with timezone.override(time_zone):
            return self.get_response(request)

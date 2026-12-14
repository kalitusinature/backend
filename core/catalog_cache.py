import hashlib
import logging
from uuid import uuid4

from django.core.cache import cache


logger = logging.getLogger(__name__)
PRODUCT_CATALOG_CACHE_TTL_SECONDS = 120
PRODUCT_CATALOG_CACHE_VERSION_TTL_SECONDS = 3600
PRODUCT_CATALOG_CACHE_VERSION_KEY = "staff-product-catalog:version"


def product_catalog_cache_key(request, scope):
    try:
        version = cache.get(PRODUCT_CATALOG_CACHE_VERSION_KEY, "0")
    except Exception:
        logger.exception("Could not read the product catalog cache version.")
        return None

    identity = f"{scope}:{request.user.pk}:{request.get_full_path()}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"staff-product-catalog:{version}:{digest}"


def read_product_catalog_cache(key):
    if key is None:
        return None
    try:
        return cache.get(key)
    except Exception:
        logger.exception("Could not read cached product catalog data.")
        return None


def store_product_catalog_cache(key, value):
    if key is None:
        return
    try:
        cache.set(key, value, timeout=PRODUCT_CATALOG_CACHE_TTL_SECONDS)
    except Exception:
        logger.exception("Could not store product catalog data in cache.")


def invalidate_product_catalog_cache():
    try:
        cache.set(
            PRODUCT_CATALOG_CACHE_VERSION_KEY,
            uuid4().hex,
            timeout=PRODUCT_CATALOG_CACHE_VERSION_TTL_SECONDS,
        )
    except Exception:
        logger.exception("Could not invalidate cached product catalog data.")

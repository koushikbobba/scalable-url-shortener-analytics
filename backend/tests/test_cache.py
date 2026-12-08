import json
import pytest
from django.core.cache import cache
from apps.links.models import Link
from apps.links.services import LinkService


@pytest.mark.django_db
class TestCacheBehavior:
    def test_cache_aside_population_and_hit(self, test_user):
        link = Link.objects.create(
            user=test_user,
            short_code='cachetest1',
            original_url='https://example.com/cached'
        )

        cache_key = f"shortlink:{link.short_code}"
        cache.delete(cache_key)

        # 1. Cold lookup (Cache Miss -> DB Read -> Cache Population)
        dest_1 = LinkService.get_destination(link.short_code)
        assert dest_1 is not None
        assert dest_1['from_cache'] is False
        assert dest_1['original_url'] == 'https://example.com/cached'

        # 2. Hot lookup (Cache Hit)
        dest_2 = LinkService.get_destination(link.short_code)
        assert dest_2 is not None
        assert dest_2['from_cache'] is True

    def test_cache_invalidation_on_delete(self, test_user):
        link = Link.objects.create(
            user=test_user,
            short_code='cachetest2',
            original_url='https://example.com/cached2'
        )
        LinkService.set_link_cache(link)
        cache_key = f"shortlink:{link.short_code}"
        assert cache.get(cache_key) is not None

        # Invalidate
        LinkService.invalidate_link_cache(link.short_code)
        assert cache.get(cache_key) is None

    def test_cache_stampede_lock_wait_and_read(self, test_user, monkeypatch):
        link = Link.objects.create(
            user=test_user,
            short_code='stampede1',
            original_url='https://example.com/hot'
        )
        cache_key = f"shortlink:{link.short_code}"
        lock_key = f"lock:shortlink:{link.short_code}"
        cache.delete(cache_key)
        cache.delete(lock_key)

        # Simulate another worker currently holding the stampede lock
        cache.set(lock_key, "1", timeout=5)

        def fake_sleep(_):
            # While waiting, the lock holder populates the cache
            cache.set(cache_key, json.dumps({
                "id": str(link.id),
                "original_url": link.original_url,
                "is_active": True,
                "expires_at": None,
            }), timeout=60)

        monkeypatch.setattr("apps.links.services.time.sleep", fake_sleep)
        dest = LinkService.get_destination(link.short_code)
        assert dest is not None
        assert dest['from_cache'] is True
        assert dest['original_url'] == 'https://example.com/hot'
        cache.delete(lock_key)

    def test_negative_cache_penetration_guard(self):
        missing_code = 'nope9999'
        cache_key = f"shortlink:{missing_code}"
        cache.delete(cache_key)
        assert LinkService.get_destination(missing_code) is None
        cached_val = cache.get(cache_key)
        assert cached_val is not None
        assert json.loads(cached_val).get('not_found') is True

import pytest
import uuid
from datetime import timedelta
from django.utils import timezone
from apps.links.models import Link
from apps.analytics.models import ClickEvent, DailyLinkMetrics
from apps.analytics.services import AnalyticsIngestionService, AnalyticsQueryService



@pytest.mark.django_db
class TestAnalyticsEngine:
    def test_batch_ingestion_and_atomic_counter(self, test_user):
        link = Link.objects.create(
            user=test_user,
            short_code='analytics1',
            original_url='https://example.com'
        )

        now = timezone.now()
        raw_events = [
            {
                "link_id": str(link.id),
                "short_code": link.short_code,
                "timestamp": (now - timedelta(minutes=10)).isoformat(),
                "ip_hash": "hash_ip_1",
                "referrer": "https://google.com",
                "browser": "Chrome 120",
                "os": "Windows 11",
                "device_type": "Desktop",
                "country_code": "US",
                "city": "New York"
            },
            {
                "link_id": str(link.id),
                "short_code": link.short_code,
                "timestamp": (now - timedelta(minutes=5)).isoformat(),
                "ip_hash": "hash_ip_2",
                "referrer": "Direct",
                "browser": "Safari 17",
                "os": "iOS 17",
                "device_type": "Mobile",
                "country_code": "GB",
                "city": "London"
            },
            {
                "link_id": str(link.id),
                "short_code": link.short_code,
                "timestamp": now.isoformat(),
                "ip_hash": "hash_ip_1",  # Same visitor
                "referrer": "https://twitter.com",
                "browser": "Chrome 120",
                "os": "Windows 11",
                "device_type": "Desktop",
                "country_code": "US",
                "city": "New York"
            }
        ]


        count = AnalyticsIngestionService.process_batch(raw_events)
        assert count == 3

        link.refresh_from_db()
        assert link.click_count == 3
        assert ClickEvent.objects.filter(link=link).count() == 3

        # Test Analytics Query Service
        analytics = AnalyticsQueryService.get_link_analytics(link, time_range='7d')
        assert analytics['total_clicks'] == 3
        assert analytics['unique_visitors'] == 2  # hash_ip_1 and hash_ip_2
        assert len(analytics['top_countries']) > 0

    def test_24h_range_preserves_weekly_counts_and_health_metrics(self, auth_client, test_user):
        link = Link.objects.create(
            user=test_user,
            short_code='range24h',
            original_url='https://example.org',
            click_count=2
        )
        now = timezone.now()
        ClickEvent.objects.create(
            link=link,
            clicked_at=now - timedelta(days=3),
            ip_hash='old_visitor',
            country_code='IN',
            browser='Chrome',
            os='Windows',
            device_type='Desktop',
            referrer='Direct'
        )
        ClickEvent.objects.create(
            link=link,
            clicked_at=now - timedelta(hours=1),
            ip_hash='recent_visitor',
            country_code='US',
            browser='Firefox',
            os='Linux',
            device_type='Desktop',
            referrer='Direct'
        )

        analytics_24h = AnalyticsQueryService.get_link_analytics(link, time_range='24h')
        assert analytics_24h['total_clicks'] == 1
        assert analytics_24h['unique_visitors'] == 1
        assert analytics_24h['clicks_this_week'] == 2

        overview = auth_client.get('/api/analytics/overview/?range=7d')
        assert overview.status_code == 200
        assert overview.data['total_links'] >= 1
        assert overview.data['total_clicks'] >= 2

        ready_resp = auth_client.get('/health/ready/')
        assert ready_resp.status_code == 200
        assert ready_resp.json()['status'] == 'ready'

        metrics_resp = auth_client.get('/metrics')
        assert metrics_resp.status_code == 200

    def test_batch_ingestion_idempotency_with_event_id(self, test_user):
        link = Link.objects.create(
            user=test_user,
            short_code='idemp1',
            original_url='https://example.com'
        )
        now = timezone.now()
        evt_1 = str(uuid.uuid4())
        evt_2 = str(uuid.uuid4())
        batch = [
            {
                "event_id": evt_1,
                "link_id": str(link.id),
                "timestamp": now.isoformat(),
                "ip_hash": "v1",
            },
            {
                "event_id": evt_2,
                "link_id": str(link.id),
                "timestamp": now.isoformat(),
                "ip_hash": "v2",
            },
            {
                "event_id": evt_1,  # Intra-batch duplicate
                "link_id": str(link.id),
                "timestamp": now.isoformat(),
                "ip_hash": "v1",
            },
        ]

        first_count = AnalyticsIngestionService.process_batch(batch)
        assert first_count == 2
        link.refresh_from_db()
        assert link.click_count == 2
        assert ClickEvent.objects.filter(link=link).count() == 2

        # Replay exact same Kafka batch after simulated crash before offset commit
        replay_count = AnalyticsIngestionService.process_batch(batch)
        assert replay_count == 0
        link.refresh_from_db()
        assert link.click_count == 2
        assert ClickEvent.objects.filter(link=link).count() == 2

    def test_rollup_hybrid_time_series_uses_daily_metrics(self, test_user):
        link = Link.objects.create(
            user=test_user,
            short_code='rollup1',
            original_url='https://example.com',
            click_count=15
        )
        target_day = (timezone.now() - timedelta(days=2)).date()
        DailyLinkMetrics.objects.create(
            link=link,
            date=target_day,
            total_clicks=15,
            unique_visitors=9,
            top_countries={"IN": 15},
        )

        analytics = AnalyticsQueryService.get_link_analytics(link, time_range='7d')
        expected_label = target_day.strftime("%b %d")
        matching = [pt for pt in analytics['clicks_over_time'] if pt['timestamp'] == expected_label]
        assert len(matching) == 1
        assert matching[0]['clicks'] == 15
        assert matching[0]['unique_visitors'] == 9

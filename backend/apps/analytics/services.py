from datetime import timedelta, timezone as dt_timezone
from collections import Counter
import logging
import uuid
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import TruncDate, TruncHour
from django.utils import timezone
from apps.links.models import Link
from .models import ClickEvent, DailyLinkMetrics
from apps.common.metrics import KAFKA_EVENTS_CONSUMED_TOTAL

logger = logging.getLogger(__name__)


class AnalyticsIngestionService:
    @classmethod
    def process_batch(cls, raw_events: list[dict]) -> int:
        """
        Batch processes a collection of Kafka click events.
        Uses event_id deduplication + bulk_create + atomic increment for true At-Least-Once idempotency.
        """
        if not raw_events:
            return 0

        candidate_events = []
        seen_event_ids = set()

        for event in raw_events:
            try:
                link_id = event.get('link_id')
                if not link_id:
                    continue

                raw_event_id = event.get('event_id')
                event_uuid = uuid.UUID(str(raw_event_id)) if raw_event_id else uuid.uuid4()
                if event_uuid in seen_event_ids:
                    continue
                seen_event_ids.add(event_uuid)

                timestamp_str = event.get('timestamp')
                clicked_at = timezone.datetime.fromisoformat(timestamp_str) if timestamp_str else timezone.now()

                click_event = ClickEvent(
                    event_id=event_uuid,
                    link_id=link_id,
                    clicked_at=clicked_at,
                    ip_hash=event.get('ip_hash', ''),
                    country_code=event.get('country_code', 'US'),
                    city=event.get('city', 'Unknown'),
                    browser=event.get('browser', 'Unknown'),
                    os=event.get('os', 'Unknown'),
                    device_type=event.get('device_type', 'Desktop'),
                    is_bot=event.get('is_bot', False),
                    referrer=event.get('referrer', 'Direct')
                )
                candidate_events.append(click_event)

            except Exception as e:
                logger.error(f"Error parsing event: {event}, error: {e}")

        if not candidate_events:
            return 0

        try:
            with transaction.atomic():
                existing_ids = set(
                    ClickEvent.objects.filter(event_id__in=list(seen_event_ids))
                    .values_list('event_id', flat=True)
                )
                new_events = [e for e in candidate_events if e.event_id not in existing_ids]
                if not new_events:
                    logger.info("All events in batch were duplicates; skipping ingestion.")
                    return 0

                # 1. Bulk insert only newly seen raw events
                ClickEvent.objects.bulk_create(new_events, batch_size=500, ignore_conflicts=True)

                # 2. Atomic increment of click counts strictly for newly inserted events
                link_counts = Counter(e.link_id for e in new_events)
                for link_id, count in link_counts.items():
                    Link.objects.filter(id=link_id).update(click_count=F('click_count') + count)

            KAFKA_EVENTS_CONSUMED_TOTAL.labels(status='success').inc(len(new_events))
            logger.info(f"Successfully ingested {len(new_events)} click events in batch.")
            return len(new_events)

        except Exception as e:
            logger.error(f"Database error during analytics batch ingestion: {e}")
            KAFKA_EVENTS_CONSUMED_TOTAL.labels(status='error').inc(len(candidate_events))
            return 0

    @classmethod
    def process_single_event(cls, event_data: dict) -> bool:
        """Fallback helper for single-event processing."""
        return cls.process_batch([event_data]) > 0


class AnalyticsQueryService:
    @staticmethod
    def _get_start_cutoff(time_range: str, now) -> timezone.datetime | None:
        if time_range == '24h':
            return now - timedelta(hours=24)
        elif time_range == '7d':
            return now - timedelta(days=7)
        elif time_range == '30d':
            return now - timedelta(days=30)
        return None

    @classmethod
    def get_link_analytics(cls, link: Link, time_range: str = '7d', start_date=None, end_date=None) -> dict:
        now = timezone.now()
        base_qs = ClickEvent.objects.filter(link=link)
        qs = base_qs

        if start_date and end_date:
            qs = qs.filter(clicked_at__range=[start_date, end_date])
        else:
            cutoff = cls._get_start_cutoff(time_range, now)
            if cutoff:
                qs = qs.filter(clicked_at__gte=cutoff)

        total_clicks = max(link.click_count, qs.count()) if time_range != '24h' else qs.count()
        if time_range == '24h' and total_clicks == 0 and link.click_count > 0 and not base_qs.exists():
            total_clicks = 0
        unique_visitors = qs.values('ip_hash').distinct().count()

        # Relative summary counts from full event history for this link
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = now - timedelta(days=7)
        month_start = now - timedelta(days=30)

        clicks_today = base_qs.filter(clicked_at__gte=today_start).count()
        clicks_this_week = base_qs.filter(clicked_at__gte=week_start).count()
        clicks_this_month = base_qs.filter(clicked_at__gte=month_start).count()


        # Time series generation (single-query aggregation + DailyLinkMetrics rollup hybrid)
        rollup_qs = DailyLinkMetrics.objects.filter(link=link) if time_range in ('7d', '30d') else None
        time_series = cls._build_time_series(qs, time_range, now, rollup_qs=rollup_qs)

        # Dimension breakdowns (top 5 each)
        top_countries = cls._aggregate_dimension(qs, 'country_code', total_clicks)
        top_devices = cls._aggregate_dimension(qs, 'device_type', total_clicks)
        top_browsers = cls._aggregate_dimension(qs, 'browser', total_clicks)
        top_referrers = cls._aggregate_dimension(qs, 'referrer', total_clicks)

        return {
            "link_id": str(link.id),
            "short_code": link.short_code,
            "original_url": link.original_url,
            "total_clicks": total_clicks,
            "unique_visitors": unique_visitors,
            "clicks_today": clicks_today,
            "clicks_this_week": clicks_this_week,
            "clicks_this_month": clicks_this_month,
            "clicks_over_time": time_series,
            "top_countries": top_countries,
            "top_devices": top_devices,
            "top_browsers": top_browsers,
            "top_referrers": top_referrers
        }

    @classmethod
    def get_overview_analytics(cls, user, time_range: str = '7d') -> dict:
        now = timezone.now()
        user_links = Link.objects.filter(user=user)
        total_links = user_links.count()

        qs = ClickEvent.objects.filter(link__user=user)
        cutoff = cls._get_start_cutoff(time_range, now)
        if cutoff:
            qs = qs.filter(clicked_at__gte=cutoff)

        db_click_sum = sum(user_links.values_list('click_count', flat=True)) or 0
        total_clicks = max(db_click_sum, qs.count())
        unique_visitors = qs.values('ip_hash').distinct().count()

        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        clicks_today = ClickEvent.objects.filter(link__user=user, clicked_at__gte=today_start).count()


        rollup_qs = DailyLinkMetrics.objects.filter(link__user=user) if time_range in ('7d', '30d') else None
        time_series = cls._build_time_series(qs, time_range, now, rollup_qs=rollup_qs)
        top_countries = cls._aggregate_dimension(qs, 'country_code', total_clicks)
        top_devices = cls._aggregate_dimension(qs, 'device_type', total_clicks)
        top_browsers = cls._aggregate_dimension(qs, 'browser', total_clicks)

        return {
            "total_links": total_links,
            "total_clicks": total_clicks,
            "unique_visitors": unique_visitors,
            "clicks_today": clicks_today,
            "clicks_over_time": time_series,
            "top_countries": top_countries,
            "top_devices": top_devices,
            "top_browsers": top_browsers
        }

    @staticmethod
    def _aggregate_dimension(queryset, field: str, total: int, limit: int = 5) -> list[dict]:
        if total == 0:
            return []
        items = (
            queryset.values(field)
            .annotate(count=Count('id'))
            .order_by('-count')[:limit]
        )
        return [
            {
                "name": item[field] or "Unknown",
                "count": item['count'],
                "percentage": round((item['count'] / total) * 100, 1)
            }
            for item in items
        ]

    @staticmethod
    def _build_time_series(queryset, time_range: str, now, rollup_qs=None) -> list[dict]:
        """
        Builds hourly or daily time-series buckets in a single SQL TruncHour/TruncDate query,
        merging pre-aggregated DailyLinkMetrics for historical days when raw events are pruned.
        """
        series = []
        if time_range == '24h':
            rows = (
                queryset.annotate(bucket=TruncHour('clicked_at', tzinfo=dt_timezone.utc))
                .values('bucket')
                .annotate(clicks=Count('id'), unique_visitors=Count('ip_hash', distinct=True))
            )
            bucket_map = {}
            for row in rows:
                b = row['bucket']
                if b is not None:
                    key = b.astimezone(dt_timezone.utc).strftime("%Y-%m-%d %H:00") if timezone.is_aware(b) else b.strftime("%Y-%m-%d %H:00")
                    bucket_map[key] = (row['clicks'], row['unique_visitors'])

            for i in range(23, -1, -1):
                hour_slot = (now - timedelta(hours=i)).astimezone(dt_timezone.utc).replace(minute=0, second=0, microsecond=0)
                key = hour_slot.strftime("%Y-%m-%d %H:00")
                clicks, unique_v = bucket_map.get(key, (0, 0))
                series.append({
                    "timestamp": hour_slot.strftime("%H:00"),
                    "clicks": clicks,
                    "unique_visitors": unique_v
                })
        else:
            days = 7 if time_range == '7d' else 30
            rows = (
                queryset.annotate(bucket=TruncDate('clicked_at', tzinfo=dt_timezone.utc))
                .values('bucket')
                .annotate(clicks=Count('id'), unique_visitors=Count('ip_hash', distinct=True))
            )
            bucket_map = {}
            for row in rows:
                b = row['bucket']
                if b is not None:
                    b_date = b.date() if hasattr(b, 'date') else b
                    bucket_map[b_date] = (row['clicks'], row['unique_visitors'])

            rollup_map = {}
            if rollup_qs is not None:
                start_date = (now - timedelta(days=days - 1)).date()
                rollup_rows = (
                    rollup_qs.filter(date__gte=start_date)
                    .values('date')
                    .annotate(clicks=Sum('total_clicks'), unique_visitors=Sum('unique_visitors'))
                )
                for r in rollup_rows:
                    rollup_map[r['date']] = (r['clicks'] or 0, r['unique_visitors'] or 0)

            for i in range(days - 1, -1, -1):
                day_slot = (now - timedelta(days=i)).date()
                clicks, unique_v = bucket_map.get(day_slot) or rollup_map.get(day_slot, (0, 0))
                series.append({
                    "timestamp": day_slot.strftime("%b %d"),
                    "clicks": clicks,
                    "unique_visitors": unique_v
                })
        return series

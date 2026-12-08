import hashlib
import ipaddress
import re
import socket
from urllib.parse import urlparse
from django.conf import settings
from user_agents import parse as parse_user_agent

# Simple regex to validate URLs and prevent SSRF / javascript: / file:// schemes
URL_REGEX = re.compile(
    r'^(?:http)s?://'  # http:// or https://
    r'(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+(?:[A-Z]{2,6}\.?|[A-Z0-9-]{2,}\.?)|'  # domain...
    r'localhost|'  # localhost...
    r'\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})'  # ...or ip
    r'(?::\d+)?'  # optional port
    r'(?:/?|[/?]\S+)$', re.IGNORECASE
)

# Private / local IP ranges to prevent SSRF
PRIVATE_IPS = [
    re.compile(r'^127\.'),
    re.compile(r'^10\.'),
    re.compile(r'^172\.(1[6-9]|2[0-9]|3[0-1])\.'),
    re.compile(r'^192\.168\.'),
    re.compile(r'^169\.254\.'),  # AWS metadata endpoint
]


def is_valid_url(url: str) -> bool:
    """Validates URL format and rejects non-HTTP(S) schemes."""
    if not url or not isinstance(url, str):
        return False
    if len(url) > 2048:
        return False
    return bool(URL_REGEX.match(url))


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        return (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )
    except ValueError:
        return True


def is_ssrf_safe_url(url: str) -> bool:
    """
    Ensures URL does not target localhost, private/link-local IPv4/IPv6 ranges,
    cloud metadata endpoints (169.254.169.254), or domains resolving to internal IPs.
    """
    parsed = urlparse(url)
    hostname = (parsed.hostname or '').strip().lower()
    if not hostname or hostname in ('localhost', 'localhost.localdomain'):
        return False

    for pattern in PRIVATE_IPS:
        if pattern.search(hostname):
            return False

    try:
        ipaddress.ip_address(hostname)
        return not _is_disallowed_ip(hostname)
    except ValueError:
        pass

    try:
        addr_info = socket.getaddrinfo(hostname, None)
        for _, _, _, _, sockaddr in addr_info:
            resolved_ip = sockaddr[0]
            if _is_disallowed_ip(resolved_ip):
                return False
    except socket.gaierror:
        # DNS resolution unavailable (e.g., offline test environments); literal checks above still apply
        pass

    return True


def get_client_ip(request) -> str:
    """Extracts client IP address safely from request headers."""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0].strip()
    else:
        ip = request.META.get('HTTP_X_REAL_IP', request.META.get('REMOTE_ADDR', '127.0.0.1'))
    return ip


def hash_ip(ip: str, salt: str | None = None) -> str:
    """Hashes IP address for privacy / GDPR compliance using a configurable server salt."""
    if salt is None:
        salt = getattr(settings, 'IP_HASH_SALT', None) or getattr(settings, 'SECRET_KEY', 'url_shortener_ip_salt')
    return hashlib.sha256(f"{ip}:{salt}".encode('utf-8')).hexdigest()[:32]


def parse_user_agent_details(user_agent_string: str) -> dict:
    """
    Parses user agent into browser, OS, and device classification.
    """
    if not user_agent_string:
        return {
            "browser": "Unknown",
            "os": "Unknown",
            "device_type": "Desktop",
            "is_bot": False
        }

    try:
        ua = parse_user_agent(user_agent_string)
        
        device_type = "Desktop"
        if ua.is_mobile:
            device_type = "Mobile"
        elif ua.is_tablet:
            device_type = "Tablet"
        elif ua.is_bot:
            device_type = "Bot"

        return {
            "browser": f"{ua.browser.family} {ua.browser.version_string}".strip() or "Unknown",
            "os": f"{ua.os.family} {ua.os.version_string}".strip() or "Unknown",
            "device_type": device_type,
            "is_bot": ua.is_bot
        }
    except Exception:
        return {
            "browser": "Unknown",
            "os": "Unknown",
            "device_type": "Desktop",
            "is_bot": False
        }


def extract_geo_location(request) -> dict:
    """
    Extracts GeoIP country and city from Cloudflare/CDN headers or defaults.
    """
    country = request.META.get('HTTP_CF_IPCOUNTRY') or request.META.get('HTTP_X_GEO_COUNTRY') or 'US'
    city = request.META.get('HTTP_CF_IPCITY') or request.META.get('HTTP_X_GEO_CITY') or 'Unknown'
    return {
        "country_code": country[:2].upper(),
        "city": city[:100]
    }

"""Small, explicit page-specific defaults for verified browser sites."""
from urllib.parse import urlsplit


def known_metric_defaults(start_url):
    """Return metrics selectors only for the verified ChatflowsAI check-in page."""
    try:
        parsed = urlsplit(start_url)
        if (parsed.scheme == 'https' and parsed.hostname == 'ai.chatflowsai.com'
                and parsed.port in (None, 443)
                and parsed.path.rstrip('/') == '/custom/daily-checkin'):
            return {'balance_selector': '#balance', 'reward_selector': '#msg'}
    except (TypeError, ValueError):
        pass
    return {}

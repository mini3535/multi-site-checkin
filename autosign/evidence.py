"""Optional, bounded browser diagnostics. Images never go into messages or push payloads."""
import base64
import binascii

MAX_IMAGE = 128 * 1024


def image_bytes(encoded):
    if not isinstance(encoded, str) or len(encoded) > (MAX_IMAGE + 2) // 3 * 4:
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    return raw if 4 < len(raw) <= MAX_IMAGE and raw.startswith(b'\xff\xd8\xff') and raw.endswith(b'\xff\xd9') else None


def capture(page, result, spec, timeout):
    from .browser_auth import origin
    if spec.get('failure_screenshot') and result['status'] not in ('success', 'already_done'):
        try:
            if origin(page.url) != origin(spec['start_url']):
                return result
            mask = page.locator('input, textarea, select, [contenteditable], iframe, img, svg, canvas, video, pre, code, [data-sensitive]')
            raw = page.screenshot(type='jpeg', quality=45, full_page=False, mask=[mask], mask_color='#475569',
                                  caret='hide', timeout=timeout(1400))
            if len(raw) <= MAX_IMAGE:
                result['_image'] = base64.b64encode(raw).decode('ascii')
        except Exception:
            pass  # Failing to take a screenshot must never replace the original result.
    return result

"""Browser runtime helpers for publisher PDF/Figure fetching."""

from __future__ import annotations

import os

def _existing_cdp_url() -> str:
    """Return base URL of an already-running CDP-enabled Chrome, or empty string.

    The endpoint must be explicitly configured through PAPER_READER_CDP_URL,
    CHROME_CDP_URL, or CDP_URL. The workflow never scans local ports or copies
    a personal Chrome profile.
    """
    configured = (
        os.environ.get("PAPER_READER_CDP_URL")
        or os.environ.get("CHROME_CDP_URL")
        or os.environ.get("CDP_URL")
        or ""
    ).strip().rstrip("/")
    if not configured:
        return ""
    import urllib.request as _ur
    try:
        with _ur.urlopen(f"{configured}/json/version", timeout=1) as resp:
            if resp.status == 200:
                return configured
    except Exception:
        pass
    return ""

"""
Daily post mentions and sentiment index from AssetFeed (optional).

Used only when ASSETFEED_API_KEY is set. The news headlines say what the press
wrote; these two series say how often a ticker came up in posts and how those
posts leaned on each day.

API reference: https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=StockSense-AI
"""

import logging
import os
from typing import Any, Dict, Optional, Tuple

import requests
from dotenv import load_dotenv

logger = logging.getLogger("stocksense.assetfeed")

API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DEFAULT_DAYS = 7
ALLOWED_DAYS = (3, 7, 14, 30, 90, 180, 365)
TIMEOUT_SECONDS = 15

load_dotenv()


def get_assetfeed_api_key() -> Optional[str]:
    """Return the key, or None when the integration is not configured."""
    return (os.getenv("ASSETFEED_API_KEY") or "").strip() or None


def get_assetfeed_days() -> int:
    """Days of history to ask for: ASSETFEED_DAYS, or 7 when unset or not supported."""
    try:
        days = int(os.getenv("ASSETFEED_DAYS") or DEFAULT_DAYS)
    except ValueError:
        return DEFAULT_DAYS
    return days if days in ALLOWED_DAYS else DEFAULT_DAYS


def _key_problem(status: Optional[int], days: int) -> Optional[str]:
    """Plain wording for the failures that the owner of the key can act on."""
    if status == 401:
        return "the API key was rejected"
    if status == 403:
        return f"the key does not allow {days} days of history"
    if status in (402, 429):
        return "the request limit of the key is reached"
    return None


def _fetch_series(
    ticker: str, asset_class: str, kind: str, api_key: str, days: int
) -> Tuple[Optional[Dict[str, Any]], Optional[int], Optional[str]]:
    """Return ({date: value}, status, error) for one chart series."""
    try:
        response = requests.get(
            API_URL,
            params={"class": asset_class, "identifier": ticker, "kind": kind, "days": days},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=TIMEOUT_SECONDS,
        )
    except requests.RequestException as e:
        return None, None, f"request failed ({type(e).__name__})"

    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}

    if response.status_code != 200 or not body.get("success"):
        error = body.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        return None, response.status_code, message or f"HTTP {response.status_code}"

    series = (body.get("data") or {}).get("series") or []
    return {point["date"]: point.get("value") for point in series}, 200, None


def get_post_mentions(ticker: str) -> Dict[str, Any]:
    """
    Fetch recent daily mentions and sentiment index for a US ticker.

    The dates are the ones the API returned: the newest day can be a day or two
    behind today. A value of None means there is no reading for that day.
    """
    ticker = ticker.upper().strip()
    failure = {"success": False, "ticker": ticker, "days": []}

    api_key = get_assetfeed_api_key()
    if api_key is None:
        return {**failure, "error": "ASSETFEED_API_KEY is not set"}

    days = get_assetfeed_days()
    asset_class = "stock"
    mentions, status, mentions_error = _fetch_series(
        ticker, asset_class, "mentions", api_key, days
    )
    if status in (404, 422):
        # Tickers such as SPY or QQQ are listed as ETFs.
        asset_class = "etf"
        mentions, status, mentions_error = _fetch_series(
            ticker, asset_class, "mentions", api_key, days
        )
        if status in (404, 422):
            asset_class = "stock"

    index, _, index_error = None, None, mentions_error
    if _key_problem(status, days) is None:
        index, status, index_error = _fetch_series(ticker, asset_class, "index", api_key, days)

    dates = sorted(set(mentions or {}) | set(index or {}))
    if not dates:
        error = mentions_error or index_error or "no data for this ticker"
        logger.warning(f"AssetFeed data unavailable for {ticker}: {error}")
        problem = _key_problem(status, days)
        if problem:
            failure["problem"] = problem
        return {**failure, "error": error}

    return {
        "success": True,
        "ticker": ticker,
        "source": "AssetFeed",
        "asset_class": asset_class,
        "days": [
            {
                "date": date,
                "mentions": (mentions or {}).get(date),
                "sentiment_index": (index or {}).get(date),
            }
            for date in dates
        ],
        "note": (
            "Daily values from public posts, UTC. sentiment_index runs from 0 (very bearish) "
            "to 100 (very bullish). null means there is no reading for that day (for the index: "
            "too few posts to tell), it is not zero. The newest day can lag by one or two days. "
            "Stock tickers are usually mentioned much less on weekends, so a weekend dip is "
            "not news."
        ),
    }


def format_post_mentions(result: Dict[str, Any]) -> str:
    """Render the result as a markdown block for the analysis summary."""
    if not result.get("success"):
        problem = result.get("problem")
        return f"AssetFeed post data was not added: {problem}." if problem else ""

    lines = ["Posts about this ticker (AssetFeed, index 0 = very bearish, 100 = very bullish):"]
    for day in result["days"]:
        mentions = day["mentions"]
        index = day["sentiment_index"]
        mentions_text = "no mention count" if mentions is None else f"{mentions:,} mentions"
        index_text = "no index reading" if index is None else f"index {index}"
        lines.append(f"- {day['date']}: {mentions_text}, {index_text}")
    return "\n".join(lines)

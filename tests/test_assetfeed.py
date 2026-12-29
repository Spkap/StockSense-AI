"""
Tests for the optional post mentions data. All API answers are mocked.
"""

import asyncio
from datetime import date, timedelta

import pytest
import requests

from stocksense.core import assetfeed
from stocksense.orchestration import react_flow, streaming

# Seven days ending the day before yesterday, which is what a new request can return.
DATES = [(date.today() - timedelta(days=n)).isoformat() for n in range(8, 1, -1)]
MENTIONS = [120, 135, 98, 40, 35, 150, 142]
INDEX = [55, 61, None, 48, 50, 63, None]


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


def series(values):
    points = [{"date": d, "value": v} for d, v in zip(DATES, values)]
    return FakeResponse(200, {"success": True, "data": {"series": points}, "meta": None})


def failed(status_code, message):
    return FakeResponse(status_code, {"success": False, "error": {"message": message}})


@pytest.fixture
def api(monkeypatch):
    """Mock the HTTP call; `answers` maps (class, kind) to a response."""
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    calls = []
    answers = {("stock", "mentions"): series(MENTIONS), ("stock", "index"): series(INDEX)}

    def fake_get(url, params, headers, timeout):
        calls.append({"url": url, "params": params, "headers": headers})
        return answers.get((params["class"], params["kind"]), failed(422, "No data for this asset."))

    monkeypatch.setattr(assetfeed.requests, "get", fake_get)
    return calls, answers


def test_returns_seven_days_and_keeps_null(api):
    calls, _ = api

    result = assetfeed.get_post_mentions("aapl")

    assert result["success"] is True
    assert [d["date"] for d in result["days"]] == DATES
    assert [d["mentions"] for d in result["days"]] == MENTIONS
    assert [d["sentiment_index"] for d in result["days"]] == INDEX
    assert [c["params"]["days"] for c in calls] == [7, 7]
    assert calls[0]["url"] == "https://api.assetfeed.com/api/v2/get_chart_data"
    assert calls[0]["params"]["identifier"] == "AAPL"
    assert calls[0]["headers"] == {"Authorization": "Bearer test-key"}


def test_summary_block_does_not_show_null_as_zero(api):
    text = assetfeed.format_post_mentions(assetfeed.get_post_mentions("AAPL"))

    assert f"- {DATES[2]}: 98 mentions, no index reading" in text
    assert f"- {DATES[-1]}: 142 mentions, no index reading" in text
    assert "index 0\n" not in text + "\n"


def test_etf_ticker_is_retried_as_etf(api):
    calls, answers = api
    answers.clear()
    answers[("etf", "mentions")] = series(MENTIONS)
    answers[("etf", "index")] = series(INDEX)

    result = assetfeed.get_post_mentions("SPY")

    assert result["asset_class"] == "etf"
    assert [c["params"]["class"] for c in calls] == ["stock", "etf", "etf"]


def test_missing_index_still_returns_mentions(api):
    _, answers = api
    del answers[("stock", "index")]

    result = assetfeed.get_post_mentions("AAPL")

    assert result["success"] is True
    assert {d["sentiment_index"] for d in result["days"]} == {None}


def test_rejected_key_stops_after_one_call(api):
    calls, answers = api
    answers[("stock", "mentions")] = failed(401, "Invalid API key.")

    result = assetfeed.get_post_mentions("AAPL")

    assert result["error"] == "Invalid API key."
    assert result["days"] == []
    assert "was rejected" in assetfeed.format_post_mentions(result)
    assert len(calls) == 1


def test_network_error_is_reported_not_raised(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")

    def fake_get(*args, **kwargs):
        raise requests.ConnectionError("boom")

    monkeypatch.setattr(assetfeed.requests, "get", fake_get)

    result = assetfeed.get_post_mentions("AAPL")

    assert result["success"] is False
    assert result["error"] == "request failed (ConnectionError)"


def test_no_request_without_a_key(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)

    def fake_get(*args, **kwargs):
        raise AssertionError("no request expected")

    monkeypatch.setattr(assetfeed.requests, "get", fake_get)

    assert assetfeed.get_post_mentions("AAPL")["success"] is False


class FakeLLM:
    """Calls the post mentions tool once, then answers."""

    def __init__(self):
        self.prompts = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        from langchain_core.messages import AIMessage

        self.prompts.append(messages[0].content)
        if len(self.prompts) == 1:
            call = {"name": "fetch_post_mentions", "args": {"ticker": "AAPL"}, "id": "1"}
            return AIMessage(content="", tool_calls=[call])
        return AIMessage(content="Final answer.")


def test_agent_adds_the_days_to_its_summary(api, monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr(react_flow, "get_chat_llm", lambda **kwargs: llm)
    monkeypatch.setattr(react_flow, "tools", [react_flow.fetch_post_mentions])
    monkeypatch.setattr(react_flow, "_cached_react_app", None)

    result = react_flow.run_react_analysis("AAPL")

    assert result["error"] is None
    assert "call fetch_post_mentions once (done: False)" in llm.prompts[0]
    assert result["tools_used"] == ["fetch_post_mentions"]
    assert result["summary"].startswith("Final answer.")
    assert f"- {DATES[0]}: 120 mentions, index 55" in result["summary"]


def run_stream(monkeypatch):
    """Run the streaming analysis with the news and price tools stubbed out."""

    class Stub:
        def __init__(self, answer):
            self.answer = answer

        def invoke(self, args):
            return self.answer

    monkeypatch.setattr(react_flow, "fetch_news_headlines", Stub({"success": False}))
    monkeypatch.setattr(react_flow, "fetch_price_data", Stub({"success": False}))

    async def collect():
        return [event async for event in streaming.run_streaming_analysis("AAPL")]

    return asyncio.run(collect())[-1].data


def test_streaming_summary_includes_the_days(api, monkeypatch):
    data = run_stream(monkeypatch)

    assert f"- {DATES[-2]}: 150 mentions, index 63" in data["summary"]
    assert "fetch_post_mentions" in data["tools_used"]


def test_streaming_is_unchanged_without_a_key(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)

    data = run_stream(monkeypatch)

    assert "AssetFeed" not in data["summary"]
    assert data["tools_used"] == ["fetch_news_headlines", "fetch_price_data"]


@pytest.mark.parametrize(
    "status,text",
    [
        (401, "the API key was rejected"),
        (402, "the request limit of the key is reached"),
        (403, "the key does not allow 7 days of history"),
        (429, "the request limit of the key is reached"),
    ],
)
def test_key_and_limit_failures_show_a_clear_line(api, status, text):
    calls, answers = api
    answers[("stock", "mentions")] = failed(status, "Server wording that is not shown.")

    result = assetfeed.get_post_mentions("AAPL")

    assert assetfeed.format_post_mentions(result) == f"AssetFeed post data was not added: {text}."
    assert len(calls) == 1


def test_streaming_summary_says_why_data_is_missing(api, monkeypatch):
    _, answers = api
    answers[("stock", "mentions")] = failed(401, "Invalid API key.")

    data = run_stream(monkeypatch)

    assert "AssetFeed post data was not added: the API key was rejected." in data["summary"]
    assert "fetch_post_mentions" not in data["tools_used"]


@pytest.mark.parametrize("value,days", [(None, 7), ("30", 30), ("11", 7), ("abc", 7)])
def test_days_setting(api, monkeypatch, value, days):
    calls, _ = api
    if value is None:
        monkeypatch.delenv("ASSETFEED_DAYS", raising=False)
    else:
        monkeypatch.setenv("ASSETFEED_DAYS", value)

    assetfeed.get_post_mentions("AAPL")

    assert {c["params"]["days"] for c in calls} == {days}

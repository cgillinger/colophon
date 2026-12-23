# Colophon – tests for running the AI features against a model served at home
"""Two things a home-served model does that a cloud model does not.

It reasons before it answers, and the reasoning is paid for out of the same
token budget and timeout as the answer — so the word explanation came back
empty and metadata suggestions timed out. Colophon asks such a model to
answer without reasoning, and only such a model: a cloud provider must never
see the extra field.

And it sometimes hands the book ids back as strings. Read strictly, every
book was then dropped and the series proposal came back empty with ok=True.
"""
from unittest.mock import MagicMock, patch

import pytest

from app.services import ai_metadata
from app.services.ai_metadata import _as_book_id, _url_is_local

_NO_THINKING = {"enable_thinking": False}


@pytest.mark.parametrize("url", [
    "http://localhost:11434/v1/chat/completions",
    "http://127.0.0.1:8091/v1/chat/completions",
    "http://192.168.50.20:8091/v1/chat/completions",
    "http://10.0.0.5/v1/chat/completions",
    "http://100.101.102.103:8091/v1/chat/completions",   # Tailscale
    "http://ollama:11434/v1/chat/completions",           # compose service name
    "http://host.docker.internal:8091/v1/chat/completions",
    "http://gamingpc.local:8091/v1/chat/completions",
    "http://[::1]:8091/v1/chat/completions",
])
def test_home_network_endpoints_are_local(url):
    assert _url_is_local(url) is True


@pytest.mark.parametrize("url", [
    "https://api.mistral.ai/v1/chat/completions",
    "https://api.openai.com/v1/chat/completions",
    "https://openrouter.ai/api/v1/chat/completions",
    "https://8.8.8.8/v1/chat/completions",
    "https://localhost.example.com/v1/chat/completions",
    "",
    "not a url",
])
def test_everything_else_is_not_local(url):
    assert _url_is_local(url) is False


def _settings(url, key=""):
    values = {"AI_API_URL": url, "AI_API_KEY": key, "AI_MODEL": "m"}
    return lambda name: values.get(name, "")


def _ok_response(content):
    resp = MagicMock()
    resp.status_code = 200
    resp.ok = True
    resp.json.return_value = {"choices": [{"message": {"content": content}}]}
    return resp


def _explain_payload(url, key=""):
    with patch.object(ai_metadata, "get_setting", _settings(url, key)), \
         patch.object(ai_metadata.requests, "post",
                      return_value=_ok_response("En förklaring.")) as post:
        ai_metadata.explain_word_in_context("brass", "The brass were furious.")
    return post.call_args.kwargs["json"]


def test_local_model_is_asked_not_to_reason():
    payload = _explain_payload("http://192.168.50.20:8091/v1/chat/completions")
    assert payload["chat_template_kwargs"] == _NO_THINKING


def test_cloud_provider_never_sees_the_field():
    payload = _explain_payload("https://api.mistral.ai/v1/chat/completions", key="k")
    assert "chat_template_kwargs" not in payload


def test_connection_test_sends_it_too():
    """Otherwise the settings page's "Test" would exercise a different
    request than the features do."""
    with patch.object(ai_metadata, "get_setting",
                      _settings("http://127.0.0.1:8091/v1/chat/completions")), \
         patch.object(ai_metadata.requests, "post",
                      return_value=_ok_response("OK")) as post:
        assert ai_metadata.test_ai_connection()["ok"] is True
    assert post.call_args.kwargs["json"]["chat_template_kwargs"] == _NO_THINKING


def test_lan_endpoint_needs_no_key():
    with patch.object(ai_metadata, "get_setting",
                      _settings("http://192.168.50.20:8091/v1/chat/completions")):
        assert ai_metadata.ai_is_configured() is True
    with patch.object(ai_metadata, "get_setting",
                      _settings("https://api.mistral.ai/v1/chat/completions")):
        assert ai_metadata.ai_is_configured() is False


@pytest.mark.parametrize("value, expected", [
    (12, 12), ("12", 12), (" 12 ", 12), (0, 0), ("0", 0),
    (True, None), (None, None), ("book 12", None), ("", None),
    ("²", None), (1.0, None), ([12], None), ({"id": 12}, None),
])
def test_as_book_id(value, expected):
    assert _as_book_id(value) == expected


_BOOKS = [{"id": 1, "title": "A"}, {"id": 2, "title": "B"}, {"id": 3, "title": "C"}]


def _with_answer(fn, answer, **kwargs):
    import json
    with patch.object(ai_metadata, "get_setting",
                      _settings("http://127.0.0.1:8091/v1/chat/completions")), \
         patch.object(ai_metadata.requests, "post",
                      return_value=_ok_response(json.dumps(answer))):
        return fn(_BOOKS, **kwargs)


def test_series_order_accepts_ids_as_strings():
    result = _with_answer(ai_metadata.propose_series_order, {
        "series_name": "S",
        "books": [{"id": "2", "index": 1, "confidence": "high"},
                  {"id": "1", "index": 2, "confidence": "high"}],
        "not_in_series": ["3"],
    })
    assert result["ok"] is True
    assert [(b["id"], b["index"]) for b in result["books"]] == [(2, "1"), (1, "2")]
    assert result["not_in_series"] == [3]
    assert result["unranked"] == []


def test_series_order_still_skips_garbage_ids_without_raising():
    result = _with_answer(ai_metadata.propose_series_order, {
        "series_name": "S",
        "books": [{"id": [1], "index": 1}, {"id": {"a": 1}, "index": 2},
                  {"id": True, "index": 3}, {"id": 2, "index": 4}],
        "not_in_series": [[3], {"x": 1}],
    })
    assert [b["id"] for b in result["books"]] == [2]
    assert result["unranked"] == [1, 3]


def test_author_series_accepts_ids_as_strings_and_survives_garbage():
    result = _with_answer(ai_metadata.propose_author_series, {
        "series": [{"name": "S", "books": [
            {"id": "1", "index": 1, "confidence": "high"},
            {"id": "2", "index": 2, "confidence": "high"}]}],
        "standalone": ["3", [9], {"x": 1}],
    })
    assert result["ok"] is True
    assert [b["id"] for b in result["series"][0]["books"]] == [1, 2]
    assert result["standalone"] == [3]

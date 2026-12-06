"""Unit tests for app.util.maps — no network, no database."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from app.util import maps


def _onemap_response(results):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"found": len(results), "results": results}
    return resp


def test_coord_prefers_exact_postal_match():
    results = [
        {"POSTAL": "560124", "LATITUDE": "1.0", "LONGITUDE": "103.0"},
        {"POSTAL": "560123", "LATITUDE": "1.37", "LONGITUDE": "103.84"},
    ]
    with patch.object(maps.requests, "get", return_value=_onemap_response(results)):
        assert maps.getCoordFromAddress("560123") == (1.37, 103.84)


def test_coord_none_when_not_found():
    with patch.object(maps.requests, "get", return_value=_onemap_response([])):
        assert maps.getCoordFromAddress("000000") is None
    assert maps.getCoordFromAddress("  ") is None


@pytest.fixture
def maps_log(caplog, monkeypatch):
    # alembic's fileConfig (run by the migration tests) disables existing
    # loggers; re-enable this one so log assertions don't depend on test order
    monkeypatch.setattr(maps.logger, "disabled", False)
    caplog.set_level("WARNING", logger=maps.logger.name)
    return caplog


def _raw_response(status_code, text, json_value=None, json_error=False):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_error:
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1")
    else:
        resp.json.return_value = json_value
    return resp


def test_coord_unavailable_when_onemap_unreachable():
    with patch.object(
        maps.requests, "get", side_effect=requests.ConnectionError("down")
    ):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")


def test_coord_unavailable_on_error_status(maps_log):
    resp = _raw_response(403, '{"error": "Forbidden"}', {"error": "Forbidden"})
    with patch.object(maps.requests, "get", return_value=resp):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")
    assert "403" in maps_log.text
    assert "560123" not in maps_log.text  # never log the user's address


def test_coord_unavailable_on_non_json_body(maps_log):
    html = "<html>" + "x" * 1000 + "</html>"
    resp = _raw_response(200, html, json_error=True)
    with patch.object(maps.requests, "get", return_value=resp):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")
    assert "non-JSON" in maps_log.text
    assert "x" * 300 not in maps_log.text  # body is truncated


def test_coord_unavailable_when_found_and_results_missing():
    resp = _raw_response(200, '{"error": "x"}', {"error": "x"})
    with patch.object(maps.requests, "get", return_value=resp):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")


def test_coord_ok_without_found_key():
    results = [{"POSTAL": "560123", "LATITUDE": "1.37", "LONGITUDE": "103.84"}]
    resp = _raw_response(200, "{}", {"results": results})
    with patch.object(maps.requests, "get", return_value=resp):
        assert maps.getCoordFromAddress("560123") == (1.37, 103.84)


def test_route_none_without_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.setattr(maps, "_gmaps_client", None)
    assert maps.getRouteDistance((1.3, 103.8), (1.35, 103.85)) is None


def test_route_none_when_google_errors(monkeypatch):
    client = MagicMock()
    client.distance_matrix.side_effect = Exception("REQUEST_DENIED")
    monkeypatch.setattr(maps, "_gmaps_client", client)
    assert maps.getRouteDistance((1.3, 103.8), (1.35, 103.85), "transit") is None


def test_route_ok(monkeypatch):
    client = MagicMock()
    client.distance_matrix.return_value = {
        "rows": [
            {
                "elements": [
                    {
                        "status": "OK",
                        "distance": {"value": 4200},
                        "duration": {"value": 900},
                    }
                ]
            }
        ]
    }
    monkeypatch.setattr(maps, "_gmaps_client", client)
    route = maps.getRouteDistance((1.3, 103.8), (1.35, 103.85), "driving")
    assert route == maps.RouteDistance(distance=4200, duration=900)
    # Driving requests must not carry the transit-only parameter
    assert "transit_routing_preference" not in client.distance_matrix.call_args.kwargs


# --- OneMap token handling ---------------------------------------------------

@pytest.fixture
def no_token_cache(monkeypatch):
    monkeypatch.setattr(maps, "_onemap_token", None)
    monkeypatch.setattr(maps, "_onemap_token_expiry", 0.0)
    for var in ("ONEMAP_EMAIL", "ONEMAP_PASSWORD", "ONEMAP_TOKEN"):
        monkeypatch.delenv(var, raising=False)


def _token_response(token, expiry):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"access_token": token, "expiry_timestamp": str(expiry)}
    return resp


def _ok_search():
    return _onemap_response(
        [{"POSTAL": "560123", "LATITUDE": "1.37", "LONGITUDE": "103.84"}]
    )


def test_search_sends_static_token(no_token_cache, monkeypatch):
    monkeypatch.setenv("ONEMAP_TOKEN", "static-token")
    with patch.object(maps.requests, "get", return_value=_ok_search()) as get, \
            patch.object(maps.requests, "post") as post:
        assert maps.getCoordFromAddress("560123") == (1.37, 103.84)
    assert get.call_args.kwargs["headers"] == {"Authorization": "static-token"}
    post.assert_not_called()


def test_search_without_any_token_sends_no_header(no_token_cache):
    with patch.object(maps.requests, "get", return_value=_ok_search()) as get:
        maps.getCoordFromAddress("560123")
    assert get.call_args.kwargs["headers"] is None


def test_token_fetched_with_credentials_and_cached(no_token_cache, monkeypatch):
    monkeypatch.setenv("ONEMAP_EMAIL", "team@example.com")
    monkeypatch.setenv("ONEMAP_PASSWORD", "pw")
    far_future = maps.time.time() + 3 * 24 * 3600
    with patch.object(
        maps.requests, "post", return_value=_token_response("tok-1", far_future)
    ) as post, patch.object(maps.requests, "get", return_value=_ok_search()) as get:
        maps.getCoordFromAddress("560123")
        maps.getCoordFromAddress("560123")
    assert post.call_count == 1  # cached for the second lookup
    assert post.call_args.kwargs["json"] == {"email": "team@example.com", "password": "pw"}
    assert get.call_args.kwargs["headers"] == {"Authorization": "tok-1"}


def test_token_renewed_when_near_expiry(no_token_cache, monkeypatch):
    monkeypatch.setenv("ONEMAP_EMAIL", "team@example.com")
    monkeypatch.setenv("ONEMAP_PASSWORD", "pw")
    monkeypatch.setattr(maps, "_onemap_token", "old")
    monkeypatch.setattr(maps, "_onemap_token_expiry", maps.time.time() + 60)
    with patch.object(
        maps.requests, "post", return_value=_token_response("new", maps.time.time() + 9999)
    ), patch.object(maps.requests, "get", return_value=_ok_search()) as get:
        maps.getCoordFromAddress("560123")
    assert get.call_args.kwargs["headers"] == {"Authorization": "new"}


def test_401_renews_token_and_retries_once(no_token_cache, monkeypatch):
    monkeypatch.setenv("ONEMAP_EMAIL", "team@example.com")
    monkeypatch.setenv("ONEMAP_PASSWORD", "pw")
    unauthorized = _raw_response(401, '{"message":"Unauthorized"}', {"message": "Unauthorized"})
    far_future = maps.time.time() + 3 * 24 * 3600
    with patch.object(
        maps.requests, "post",
        side_effect=[_token_response("stale", far_future), _token_response("fresh", far_future)],
    ), patch.object(
        maps.requests, "get", side_effect=[unauthorized, _ok_search()]
    ) as get:
        assert maps.getCoordFromAddress("560123") == (1.37, 103.84)
    assert [c.kwargs["headers"] for c in get.call_args_list] == [
        {"Authorization": "stale"}, {"Authorization": "fresh"}
    ]


def test_401_without_credentials_is_unavailable(no_token_cache):
    unauthorized = _raw_response(401, '{"message":"Unauthorized"}', {"message": "Unauthorized"})
    with patch.object(maps.requests, "get", return_value=unauthorized) as get:
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")
    assert get.call_count == 1


def test_token_failure_never_logs_password(no_token_cache, monkeypatch, maps_log):
    monkeypatch.setenv("ONEMAP_EMAIL", "team@example.com")
    monkeypatch.setenv("ONEMAP_PASSWORD", "s3cret-pw")
    bad = _raw_response(401, '{"email":"team@example.com","password":"s3cret-pw"}', {})
    with patch.object(maps.requests, "post", return_value=bad), \
            patch.object(maps.requests, "get", return_value=_ok_search()):
        maps.getCoordFromAddress("560123")
    assert "s3cret-pw" not in maps_log.text

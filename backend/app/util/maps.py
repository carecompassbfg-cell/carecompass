import logging
import os
import threading
import time
from typing import Optional, Tuple, Union

import requests
from googlemaps import Client as GoogleMapsClient
from pydantic import BaseModel

logger = logging.getLogger(__name__)

ONEMAP_SEARCH_URL = "https://www.onemap.gov.sg/api/common/elastic/search"
ONEMAP_TOKEN_URL = "https://www.onemap.gov.sg/api/auth/post/getToken"
# Renew the OneMap token this long before it expires
ONEMAP_TOKEN_MARGIN_SECONDS = 600
REQUEST_TIMEOUT_SECONDS = 8

_gmaps_client: Optional[GoogleMapsClient] = None


class GeocodingUnavailable(Exception):
    """OneMap couldn't be reached or sent back something other than results."""


_onemap_token: Optional[str] = None
_onemap_token_expiry: float = 0.0
_onemap_token_lock = threading.Lock()


def _onemap_credentials() -> Optional[Tuple[str, str]]:
    email = os.getenv("ONEMAP_EMAIL")
    password = os.getenv("ONEMAP_PASSWORD")
    return (email, password) if email and password else None


def _get_onemap_token(force_refresh: bool = False) -> Optional[str]:
    """
    OneMap's search API requires a token (anonymous calls get 401).

    With ONEMAP_EMAIL/ONEMAP_PASSWORD set, fetch a token and renew it before it
    expires (tokens last about 3 days). Otherwise fall back to a fixed
    ONEMAP_TOKEN, which has to be replaced by hand when it expires.
    Returns None if no token is available. Never logs the token or password.
    """
    global _onemap_token, _onemap_token_expiry

    creds = _onemap_credentials()
    if creds is None:
        return os.getenv("ONEMAP_TOKEN") or None

    with _onemap_token_lock:
        now = time.time()
        if (
            not force_refresh
            and _onemap_token
            and now < _onemap_token_expiry - ONEMAP_TOKEN_MARGIN_SECONDS
        ):
            return _onemap_token

        try:
            response = requests.post(
                ONEMAP_TOKEN_URL,
                json={"email": creds[0], "password": creds[1]},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as e:
            logger.warning("OneMap token request failed: %s", type(e).__name__)
            return _onemap_token  # may still be valid

        if not 200 <= response.status_code < 300:
            # Don't log the body: it could echo the request
            logger.warning("OneMap token request returned HTTP %s", response.status_code)
            return _onemap_token

        try:
            data = response.json()
            token = data["access_token"]
            expiry = float(data.get("expiry_timestamp") or now + 3 * 3600)
        except (ValueError, KeyError, TypeError):
            logger.warning("OneMap token response was malformed")
            return _onemap_token

        _onemap_token, _onemap_token_expiry = token, expiry
        return _onemap_token


def _search_onemap(query: str, force_refresh: bool = False) -> requests.Response:
    token = _get_onemap_token(force_refresh=force_refresh)
    return requests.get(
        ONEMAP_SEARCH_URL,
        params={
            "searchVal": query,
            "returnGeom": "Y",
            "getAddrDetails": "Y",
            "pageNum": 1,
        },
        headers={"Authorization": token} if token else None,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _body_snippet(response: requests.Response, limit: int = 200) -> str:
    try:
        return (response.text or "")[:limit]
    except Exception:
        return "<unreadable body>"


def getCoordFromAddress(address: str) -> Union[Tuple[float, float], None]:
    """
    Get the latitude and longitude of an address or postal code using OneMap.

    Returns None if OneMap finds nothing for the query. Raises
    GeocodingUnavailable if OneMap is unreachable, returns a non-2xx status,
    a body that isn't JSON, or JSON without the expected fields, so callers
    can tell "address not found" apart from "geocoding is down".
    When the query is a 6-digit postal code, a result with that exact postal
    code is preferred over OneMap's first (fuzzy) hit.
    """
    query = (address or "").strip()
    if not query:
        return None

    try:
        response = _search_onemap(query)
        if response.status_code == 401 and _onemap_credentials():
            # Token expired or was revoked early: renew once and retry
            response = _search_onemap(query, force_refresh=True)
    except requests.RequestException as e:
        # Log the exception type only: its message includes the request URL,
        # which carries the user's address.
        logger.warning("OneMap request failed: %s", type(e).__name__)
        raise GeocodingUnavailable("OneMap unreachable") from e

    if not 200 <= response.status_code < 300:
        logger.warning(
            "OneMap returned HTTP %s: %r",
            response.status_code,
            _body_snippet(response),
        )
        raise GeocodingUnavailable(f"OneMap HTTP {response.status_code}")

    try:
        data = response.json()
    except ValueError as e:
        logger.warning(
            "OneMap returned non-JSON (HTTP %s): %r",
            response.status_code,
            _body_snippet(response),
        )
        raise GeocodingUnavailable("OneMap returned non-JSON") from e

    if not isinstance(data, dict) or "results" not in data:
        logger.warning(
            "OneMap response missing 'results' (HTTP %s): %r",
            response.status_code,
            _body_snippet(response),
        )
        raise GeocodingUnavailable("OneMap response malformed")

    results = data["results"] or []
    if not results:
        return None

    match = next(
        (r for r in results if query.isdigit() and r.get("POSTAL") == query),
        results[0],
    )
    try:
        return (float(match["LATITUDE"]), float(match["LONGITUDE"]))
    except (KeyError, TypeError, ValueError):
        return None


class RouteDistance(BaseModel):
    distance: int
    duration: int


def _get_gmaps_client() -> Optional[GoogleMapsClient]:
    global _gmaps_client
    if _gmaps_client is None:
        key = os.getenv("GOOGLE_MAPS_API_KEY")
        if not key:
            logger.warning("GOOGLE_MAPS_API_KEY is not set; skipping route lookups")
            return None
        _gmaps_client = GoogleMapsClient(key=key, timeout=REQUEST_TIMEOUT_SECONDS)
    return _gmaps_client


def getRouteDistance(
    origin: Union[str, Tuple[float, float]],
    destination: Union[str, Tuple[float, float]],
    mode: str = "driving",
) -> Optional[RouteDistance]:
    """
    Get route distance (metres) and duration (seconds) via the Google Maps
    Distance Matrix API.

    Returns None (never raises) when Google can't provide a route — missing or
    invalid key, billing/quota errors, timeouts, or no route found — so callers
    can fall back to straight-line distance instead of failing the request.
    """
    gmaps = _get_gmaps_client()
    if gmaps is None:
        return None

    kwargs = {"origins": [origin], "destinations": [destination], "mode": mode}
    if mode == "transit":
        kwargs["transit_routing_preference"] = "less_walking"

    try:
        dist = gmaps.distance_matrix(**kwargs)  # type: ignore[attr-defined]
        route = dist["rows"][0]["elements"][0]
    except Exception as e:  # googlemaps raises several unrelated exception types
        logger.warning("Google Distance Matrix (%s) failed: %s", mode, e)
        return None

    if route.get("status") != "OK":
        return None

    return RouteDistance(
        distance=route["distance"]["value"],
        duration=route["duration"]["value"],
    )

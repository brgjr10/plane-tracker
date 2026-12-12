import asyncio
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("planetracker")

OPENSKY_URL = "https://opensky-network.org/api/states/all"
OPENSKY_FLIGHT_URL = "https://opensky-network.org/api/flights/aircraft"
OPENSKY_TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
BASE_POLL_INTERVAL_SEC = 10.0
MAX_POLL_INTERVAL_SEC = 120.0
OPENSKY_POLL_INTERVAL_SEC = 60.0
FALLBACK_POLL_INTERVAL_SEC = 10.0

OPENSKY_CLIENT_ID = os.getenv("OPENSKY_CLIENT_ID", "")
OPENSKY_CLIENT_SECRET = os.getenv("OPENSKY_CLIENT_SECRET", "")

# Built Angular frontend. A clean clone won't have this until `npm run build` runs.
# Next to main.py in the Docker image, one level up in a source checkout.
_HERE = Path(__file__).resolve().parent
_DIST_CANDIDATES = [base / "dist/plane-tracker/browser" for base in (_HERE, _HERE.parent)]
FRONTEND_DIST = next((d for d in _DIST_CANDIDATES if (d / "index.html").exists()), _DIST_CANDIDATES[-1])
FRONTEND_INDEX = FRONTEND_DIST / "index.html"
PLACEHOLDER_HTML = Path(__file__).resolve().parent / "static" / "frontend-not-built.html"
FRONTEND_BUILT = FRONTEND_INDEX.exists()

if not FRONTEND_BUILT:
    log.warning(
        "\n"
        "================================================================\n"
        "Frontend not built: %s is missing.\n"
        "The Angular frontend was not built, so UI routes will serve a\n"
        "placeholder page instead of the app.\n"
        "Fix: run `npm run build` in the repo root, then restart the backend.\n"
        "================================================================\n",
        FRONTEND_INDEX,
    )

# Fallback ADS-B providers (readsb-style). OpenSky is tried first; on failure/rate-limit
# we fall back in order. airplanes.live requires explicit opt-in because its public API
# may require coordination/credentials; set AIRPLANES_LIVE_URL to enable it.
# The public APIs only answer for a point and a radius of up to 250 NM, so cover
# the busiest regions with several queries (comma-separated URLs).
_HUBS = [(51.5, -0.5), (50.0, 8.6), (40.6, -73.8), (33.9, -118.4), (25.3, 55.4),
         (28.6, 77.1), (1.4, 104.0), (35.8, 140.3)]


def _hub_urls(template: str) -> str:
    return ",".join(template.format(lat=lat, lon=lon) for lat, lon in _HUBS)


ADSB_LOL_URL = os.getenv("ADSB_LOL_URL") or _hub_urls("https://api.adsb.lol/v2/point/{lat}/{lon}/250")
ADSB_FI_URL = os.getenv("ADSB_FI_URL") or _hub_urls("https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/250")
AIRPLANES_LIVE_URL = os.getenv("AIRPLANES_LIVE_URL", "").strip()
# Both providers allow about one request per second.
ADSB_REQUEST_GAP_SEC = 1.1
# Leave OpenSky alone for a while after it refuses us.
OPENSKY_COOLDOWN_SEC = 600.0

# OAuth2 access token cache (Bearer token expires after 30 minutes)
_token: str | None = None
_token_expires_at: float = 0.0
_TOKEN_LIFETIME_SEC = 1800.0


async def get_access_token(client: httpx.AsyncClient) -> str | None:
    """Fetch (and cache) an OAuth2 Bearer token from the OpenSky auth server.

    OpenSky's API requires an OAuth2 client-credentials token for `/api/states/all`.
    The token expires after 30 minutes, so we cache and refresh proactively.
    """
    global _token, _token_expires_at
    now = time.monotonic()
    if _token and now < _token_expires_at - 60:
        return _token
    resp = await client.post(
        OPENSKY_TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": OPENSKY_CLIENT_ID,
            "client_secret": OPENSKY_CLIENT_SECRET,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    resp.raise_for_status()
    data = resp.json()
    token = data.get("access_token")
    expires_in = float(data.get("expires_in") or _TOKEN_LIFETIME_SEC)
    if token:
        _token = token
        _token_expires_at = now + expires_in
    return token

# Static airline route mapping: callsign prefix -> (origin, destination) airport
# codes. The codes here are **ICAO** (4-letter, e.g. EGLL), which is what airline
# callsigns naturally carry (BAW, AFR, DLH are ICAO airline designators).
#
# They are resolved against the frontend's IATA-keyed AIRPORTS table at render
# time via ICAO_TO_IATA below. Only airports present in AIRPORTS can draw a route;
# the rest are silently skipped (best-effort). Both copies of this table must
# stay in sync with the one in src/app/services/live-flight.service.ts.
ICAO_TO_IATA = {
    "KDFW": "DFW", "KLAX": "LAX", "KATL": "ATL", "KORD": "ORD", "KSFO": "SFO",
    "KDAL": "DAL", "KPHX": "PHX", "KJFK": "JFK", "KSEA": "SEA", "KPDX": "PDX",
    "KDEN": "DEN", "KLAS": "LAS", "KFLL": "FLL", "KLGA": "LGA", "PHNL": "HNL", "KOGG": "OGG",
    "CYYZ": "YYZ", "CYVR": "YVR", "CYYC": "YYC",
    "EGLL": "LHR", "EHAM": "AMS", "LFPG": "CDG", "LFMN": "NCE", "EDDF": "FRA", "EDDM": "MUC",
    "LEMD": "MAD", "EIDW": "DUB", "LIRF": "FCO", "EGKK": "LGW", "ESSA": "ARN", "EKCH": "CPH",
    "EFHK": "HEL", "EFVA": "VAA", "LEBL": "BCN", "LEPA": "PMI",
    "OMDB": "DXB", "OTHH": "DOH", "OMAA": "MCT",
    "WSSS": "SIN", "WMKK": "KUL", "VHHH": "HKG", "ZBAA": "PEK", "RJAA": "HND", "RJBB": "KIX",
    "RJTT": "HND", "RJOO": "KIX", "RKSI": "ICN", "RKPK": "PUS", "ZGGG": "CAN", "ZSPD": "SHA",
    "VTBD": "BKK", "VTCC": "CNX", "WIII": "CGK", "WAHH": "JOG",
    "YSSY": "SYD", "YMML": "MEL", "YBBN": "BNE",
    "KMEM": "MEM", "KIND": "IND", "KSDF": "SDF", "KONT": "ONT",
}

AIRLINE_ROUTES = {
    # US majors
    "AAL": ("KDFW", "KLAX"), "DAL": ("KATL", "KLAX"), "UAL": ("KORD", "KSFO"),
    "SWA": ("KDAL", "KPHX"), "JBU": ("KJFK", "KLAX"), "ASA": ("KSEA", "KPDX"),
    "FFT": ("KDEN", "KLAS"), "NKS": ("KFLL", "KLGA"), "HAW": ("PHNL", "KOGG"),
    # Canadian
    "ACA": ("CYYZ", "CYVR"), "WJA": ("CYYC", "CYVR"),
    # European majors
    "BAW": ("EGLL", "EHAM"), "AFR": ("LFPG", "LFMN"), "DLH": ("EDDF", "EDDM"),
    "KLM": ("EHAM", "LEMD"), "RYR": ("EIDW", "LIRF"), "EZY": ("EGKK", "LFPG"),
    "SAS": ("ESSA", "EKCH"), "FIN": ("EFHK", "EFVA"), "IBE": ("LEMD", "LEBL"),
    "VLG": ("LEBL", "LEPA"),
    # Middle East
    "UAE": ("OMDB", "OTHH"), "QTR": ("OTHH", "OMDB"), "ETD": ("OMAA", "OMDB"),
    # Asian
    "SIA": ("WSSS", "WMKK"), "CPA": ("VHHH", "ZBAA"), "ANA": ("RJAA", "RJBB"),
    "JAL": ("RJTT", "RJOO"), "KAL": ("RKSI", "RKPK"), "CSN": ("ZGGG", "ZBAA"),
    "CCA": ("ZBAA", "ZSPD"), "CES": ("ZSPD", "ZGGG"), "HKE": ("VHHH", "RKSI"),
    "THA": ("VTBD", "VTCC"), "MAS": ("WMKK", "WBKK"), "GIA": ("WIII", "WAHH"),
    # Australian
    "QFA": ("YSSY", "YMML"), "VOZ": ("YBBN", "YMML"),
    # Cargo
    "FDX": ("KMEM", "KIND"), "UPS": ("KSDF", "KONT"),
}


def enrich_routes_static(fleet: dict[str, dict]) -> None:
    """Populate source/destination from static airline route map based on callsign prefix.

    Emits IATA codes (3-letter) so the frontend's IATA-keyed AIRPORTS table can
    resolve them into route geometry. Airports not present in the table are
    skipped — enrichment is best-effort, not a hard failure.
    """
    for icao24, ac in fleet.items():
        callsign = ac.get("callsign", "").strip().upper()
        if not callsign:
            continue
        if ac.get("source") or ac.get("destination"):
            continue
        match = re.match(r"^([A-Z]{3})\d", callsign)
        if not match:
            continue
        airline = match.group(1)
        if airline in AIRLINE_ROUTES:
            originIcao, destIcao = AIRLINE_ROUTES[airline]
            origin = ICAO_TO_IATA.get(originIcao, originIcao)
            dest = ICAO_TO_IATA.get(destIcao, destIcao)
            ac["source"] = origin
            ac["destination"] = dest


app = FastAPI(title="Plane Tracker Live Feed")

# Connected WebSocket clients
clients: set[WebSocket] = set()

# Latest fleet snapshot keyed by icao24/flight id
fleet: dict[str, dict] = {}


def opensky_to_aircraft(state: list) -> dict | None:
    """Map an OpenSky state vector to the Aircraft-shaped dict."""
    if len(state) < 17:
        return None
    icao24 = state[0]
    callsign = (state[1] or "").strip()
    longitude = state[5]
    latitude = state[6]
    baro_altitude = state[7]
    on_ground = state[8]
    velocity = state[9]  # m/s
    true_track = state[10]  # degrees
    if latitude is None or longitude is None or baro_altitude is None:
        return None
    flight_id = callsign or icao24
    speed_kts = round((velocity or 0) * 1.94384)  # m/s -> knots
    altitude_ft = round((baro_altitude or 0) * 3.28084)  # m -> ft
    heading = round(true_track or 0)
    return {
        "flightId": flight_id or icao24,
        "icao24": icao24,
        "airline": "",  # state[2] is the registration country, not the airline
        "callsign": callsign,
        "aircraft": "",
        "source": "",
        "destination": "",
        "latitude": round(latitude, 6),
        "longitude": round(longitude, 6),
        "altitude": altitude_ft,
        "heading": heading,
        "speed": speed_kts,
        "progress": 0.0,
        "departure": "",
        "eta": "",
        "onGround": bool(on_ground),
    }


def _num(value, default=0):
    try:
        if value is None or value == "" or value == "ground":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def readsb_to_aircraft(ac: dict) -> dict | None:
    """Map a readsb-style ADS-B record (adsb.lol/adsb.fi/airplanes.live-like) to Aircraft."""
    lat = ac.get("lat")
    lon = ac.get("lon")
    if lat is None or lon is None:
        return None
    hex_id = str(ac.get("hex") or ac.get("icao") or ac.get("icao24") or "").strip().lower()
    flight = str(ac.get("flight") or ac.get("callsign") or "").strip()
    reg = str(ac.get("r") or ac.get("reg") or "").strip()
    flight_id = flight or reg or hex_id
    if not flight_id:
        return None
    alt_baro = ac.get("alt_baro")
    on_ground = bool(ac.get("on_ground") or ac.get("onGround") or alt_baro == "ground")
    altitude_ft = 0 if on_ground else round(_num(alt_baro if alt_baro != "ground" else None, _num(ac.get("alt_geom"))))
    heading = round(_num(ac.get("track"), _num(ac.get("true_heading"), _num(ac.get("mag_heading"))))) % 360
    speed_kts = round(_num(ac.get("gs"), _num(ac.get("tas"), _num(ac.get("ias")))))
    aircraft_type = str(ac.get("t") or ac.get("type") or ac.get("desc") or "").strip()
    return {
        "flightId": flight_id,
        "icao24": hex_id or flight_id,
        "airline": "",
        "aircraft": aircraft_type,
        "source": "",
        "destination": "",
        "latitude": round(float(lat), 6),
        "longitude": round(float(lon), 6),
        "altitude": max(0, int(altitude_ft)),
        "heading": int(heading),
        "speed": max(0, int(speed_kts)),
        "progress": 0.0,
        "departure": "",
        "eta": "",
        "onGround": on_ground,
        "callsign": flight,  # <-- include callsign for route enrichment
    }


async def fetch_opensky(client: httpx.AsyncClient) -> dict[str, dict] | None:
    # Without credentials, query anonymously rather than failing on the token call.
    token = None
    if OPENSKY_CLIENT_ID and OPENSKY_CLIENT_SECRET:
        token = await get_access_token(client)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = await client.get(OPENSKY_URL, headers=headers)
    resp.raise_for_status()
    states = resp.json().get("states", []) or []
    fleet_out: dict[str, dict] = {}
    for state in states:
        ac = opensky_to_aircraft(state)
        if ac:
            fleet_out[ac["icao24"]] = ac
    return fleet_out


async def fetch_readsb(client: httpx.AsyncClient, url: str, label: str) -> dict[str, dict] | None:
    if not url:
        return None
    fleet_out: dict[str, dict] = {}
    errors = []
    for index, one_url in enumerate(u.strip() for u in url.split(",") if u.strip()):
        if index:
            await asyncio.sleep(ADSB_REQUEST_GAP_SEC)
        try:
            resp = await client.get(one_url)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # one bad region shouldn't drop the rest
            errors.append(str(exc))
            continue
        records = []
        if isinstance(data, list):
            records = data
        elif isinstance(data, dict):
            for key in ("ac", "aircraft", "states"):
                val = data.get(key)
                if isinstance(val, list):
                    records = val
                    break
        for rec in records:
            if isinstance(rec, dict):
                ac = readsb_to_aircraft(rec)
                if ac:
                    fleet_out[ac["icao24"]] = ac
    if not fleet_out:
        log.warning("%s returned no usable aircraft %s", label, errors[:1])
        return None
    return fleet_out


async def poll_flights():
    """Poll OpenSky first, then configured ADS-B fallbacks, and broadcast snapshots."""
    log.info(
        "Flight poller started (primary=OpenSky, fallbacks=adsb.lol,adsb.fi%s)",
        ",airplanes.live(opt-in)" if AIRPLANES_LIVE_URL else "",
    )
    backoff = BASE_POLL_INTERVAL_SEC
    opensky_retry_at = 0.0
    sources = [
        ("OpenSky", lambda c: fetch_opensky(c)),
        ("adsb.lol", lambda c: fetch_readsb(c, ADSB_LOL_URL, "adsb.lol")),
        ("adsb.fi", lambda c: fetch_readsb(c, ADSB_FI_URL, "adsb.fi")),
    ]
    if AIRPLANES_LIVE_URL:
        sources.append(("airplanes.live", lambda c: fetch_readsb(c, AIRPLANES_LIVE_URL, "airplanes.live")))

    async with httpx.AsyncClient(timeout=20.0, headers={"Accept": "application/json"}) as client:
        # No initial delay — first poll immediate for fast startup
        while True:
            new_fleet: dict[str, dict] | None = None
            used_source = None
            errors = []
            for name, fetcher in sources:
                if name == "OpenSky" and time.monotonic() < opensky_retry_at:
                    continue
                try:
                    result = await fetcher(client)
                    if result:
                        new_fleet = result
                        used_source = name
                        break
                    errors.append(f"{name}: empty")
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
                    if name == "OpenSky":
                        opensky_retry_at = time.monotonic() + OPENSKY_COOLDOWN_SEC
                        log.warning("OpenSky fetch failed, trying fallbacks: %s", exc)
                    else:
                        log.warning("%s fetch failed: %s", name, exc)

            if new_fleet and used_source:
                fleet.clear()
                fleet.update(new_fleet)
                enrich_routes_static(fleet)
                payload = {
                    "type": "fleet",
                    "ts": datetime.now(tz=UTC).isoformat(),
                    "count": len(fleet),
                    "source": used_source,
                    "aircraft": list(fleet.values()),
                }
                message = json.dumps(payload)
                dead = []
                for ws in list(clients):
                    try:
                        await ws.send_text(message)
                    except Exception:
                        dead.append(ws)
                for ws in dead:
                    clients.discard(ws)
                # Adaptive interval: fast for fallbacks, slow for OpenSky
                if used_source == "OpenSky":
                    backoff = OPENSKY_POLL_INTERVAL_SEC
                else:
                    backoff = FALLBACK_POLL_INTERVAL_SEC
                log.info("Polled %s: %d aircraft, %d clients", used_source, len(fleet), len(clients))
            else:
                log.warning("All flight sources failed: %s", "; ".join(errors) or "unknown")
                backoff = min(max(backoff * 2, BASE_POLL_INTERVAL_SEC), MAX_POLL_INTERVAL_SEC)

            await asyncio.sleep(backoff)


@app.on_event("startup")
async def startup():
    if not OPENSKY_CLIENT_ID or not OPENSKY_CLIENT_SECRET:
        log.warning(
            "OPENSKY_CLIENT_ID or OPENSKY_CLIENT_SECRET is not set — polling OpenSky unauthenticated "
            "(rate-limited). Set both env vars for authenticated access."
        )
    # Keep a reference so the task can't be garbage-collected mid-run.
    app.state.poller = asyncio.create_task(poll_flights())


@app.websocket("/ws/flights")
async def flights_ws(websocket: WebSocket):
    await websocket.accept()
    clients.add(websocket)
    log.info("WS client connected (%d total)", len(clients))
    try:
        # Send latest snapshot immediately
        if fleet:
            payload = {
                "type": "fleet",
                "ts": datetime.now(tz=UTC).isoformat(),
                "count": len(fleet),
                "aircraft": list(fleet.values()),
            }
            await websocket.send_text(json.dumps(payload))
        while True:
            await websocket.receive_text()  # keepalive / ignore client messages
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(websocket)
        log.info("WS client disconnected (%d total)", len(clients))


@app.get("/api/flights")
async def flights_rest():
    return {
        "ts": datetime.now(tz=UTC).isoformat(),
        "count": len(fleet),
        "aircraft": list(fleet.values()),
    }


# Serve the built Angular frontend
# Static files first (assets, index.html for root). Mount at root with html=True.
# A clean clone has no build output, so mount a placeholder route instead of 404ing.
if FRONTEND_BUILT:
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="static")
else:

    @app.get("/")
    async def frontend_not_built():
        return FileResponse(PLACEHOLDER_HTML)

# Middleware: on 404 for non-asset/API paths, serve index.html (SPA fallback)
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse


class SPAMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if response.status_code == 404:
            path = request.url.path.lstrip("/")
            # Skip API, WS, and asset paths — let them 404
            if path.startswith(("api/", "ws/", "chunk-", "main-", "polyfills-", "styles-", "logo.", "markers/", "favicon.", "assets/", "models/", "textures/", "aircraft/", "3d-models/")):
                return response
            # Serve index.html for client-side routes
            if FRONTEND_BUILT:
                return FileResponse(FRONTEND_INDEX)
            return FileResponse(PLACEHOLDER_HTML)
        return response

app.add_middleware(SPAMiddleware)

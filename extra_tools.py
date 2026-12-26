"""Starts the upstream garmin-mcp server with five extra read-only tools.

lookup_barcode reads a product from Open Food Facts (ODbL,
https://world.openfoodfacts.org); only the barcode is sent there.
search_products finds products by name in Open Food Facts; only the search words are
sent there.
get_weather reads a forecast from Open-Meteo (CC BY 4.0, free for
non-commercial use, https://open-meteo.com); only the coordinates are sent there.
get_activity_track reads the GPS track of an activity from Garmin Connect.
get_webcam reads the current picture of a camera on www.foto-webcam.eu, whose terms
allow showing it if a click on it opens the camera's page.
"""

import asyncio
import base64
import json
import re

import garmin_mcp
import httpx
from garmin_mcp import nutrition
from mcp.types import ToolAnnotations

URL = "https://world.openfoodfacts.org/api/v2/product/{}.json"
FIELDS = "product_name,product_name_de,brands,quantity,serving_quantity,nutriments"
HEADERS = {"User-Agent": "garmin-mcp-remote/barcode (https://github.com/HackerJohann/garmin-mcp-remote)"}

# our name -> (Open Food Facts name, factor). Open Food Facts stores grams per 100 g.
NUTRIENTS = {
    "kcal": ("energy-kcal", 1),
    "protein": ("proteins", 1),
    "carbs": ("carbohydrates", 1),
    "fat": ("fat", 1),
    "fiber": ("fiber", 1),
    "salt": ("salt", 1),
    "omega3": ("omega-3-fat", 1),
    "calcium": ("calcium", 1000),
    "iron": ("iron", 1000),
    "zinc": ("zinc", 1000),
    "magnesium": ("magnesium", 1000),
    "vit_c": ("vitamin-c", 1000),
    "vit_e": ("vitamin-e", 1000),
    "vit_d": ("vitamin-d", 1_000_000),
    "b12": ("vitamin-b12", 1_000_000),
    "iodine": ("iodine", 1_000_000),
}


SEARCH_URL = "https://search.openfoodfacts.org/search"


def search_query(words, country="en:germany"):
    """Every word has to be in the name (as a word or its start) or in the brand.

    Brands are stored as exact tags such as xx:billie-green or xx:Billie Green, so
    they need wildcards, which are case-sensitive.
    """
    parts = []
    for word in words:
        brand = [re.sub(r"[^a-zA-Z0-9]", "?", w) for w in (word, word.capitalize(), word.upper())]
        options = [word, f"product_name:{word}*"] + [f"brands:*{b}*" for b in dict.fromkeys(brand)]
        parts.append("(" + " OR ".join(options) + ")")
    if country:
        parts.append(f'countries:"{country}"')
    return " AND ".join(parts)


def parse_search(payload, words, limit):
    """Products with a name and kcal, each name and brand once, best word match first."""
    out, seen = [], set()
    for product in payload.get("hits") or []:
        item = product_fields(str(product.get("code") or ""), product)
        key = (item["name"].lower(), item["brand"].lower())
        if not item["name"] or "kcal" not in item["per_100g"] or key in seen:
            continue
        seen.add(key)
        out.append(item)
    out.sort(key=lambda i: -sum(w in f"{i['name']} {i['brand']}".lower() for w in words))
    return out[:limit]


async def search_products(query: str, limit: int = 15) -> str:
    """Search packaged foods by product or brand name in Open Food Facts.

    Returns products with barcode, name, brand, package size and nutrients per
    100 g in the same units as lookup_barcode. scope is "germany", or "world" when
    nothing sold in Germany matched.

    Args:
        query: Product or brand name, at least 3 characters
        limit: Number of products to return, 1 to 30
    """
    # only words: the search service reads other characters as query syntax
    words = re.findall(r"[^\W_]+", query.lower())[:6]
    if len("".join(words)) < 3:
        return json.dumps({"error": "query must have at least 3 characters"})
    limit = max(1, min(int(limit), 30))
    try:
        async with httpx.AsyncClient(timeout=15, headers=HEADERS, follow_redirects=True) as client:
            for scope, country in (("germany", "en:germany"), ("world", None)):
                params = {
                    "q": search_query(words, country),
                    "langs": "de,en",
                    "page_size": 50,
                    "fields": "code," + FIELDS,
                }
                response = await client.get(SEARCH_URL, params=params)
                response.raise_for_status()
                products = parse_search(response.json(), words, limit)
                if products:
                    break
        return json.dumps({"scope": scope, "products": products}, ensure_ascii=False)
    except httpx.HTTPStatusError as exc:
        problem = f"HTTP {exc.response.status_code} {exc.response.text[:300]}"
    except (httpx.HTTPError, ValueError) as exc:
        problem = type(exc).__name__
    return json.dumps({"error": "Open Food Facts request failed: " + problem})


WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
DAILY = (
    "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
    "precipitation_sum,snowfall_sum,wind_speed_10m_max,sunrise,sunset"
)
HOURLY = "temperature_2m,precipitation_probability,precipitation,wind_speed_10m"


async def get_weather(latitude: float, longitude: float, days: int = 4) -> str:
    """Daily and hourly weather forecast for a place, from Open-Meteo.

    Times are local to Europe/Berlin. Temperatures in °C, rain in mm, snow in cm,
    wind in km/h, probability in percent.

    Args:
        latitude: Latitude in degrees
        longitude: Longitude in degrees
        days: Number of forecast days, 1 to 7
    """
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return json.dumps({"error": "coordinates out of range"})
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "forecast_days": max(1, min(int(days), 7)),
        "timezone": "Europe/Berlin",
        "daily": DAILY,
        "hourly": HOURLY,
    }
    try:
        async with httpx.AsyncClient(timeout=15, headers=HEADERS) as client:
            response = await client.get(WEATHER_URL, params=params)
        response.raise_for_status()
        data = response.json()
        return json.dumps({"daily": data.get("daily"), "hourly": data.get("hourly")})
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"Open-Meteo request failed: {type(exc).__name__}"})


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_product(code, payload):
    product = payload.get("product") if payload.get("status") == 1 else None
    if not product:
        return {"found": False, "barcode": code}
    return {"found": True, **product_fields(code, product)}


def product_fields(code, product):
    values = product.get("nutriments") or {}
    per_100g = {}
    for name, (source, factor) in NUTRIENTS.items():
        amount = _number(values.get(source + "_100g"))
        if amount is not None:
            per_100g[name] = round(amount * factor, 3)
    brands = product.get("brands") or ""
    return {
        "barcode": code,
        "name": product.get("product_name_de") or product.get("product_name") or "",
        "brand": ", ".join(brands) if isinstance(brands, list) else brands,
        "quantity": product.get("quantity") or "",
        "serving_g": _number(product.get("serving_quantity")),
        "per_100g": per_100g,
    }


async def lookup_barcode(barcode: str) -> str:
    """Look up a packaged food by its EAN/UPC barcode in Open Food Facts.

    Returns name, brand, package size and nutrients per 100 g (kcal; protein,
    carbs, fat, fiber, salt, omega3 in g; minerals and vitamins C and E in mg;
    vit_d, b12, iodine in µg). Missing nutrients are omitted.

    Args:
        barcode: The digits printed under the barcode (8 to 14 digits)
    """
    code = re.sub(r"\s", "", barcode)
    if not re.fullmatch(r"\d{8,14}", code):
        return json.dumps({"error": "barcode must be 8 to 14 digits"})
    try:
        async with httpx.AsyncClient(timeout=15, headers=HEADERS, follow_redirects=True) as client:
            response = await client.get(URL.format(code), params={"fields": FIELDS})
        if response.status_code == 404:
            return json.dumps({"found": False, "barcode": code})
        response.raise_for_status()
        return json.dumps(parse_product(code, response.json()), ensure_ascii=False)
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"Open Food Facts request failed: {type(exc).__name__}"})


def parse_track(details: dict, max_points: int) -> dict:
    """Thin the GPS samples of a Garmin activity-details response to max_points."""
    index = {d.get("key"): d.get("metricsIndex") for d in details.get("metricDescriptors") or []}
    lat, lon, ele = (index.get(k) for k in ("directLatitude", "directLongitude", "directElevation"))
    samples = []
    if lat is not None and lon is not None:
        for row in details.get("activityDetailMetrics") or []:
            values = row.get("metrics") or []
            if len(values) > max(lat, lon) and values[lat] is not None and values[lon] is not None:
                height = values[ele] if ele is not None and len(values) > ele else None
                samples.append((values[lat], values[lon], height))
    if not samples:
        for point in (details.get("geoPolylineDTO") or {}).get("polyline") or []:
            if point.get("lat") is not None and point.get("lon") is not None:
                samples.append((point["lat"], point["lon"], point.get("altitude")))
    if not samples:
        return {"found": False}
    step = max(1, -(-len(samples) // max_points))
    keep = samples[::step]
    if keep[-1] != samples[-1]:
        keep.append(samples[-1])
    heights = [s for s in samples if s[2] is not None]
    top = max(heights, key=lambda s: s[2]) if heights else None
    return {
        "found": True,
        "points": [[round(a, 5), round(b, 5)] for a, b, _ in keep],
        "high": {"lat": round(top[0], 5), "lon": round(top[1], 5), "elevation_m": round(top[2])}
        if top
        else None,
    }


async def get_activity_track(activity_id: int, max_points: int = 200) -> str:
    """GPS track of an activity as a thinned list of [latitude, longitude] pairs.

    Also returns the highest recorded point. found is false for activities
    without GPS data.

    Args:
        activity_id: Garmin activity ID
        max_points: Number of track points to return, 20 to 1000
    """
    try:
        details = await asyncio.to_thread(
            nutrition.garmin_client.get_activity_details, str(int(activity_id)), 2000, 2000
        )
        track = parse_track(details or {}, max(20, min(int(max_points), 1000)))
        return json.dumps({"activity_id": int(activity_id), **track})
    except Exception as exc:
        return json.dumps({"error": f"Garmin track request failed: {type(exc).__name__}"})


WEBCAM_PAGE = "https://www.foto-webcam.eu/webcam/{}/"
WEBCAM_MAX_BYTES = 600_000


async def get_webcam(camera: str) -> str:
    """Current picture of a mountain webcam on www.foto-webcam.eu, as base64 JPEG.

    Show the picture uncropped and link it to page, the camera's own page.

    Args:
        camera: Name of the camera in its address, for example zugspitze
    """
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", camera) or len(camera) > 40:
        return json.dumps({"error": "camera must be a name such as zugspitze"})
    page = WEBCAM_PAGE.format(camera)
    try:
        async with httpx.AsyncClient(timeout=15, headers=HEADERS) as client:
            response = await client.get(page + "current/720.jpg")
        response.raise_for_status()
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"foto-webcam.eu request failed: {type(exc).__name__}"})
    picture = response.content
    if not picture.startswith(b"\xff\xd8") or len(picture) > WEBCAM_MAX_BYTES:
        return json.dumps({"error": "foto-webcam.eu sent no usable picture"})
    return json.dumps(
        {
            "camera": camera,
            "page": page,
            "taken": response.headers.get("last-modified"),
            "mime_type": "image/jpeg",
            "data": base64.b64encode(picture).decode(),
        }
    )


_register_nutrition = nutrition.register_tools


def _register_with_extras(app):
    app = _register_nutrition(app)
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
    app.tool(annotations=read_only)(lookup_barcode)
    app.tool(annotations=read_only)(search_products)
    app.tool(annotations=read_only)(get_weather)
    app.tool(annotations=read_only)(get_activity_track)
    app.tool(annotations=read_only)(get_webcam)
    return app


nutrition.register_tools = _register_with_extras

if __name__ == "__main__":
    garmin_mcp.main()

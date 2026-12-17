#!/usr/bin/env python3
"""
Weather Agent
-------------
Open-Meteo (no API key)  ->  Groq LLM (travel guidance)  ->  clean table-based email.

Setup:
    pip install requests
Setup
1. Install dependencies:
   pip install -r requirements.txt

2. Create a .env file.
3. Add your API key and email credentials
   to the .env file.
4. Run: python weather_agent.py

Run:
    python weather_agent.py              # fetch -> LLM -> send email
    python weather_agent.py --dry-run    # fetch -> LLM -> save weather_email.html (no email)
    python weather_agent.py --demo       # no network, sample data, saves weather_email.html
"""

import argparse
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

# ----------------------------------------------------------------------------
# CONFIG  (edit the coordinates to your exact place)
# ----------------------------------------------------------------------------
LATITUDE = 11.0168          # <-- your latitude
LONGITUDE = 76.9558         # <-- your longitude
PLACE_NAME = "Asia/Kolkata"  # label shown in the email
from dotenv import load_dotenv

load_dotenv()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
EMAIL_USER = os.environ.get("EMAIL_USER", "").strip()
EMAIL_PASS = os.environ.get("EMAIL_PASS", "").strip()
EMAIL_TO = os.environ.get("EMAIL_TO", "").strip()
NEWS_API_KEY = os.environ.get("NEWS_API_KEY", "").strip()
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))

GROQ_BASE = "https://api.groq.com/openai/v1"
# Preferred order. The agent also asks Groq which models are live and probes each
# one with a tiny request before using it, so retired models are skipped automatically.
PREFERRED_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.6-27b",
]
NON_CHAT_HINTS = ("whisper", "tts", "orpheus", "guard", "safeguard", "embed", "compound")

HTTP_TIMEOUT = 30

# ----------------------------------------------------------------------------
# 1. WEATHER  (Open-Meteo, open source, no key)
# ----------------------------------------------------------------------------
WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Light showers", 81: "Showers", 82: "Violent showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm, hail", 99: "Severe thunderstorm, hail",
}


def wmo(code):
    return WMO.get(int(code), f"Code {code}") if code is not None else "n/a"


def _fetch_wttr_fallback():
    """Fallback to wttr.in when Open-Meteo is temporarily unavailable (e.g. 503)."""
    r = requests.get(
        f"https://wttr.in/{LATITUDE},{LONGITUDE}",
        params={"format": "j1"},
        headers={"User-Agent": "WeatherAgent/1.0"},
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    cur = (data.get("current_condition") or [{}])[0]
    days_raw = data.get("weather") or []
    now_str = datetime.now().strftime("%Y-%m-%dT%H:%M")

    hourly_time, hourly_temp, hourly_feels, hourly_prob, hourly_rain, hourly_code, hourly_wind, hourly_uv, hourly_vis = (
        [], [], [], [], [], [], [], [], []
    )
    daily_time, daily_code, daily_max, daily_min, daily_rain, daily_prob, daily_uv, daily_sr, daily_ss, daily_wind = (
        [], [], [], [], [], [], [], [], [], []
    )

    for day in days_raw[:2]:
        date_str = day.get("date", datetime.now().strftime("%Y-%m-%d"))
        daily_time.append(date_str)
        daily_max.append(float(day.get("maxtempC", 0)))
        daily_min.append(float(day.get("mintempC", 0)))
        daily_uv.append(float(day.get("uvIndex", 0)))
        astro = (day.get("astronomy") or [{}])[0]
        daily_sr.append(f"{date_str}T{astro.get('sunrise', '06:00')}")
        daily_ss.append(f"{date_str}T{astro.get('sunset', '18:00')}")

        h_list = day.get("hourly") or []
        probs = [int(h.get("chanceofrain", 0)) for h in h_list]
        rains = [float(h.get("precipMM", 0)) for h in h_list]
        winds = [float(h.get("windspeedKmph", 0)) for h in h_list]
        daily_prob.append(max(probs) if probs else 0)
        daily_rain.append(round(sum(rains), 1))
        daily_wind.append(max(winds) if winds else 0)
        daily_code.append(0)

        for h in h_list:
            hhmm = f"{int(h.get('time', 0)):04d}"
            hourly_time.append(f"{date_str}T{hhmm[:2]}:{hhmm[2:]}")
            hourly_temp.append(float(h.get("tempC", 0)))
            hourly_feels.append(float(h.get("FeelsLikeC", 0)))
            hourly_prob.append(int(h.get("chanceofrain", 0)))
            hourly_rain.append(float(h.get("precipMM", 0)))
            hourly_code.append(0)
            hourly_wind.append(float(h.get("windspeedKmph", 0)))
            hourly_uv.append(float(h.get("uvIndex", 0)))
            hourly_vis.append(float(h.get("visibility", 10)) * 1000)

    return {
        "timezone": "Local",
        "current": {
            "time": now_str,
            "temperature_2m": float(cur.get("temp_C", 0)),
            "apparent_temperature": float(cur.get("FeelsLikeC", 0)),
            "relative_humidity_2m": int(cur.get("humidity", 0)),
            "precipitation": float(cur.get("precipMM", 0)),
            "weather_code": 0,
            "cloud_cover": int(cur.get("cloudcover", 0)),
            "wind_speed_10m": float(cur.get("windspeedKmph", 0)),
            "wind_gusts_10m": float(cur.get("WindGustKmph", cur.get("windspeedKmph", 0))),
            "is_day": 1,
        },
        "hourly": {
            "time": hourly_time,
            "temperature_2m": hourly_temp,
            "apparent_temperature": hourly_feels,
            "precipitation_probability": hourly_prob,
            "precipitation": hourly_rain,
            "weather_code": hourly_code,
            "wind_speed_10m": hourly_wind,
            "uv_index": hourly_uv,
            "visibility": hourly_vis,
        },
        "daily": {
            "time": daily_time,
            "weather_code": daily_code,
            "temperature_2m_max": daily_max,
            "temperature_2m_min": daily_min,
            "precipitation_sum": daily_rain,
            "precipitation_probability_max": daily_prob,
            "uv_index_max": daily_uv,
            "sunrise": daily_sr,
            "sunset": daily_ss,
            "wind_speed_10m_max": daily_wind,
        },
    }


def fetch_weather():
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "timezone": "auto",
        "forecast_days": 2,
        "current": ",".join([
            "temperature_2m", "apparent_temperature", "relative_humidity_2m",
            "precipitation", "weather_code", "cloud_cover",
            "wind_speed_10m", "wind_gusts_10m", "is_day",
        ]),
        "hourly": ",".join([
            "temperature_2m", "apparent_temperature", "precipitation_probability",
            "precipitation", "weather_code", "wind_speed_10m", "uv_index", "visibility",
        ]),
        "daily": ",".join([
            "weather_code", "temperature_2m_max", "temperature_2m_min",
            "precipitation_sum", "precipitation_probability_max",
            "uv_index_max", "sunrise", "sunset", "wind_speed_10m_max",
        ]),
    }
    last_exc = None
    for attempt in range(3):
        try:
            r = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=HTTP_TIMEOUT)
            if r.status_code in (429, 500, 502, 503, 504):
                last_exc = requests.HTTPError(f"{r.status_code} {r.reason}", response=r)
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue

    print(f"[warn] Open-Meteo unavailable ({last_exc}); falling back to wttr.in", file=sys.stderr)
    return _fetch_wttr_fallback()


def fetch_air_quality():
    try:
        r = requests.get(
            "https://air-quality-api.open-meteo.com/v1/air-quality",
            params={
                "latitude": LATITUDE, "longitude": LONGITUDE,
                "current": "us_aqi,pm2_5,pm10", "timezone": "auto",
            },
            timeout=HTTP_TIMEOUT,
        )
        r.raise_for_status()
        return r.json().get("current", {})
    except Exception as exc:  # air quality is a bonus, never fatal
        print(f"[warn] air quality unavailable: {exc}", file=sys.stderr)
        return {}


def aqi_label(aqi):
    if aqi is None:
        return "n/a"
    for limit, label in [(50, "Good"), (100, "Moderate"), (150, "Unhealthy for sensitive groups"),
                         (200, "Unhealthy"), (300, "Very unhealthy")]:
        if aqi <= limit:
            return label
    return "Hazardous"


def build_snapshot(raw, aq):
    """Reduce the raw API output to a compact, clean structure used by the LLM and the email."""
    cur, hourly, daily = raw["current"], raw["hourly"], raw["daily"]
    units = raw.get("current_units", {})

    start = cur["time"][:13] + ":00"
    idx = next((i for i, t in enumerate(hourly["time"]) if t >= start), 0)
    rows = []
    for i in range(idx, min(idx + 12, len(hourly["time"])), 2):  # next 12h, every 2h
        rows.append({
            "time": hourly["time"][i][11:16],
            "temp_c": hourly["temperature_2m"][i],
            "feels_c": hourly["apparent_temperature"][i],
            "rain_prob_pct": hourly["precipitation_probability"][i],
            "rain_mm": hourly["precipitation"][i],
            "wind_kmh": hourly["wind_speed_10m"][i],
            "uv": hourly["uv_index"][i],
            "condition": wmo(hourly["weather_code"][i]),
        })

    days = []
    for i in range(len(daily["time"])):
        days.append({
            "date": daily["time"][i],
            "condition": wmo(daily["weather_code"][i]),
            "max_c": daily["temperature_2m_max"][i],
            "min_c": daily["temperature_2m_min"][i],
            "rain_mm": daily["precipitation_sum"][i],
            "rain_prob_pct": daily["precipitation_probability_max"][i],
            "uv_max": daily["uv_index_max"][i],
            "wind_max_kmh": daily["wind_speed_10m_max"][i],
            "sunrise": daily["sunrise"][i][11:16],
            "sunset": daily["sunset"][i][11:16],
        })

    return {
        "place": PLACE_NAME,
        "latitude": raw.get("latitude", LATITUDE),
        "longitude": raw.get("longitude", LONGITUDE),
        "timezone": raw.get("timezone"),
        "elevation_m": raw.get("elevation"),
        "generated_at": cur["time"].replace("T", " "),
        "now": {
            "condition": wmo(cur.get("weather_code")),
            "temp_c": cur.get("temperature_2m"),
            "feels_c": cur.get("apparent_temperature"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "rain_mm": cur.get("precipitation"),
            "cloud_pct": cur.get("cloud_cover"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "gust_kmh": cur.get("wind_gusts_10m"),
            "is_day": bool(cur.get("is_day")),
            "aqi_us": aq.get("us_aqi"),
            "aqi_label": aqi_label(aq.get("us_aqi")),
            "pm2_5": aq.get("pm2_5"),
            "units_wind": units.get("wind_speed_10m", "km/h"),
        },
        "next_hours": rows,
        "days": days,
    }


# ----------------------------------------------------------------------------
# 2. LLM  (Groq) - discover + probe working models, then ask for guidance
# ----------------------------------------------------------------------------
def groq_headers():
    return {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}


def list_groq_models():
    r = requests.get(f"{GROQ_BASE}/models", headers=groq_headers(), timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return [m["id"] for m in r.json().get("data", []) if m.get("active", True)]


def chat(model, messages, json_mode=False, max_tokens=3000):
    body = {"model": model, "messages": messages, "temperature": 0.3,
            "max_completion_tokens": max_tokens}
    if model.startswith("openai/gpt-oss"):
        body["reasoning_effort"] = "low"
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = requests.post(f"{GROQ_BASE}/chat/completions", headers=groq_headers(),
                      json=body, timeout=60)
    if r.status_code == 400 and json_mode:  # model may not support JSON mode -> retry plain
        body.pop("response_format", None)
        r = requests.post(f"{GROQ_BASE}/chat/completions", headers=groq_headers(),
                          json=body, timeout=60)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"] or ""


def pick_working_model():
    """Ask Groq what is live, then probe candidates with a 1-line request. First success wins."""
    live = list_groq_models()
    print(f"[groq] {len(live)} active models reported")
    chat_models = [m for m in live if not any(h in m.lower() for h in NON_CHAT_HINTS)]
    candidates = [m for m in PREFERRED_MODELS if m in live]
    candidates += [m for m in chat_models if m not in candidates]
    if not candidates:
        raise RuntimeError("No usable chat model found on Groq for this key.")

    for model in candidates:
        try:
            out = chat(model, [{"role": "user", "content": "Reply with the single word: ok"}],
                       max_tokens=200)
            if out.strip():
                print(f"[groq] using model: {model}")
                return model
        except Exception as exc:
            print(f"[groq] {model} failed probe: {exc}", file=sys.stderr)
    raise RuntimeError("All Groq candidate models failed the probe.")


SYSTEM_PROMPT = """You are a practical local travel and weather assistant.
You receive real, current weather data (Open-Meteo) for the user's exact coordinates.
Use ONLY that data. Do not invent numbers. Temperatures are in Celsius, wind in km/h.
Give concrete, short, useful guidance for someone about to head outside.

Return ONLY a JSON object with exactly these keys:
{
  "headline": "one short line summarising the day",
  "summary": "2-3 sentences on what to expect today and the next few hours",
  "umbrella": {"needed": true/false, "advice": "short reason, mention timing if rain is expected"},
  "transport": {
    "recommendation": "car | bike | walk | public transport",
    "car": "car prep tips (visibility, wipers, tyre grip, flooded roads, heat, AC, etc.)",
    "bike": "two-wheeler tips (rain, gusts, grip, helmet/visor, rain gear, heat)"
  },
  "clothing": "what to wear",
  "health": "heat, UV, humidity, hydration, air quality advice",
  "best_time_to_go_out": "best window from the hourly data, with times",
  "things_to_carry": ["short item", "short item"],
  "cautions": ["short warning if any, else empty list"]
}
No markdown, no extra keys, no text outside the JSON."""


def extract_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if m:
            return json.loads(m.group(0))
        raise


def get_guidance(snapshot):
    model = pick_working_model()
    payload = json.dumps(snapshot, ensure_ascii=False)
    out = chat(model, [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Weather data:\n{payload}"},
    ], json_mode=True)
    data = extract_json(out)
    data["_model"] = model
    return data


def fallback_guidance(snapshot, reason):
    """Simple rule-based advice so the email still goes out if the LLM is unavailable."""
    today = snapshot["days"][0]
    wet = (today["rain_prob_pct"] or 0) >= 40 or (today["rain_mm"] or 0) >= 1
    return {
        "headline": f"{today['condition']}, {today['min_c']} to {today['max_c']} C",
        "summary": "LLM guidance was unavailable, so this is a basic rule-based summary.",
        "umbrella": {"needed": wet, "advice": f"Rain chance up to {today['rain_prob_pct']}% today."},
        "transport": {"recommendation": "car" if wet else "bike",
                      "car": "Drive carefully on wet roads." if wet else "No special prep needed.",
                      "bike": "Avoid if heavy rain." if wet else "Good conditions."},
        "clothing": "Dress for the temperature range shown.",
        "health": f"UV peaks at {today['uv_max']}. Stay hydrated.",
        "best_time_to_go_out": "See the hourly table.",
        "things_to_carry": ["Water"] + (["Umbrella"] if wet else []),
        "cautions": [f"LLM unavailable: {reason}"],
        "_model": "rule-based fallback",
    }


# ----------------------------------------------------------------------------
# 3. EMAIL TEMPLATE  (clean, table based, soft colours)
# ----------------------------------------------------------------------------
C = {
    "page": "#f3f5f7", "card": "#ffffff", "line": "#dfe4ea", "head": "#eef2f6",
    "text": "#44505c", "muted": "#7b8794", "accent": "#5f7d95", "soft": "#f8fafb",
}
FONT = "font-family:'Segoe UI',Helvetica,Arial,sans-serif;"


def e(v):
    return html.escape("" if v is None else str(v))


def section(title, inner):
    return f"""
<tr><td style="padding:22px 28px 0 28px;">
  <div style="{FONT}font-size:12px;letter-spacing:1px;text-transform:uppercase;color:{C['accent']};padding-bottom:8px;">{e(title)}</div>
  {inner}
</td></tr>"""


def kv_table(rows):
    body = ""
    for i, (k, v) in enumerate(rows):
        bg = C["soft"] if i % 2 else C["card"]
        body += (f'<tr style="background:{bg};">'
                 f'<td style="{FONT}font-size:13px;color:{C["muted"]};padding:10px 12px;width:34%;'
                 f'border-bottom:1px solid {C["line"]};vertical-align:top;">{e(k)}</td>'
                 f'<td style="{FONT}font-size:14px;color:{C["text"]};padding:10px 12px;'
                 f'border-bottom:1px solid {C["line"]};vertical-align:top;">{v}</td></tr>')
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border:1px solid {C["line"]};border-collapse:collapse;">{body}</table>')


def grid_table(headers, rows):
    th = "".join(f'<th align="left" style="{FONT}font-size:12px;font-weight:600;color:{C["muted"]};'
                 f'padding:9px 10px;background:{C["head"]};border-bottom:1px solid {C["line"]};">{e(h)}</th>'
                 for h in headers)
    trs = ""
    for i, row in enumerate(rows):
        bg = C["soft"] if i % 2 else C["card"]
        tds = "".join(f'<td style="{FONT}font-size:13px;color:{C["text"]};padding:9px 10px;'
                      f'border-bottom:1px solid {C["line"]};">{e(c)}</td>' for c in row)
        trs += f'<tr style="background:{bg};">{tds}</tr>'
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border:1px solid {C["line"]};border-collapse:collapse;">'
            f'<tr>{th}</tr>{trs}</table>')


def yes_no(flag):
    return "Yes, carry one" if flag else "Not needed"


def reverse_geocode_place():
    """Resolve coordinates to a readable city/state label for display and local news."""
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": LATITUDE, "lon": LONGITUDE, "format": "json", "zoom": 10},
            headers={"User-Agent": "WeatherAgent/1.0"},
            timeout=6,
        )
        if r.status_code == 200:
            addr = r.json().get("address") or {}
            city = addr.get("city") or addr.get("town") or addr.get("county") or addr.get("state_district") or ""
            state = addr.get("state") or ""
            country = addr.get("country") or ""
            parts = [p for p in (city, state, country) if p]
            if parts:
                return ", ".join(parts), (city or state or country)
    except Exception:
        pass
    return PLACE_NAME, PLACE_NAME


def _fetch_newsapi_items(endpoint, params, count=2):
    """Fetch news articles from NewsAPI.org using NEWS_API_KEY."""
    r = requests.get(
        f"https://newsapi.org/v2/{endpoint}",
        params={**params, "pageSize": count, "apiKey": NEWS_API_KEY},
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    articles = r.json().get("articles") or []
    items = []
    for art in articles[:count]:
        title = (art.get("title") or "").strip()
        if not title or title == "[Removed]":
            continue
        items.append({
            "title": title,
            "description": (art.get("description") or "").strip(),
            "link": (art.get("url") or "").strip(),
            "pubDate": (art.get("publishedAt") or "").replace("T", " ").replace("Z", " UTC").strip(),
            "source": ((art.get("source") or {}).get("name") or "").strip(),
        })
    return items


def _fetch_rss_items(url, count=2):
    """Fetch top news items from an RSS feed URL (fallback when NEWS_API_KEY is unset)."""
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        r.raise_for_status()
        root = ET.fromstring(r.text)
        items = []
        for item in root.findall(".//item")[:count]:
            source_el = item.find("source")
            title = (item.findtext("title") or "").strip()
            if not title:
                continue
            items.append({
                "title": title,
                "description": "",
                "link": (item.findtext("link") or "").strip(),
                "pubDate": (item.findtext("pubDate") or "").strip(),
                "source": (source_el.text or "").strip() if source_el is not None else "",
            })
        return items
    except Exception as exc:
        print(f"[warn] news RSS fetch failed ({url}): {exc}", file=sys.stderr)
        return []


def fetch_news(local_query, count=2):
    """Fetch `count` local news and `count` international news using NewsAPI.org (with RSS fallback)."""
    local_items = []
    intl_items = []
    provider = "NewsAPI.org"

    if NEWS_API_KEY:
        try:
            local_items = _fetch_newsapi_items(
                "everything",
                {"q": local_query or "India", "language": "en", "sortBy": "publishedAt"},
                count=count,
            )
            intl_items = _fetch_newsapi_items(
                "top-headlines",
                {"category": "general", "language": "en"},
                count=count,
            )
        except Exception as exc:
            print(f"[warn] NewsAPI.org failed ({exc}); falling back to Google News RSS", file=sys.stderr)

    if not local_items or not intl_items:
        provider = "News RSS"
        q = urllib.parse.quote_plus(local_query or "India")
        if not local_items:
            for url in (
                f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en",
                "https://www.thehindu.com/news/national/tamil-nadu/feeder/default.rss",
                "https://feeds.bbci.co.uk/news/world/asia/india/rss.xml",
            ):
                local_items = _fetch_rss_items(url, count=count)
                if local_items:
                    break
        if not intl_items:
            for url in (
                "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-US&gl=US&ceid=US:en",
                "https://feeds.bbci.co.uk/news/world/rss.xml",
            ):
                intl_items = _fetch_rss_items(url, count=count)
                if intl_items:
                    break

    return {"local": local_items[:count], "international": intl_items[:count], "provider": provider}


def render_news_list(items, empty_msg):
    if not items:
        return (
            f'<div style="{FONT}font-size:13px;color:{C["muted"]};padding:12px;'
            f'border:1px solid {C["line"]};background:{C["soft"]};">{e(empty_msg)}</div>'
        )
    rows_html = ""
    for idx, item in enumerate(items):
        bg = C["soft"] if idx % 2 == 0 else C["card"]
        meta_parts = [p for p in (item.get("source"), item.get("pubDate")) if p]
        meta = " &middot; ".join(e(p) for p in meta_parts)
        desc = (item.get("description") or "").strip()
        desc_html = (
            f'<div style="{FONT}font-size:13px;color:{C["text"]};line-height:1.45;padding-top:4px;">{e(desc)}</div>'
            if desc
            else ""
        )
        link = item.get("link") or ""
        link_html = (
            f'<div style="padding-top:6px;"><a href="{e(link)}" '
            f'style="{FONT}font-size:12px;color:{C["accent"]};text-decoration:none;">Read full story &rarr;</a></div>'
            if link
            else ""
        )
        rows_html += (
            f'<tr style="background:{bg};"><td style="padding:12px 14px;border-bottom:1px solid {C["line"]};">'
            f'<div style="{FONT}font-size:14px;font-weight:600;color:{C["text"]};line-height:1.4;">'
            f'{idx + 1}. {e(item["title"])}</div>'
            f'{desc_html}'
            f'<div style="{FONT}font-size:12px;color:{C["muted"]};padding-top:4px;">{meta}</div>'
            f'{link_html}'
            f'</td></tr>'
        )
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border:1px solid {C["line"]};border-collapse:collapse;">{rows_html}</table>'
    )


def render_html(s, news):
    now = s["now"]
    nowrows = [
        ("Condition", e(now["condition"])),
        ("Temperature", f'{e(now["temp_c"])} &deg;C (feels like {e(now["feels_c"])} &deg;C)'),
        ("Humidity", f'{e(now["humidity_pct"])}%'),
        ("Wind", f'{e(now["wind_kmh"])} km/h, gusts {e(now["gust_kmh"])} km/h'),
        ("Cloud cover", f'{e(now["cloud_pct"])}%'),
        ("Rain now", f'{e(now["rain_mm"])} mm'),
        ("Air quality (US AQI)", f'{e(now["aqi_us"])} &middot; {e(now["aqi_label"])}'),
    ]

    local_html = render_news_list(news.get("local") or [], "Local news unavailable right now.")
    intl_html = render_news_list(news.get("international") or [], "International news unavailable right now.")
    news_provider = news.get("provider") or "News API"

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Weather &amp; News Brief</title></head>
<body style="margin:0;padding:0;background:{C['page']};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{C['page']};">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="640" cellpadding="0" cellspacing="0"
       style="max-width:640px;width:100%;background:{C['card']};border:1px solid {C['line']};">

<tr><td style="padding:26px 28px 18px 28px;border-bottom:1px solid {C['line']};background:{C['head']};">
  <div style="{FONT}font-size:12px;letter-spacing:1px;text-transform:uppercase;color:{C['muted']};">Weather &amp; news brief</div>
  <div style="{FONT}font-size:22px;color:{C['text']};padding-top:6px;">{e(s['place'])} &middot; {e(now['temp_c'])} &deg;C ({e(now['condition'])})</div>
  <div style="{FONT}font-size:13px;color:{C['muted']};padding-top:6px;">
    {e(s['latitude'])}, {e(s['longitude'])} &middot; {e(s['generated_at'])}</div>
</td></tr>

{section('Weather right now', kv_table(nowrows))}
{section('Local news (2)', local_html)}
{section('International news (2)', intl_html)}

<tr><td style="padding:24px 28px;{FONT}font-size:11px;line-height:1.6;color:{C['muted']};">
  Weather: Open-Meteo &middot; News: {e(news_provider)}.
</td></tr>

</table></td></tr></table></body></html>"""


def render_text(s, news):
    now = s["now"]
    lines = [
        f"WEATHER & NEWS BRIEF - {s['place']} ({s['latitude']}, {s['longitude']}) - {s['generated_at']}",
        "",
        f"Weather: {now['condition']}, {now['temp_c']}C (feels {now['feels_c']}C), humidity {now['humidity_pct']}%, "
        f"wind {now['wind_kmh']} km/h (gusts {now['gust_kmh']} km/h), cloud {now['cloud_pct']}%, "
        f"rain {now['rain_mm']} mm, AQI {now['aqi_us']} ({now['aqi_label']})",
        "",
    ]
    for label, key in [("LOCAL NEWS", "local"), ("INTERNATIONAL NEWS", "international")]:
        items = news.get(key) or []
        lines.append(f"{label}:")
        if items:
            for idx, item in enumerate(items, 1):
                lines.append(f"  {idx}. {item['title']}")
                if item.get("link"):
                    lines.append(f"     {item['link']}")
        else:
            lines.append("  Unavailable")
        lines.append("")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# 4. SEND
# ----------------------------------------------------------------------------
def send_email(subject, html_body, text_body):
    if not (EMAIL_USER and EMAIL_PASS and EMAIL_TO):
        raise RuntimeError("Set EMAIL_USER, EMAIL_PASS and EMAIL_TO (or use --dry-run).")
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, EMAIL_USER, EMAIL_TO
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(EMAIL_USER, EMAIL_PASS)
        smtp.sendmail(EMAIL_USER, [a.strip() for a in EMAIL_TO.split(",")], msg.as_string())


# ----------------------------------------------------------------------------
# DEMO DATA (offline template preview)
# ----------------------------------------------------------------------------
def demo_data():
    hours = [{"time": f"{h:02d}:00", "temp_c": 29 + (h % 5), "feels_c": 33 + (h % 4),
              "rain_prob_pct": 10 + h * 3 % 60, "rain_mm": 0.0 if h < 16 else 1.2,
              "wind_kmh": 12 + h % 6, "uv": max(0, 9 - abs(h - 12)),
              "condition": "Partly cloudy" if h < 16 else "Light rain"} for h in range(10, 22, 2)]
    days = [{"date": "2026-12-16", "condition": "Showers", "max_c": 32.1, "min_c": 25.4, "rain_mm": 4.2,
             "rain_prob_pct": 65, "uv_max": 9.1, "wind_max_kmh": 22, "sunrise": "06:21", "sunset": "17:56"},
            {"date": "2026-12-17", "condition": "Partly cloudy", "max_c": 31.5, "min_c": 25.0, "rain_mm": 0.4,
             "rain_prob_pct": 25, "uv_max": 8.7, "wind_max_kmh": 18, "sunrise": "06:22", "sunset": "17:56"}]
    snap = {"place": PLACE_NAME, "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "Asia/Kolkata",
            "elevation_m": 6, "generated_at": "2026-12-16 10:15",
            "now": {"condition": "Partly cloudy", "temp_c": 29.4, "feels_c": 34.0, "humidity_pct": 74,
                    "rain_mm": 0.0, "cloud_pct": 55, "wind_kmh": 13.2, "gust_kmh": 24.5, "is_day": True,
                    "aqi_us": 82, "aqi_label": "Moderate", "pm2_5": 24.1, "units_wind": "km/h"},
            "next_hours": hours, "days": days}
    guide = {"headline": "Warm and humid, showers likely after 4 PM",
             "summary": "Dry and muggy through the afternoon, then showers move in around 4 PM. "
                        "Feels hotter than the thermometer reads.",
             "umbrella": {"needed": True, "advice": "Rain chance climbs after 16:00."},
             "transport": {"recommendation": "car",
                           "car": "Wipers and lights check; expect slow, waterlogged stretches in the evening.",
                           "bike": "Fine before 4 PM. After that, wet roads and gusts, wear rain gear."},
             "clothing": "Light cotton, breathable layers.",
             "health": "UV is high at midday, use sunscreen. Drink water. Air quality is moderate.",
             "best_time_to_go_out": "Before 15:00.",
             "things_to_carry": ["Umbrella", "Water bottle", "Sunscreen"],
             "cautions": ["Evening showers may cause local waterlogging."], "_model": "demo"}
    return snap, guide


# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="save HTML instead of emailing")
    ap.add_argument("--demo", action="store_true", help="offline sample data, saves HTML")
    args = ap.parse_args()

    if args.demo:
        snapshot, _ = demo_data()
        news = {
            "local": [
                {"title": "Sample local news headline 1", "description": "", "link": "https://news.google.com", "pubDate": "Today", "source": "Local News"},
                {"title": "Sample local news headline 2", "description": "", "link": "https://news.google.com", "pubDate": "Today", "source": "Local News"},
            ],
            "international": [
                {"title": "Sample international news headline 1", "description": "", "link": "https://news.google.com", "pubDate": "Today", "source": "World News"},
                {"title": "Sample international news headline 2", "description": "", "link": "https://news.google.com", "pubDate": "Today", "source": "World News"},
            ],
            "provider": "Demo",
        }
        args.dry_run = True
    else:
        print(f"[weather] fetching Open-Meteo for {LATITUDE}, {LONGITUDE}")
        snapshot = build_snapshot(fetch_weather(), fetch_air_quality())
        place_label, news_query = reverse_geocode_place()
        snapshot["place"] = place_label
        print(f"[news] fetching 2 local ({news_query}) and 2 international news")
        news = fetch_news(news_query, count=2)

    html_body, text_body = render_html(snapshot, news), render_text(snapshot, news)
    subject = f"Weather & News - {snapshot['place']} - {datetime.now():%d %b %Y}"

    if args.dry_run or not (EMAIL_USER and EMAIL_PASS and EMAIL_TO):
        if not args.dry_run:
            print("[email] EMAIL_USER/EMAIL_PASS/EMAIL_TO not set; saving weather_email.html instead",
                  file=sys.stderr)
        with open("weather_email.html", "w", encoding="utf-8") as f:
            f.write(html_body)
        print("[done] saved weather_email.html")
    else:
        send_email(subject, html_body, text_body)
        print(f"[done] email sent to {EMAIL_TO}")


if __name__ == "__main__":
    main()

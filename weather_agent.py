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


def fetch_weather():
    r = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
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
        },
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    return r.json()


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


def render_html(s, g):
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

    tr = g.get("transport", {})
    um = g.get("umbrella", {})
    guide = [
        ("Umbrella", f'<b style="font-weight:600;">{e(yes_no(um.get("needed")))}</b><br>{e(um.get("advice"))}'),
        ("Best way to travel", f'<b style="font-weight:600;">{e(str(tr.get("recommendation", "")).title())}</b>'),
        ("Car preparation", e(tr.get("car"))),
        ("Bike preparation", e(tr.get("bike"))),
        ("What to wear", e(g.get("clothing"))),
        ("Health and air", e(g.get("health"))),
        ("Best time to go out", e(g.get("best_time_to_go_out"))),
    ]
    carry = g.get("things_to_carry") or []
    if carry:
        guide.append(("Carry", e(", ".join(map(str, carry)))))

    hourly = grid_table(
        ["Time", "Temp", "Feels", "Rain %", "Rain mm", "Wind", "UV", "Sky"],
        [[h["time"], f'{h["temp_c"]}°', f'{h["feels_c"]}°', f'{h["rain_prob_pct"]}%',
          h["rain_mm"], f'{h["wind_kmh"]} km/h', h["uv"], h["condition"]] for h in s["next_hours"]])

    daily = grid_table(
        ["Date", "Sky", "Min / Max", "Rain", "Rain %", "UV max", "Sun"],
        [[d["date"], d["condition"], f'{d["min_c"]}° / {d["max_c"]}°', f'{d["rain_mm"]} mm',
          f'{d["rain_prob_pct"]}%', d["uv_max"], f'{d["sunrise"]} - {d["sunset"]}'] for d in s["days"]])

    cautions = [c for c in (g.get("cautions") or []) if str(c).strip()]
    caution_html = ""
    if cautions:
        items = "".join(f'<tr><td style="{FONT}font-size:13px;color:{C["text"]};padding:8px 12px;'
                        f'border-bottom:1px solid {C["line"]};">{e(c)}</td></tr>' for c in cautions)
        caution_html = section("Heads up", f'<table role="presentation" width="100%" cellpadding="0" '
                               f'cellspacing="0" style="border:1px solid {C["line"]};background:{C["soft"]};'
                               f'border-collapse:collapse;">{items}</table>')

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Weather brief</title></head>
<body style="margin:0;padding:0;background:{C['page']};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{C['page']};">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="640" cellpadding="0" cellspacing="0"
       style="max-width:640px;width:100%;background:{C['card']};border:1px solid {C['line']};">

<tr><td style="padding:26px 28px 18px 28px;border-bottom:1px solid {C['line']};background:{C['head']};">
  <div style="{FONT}font-size:12px;letter-spacing:1px;text-transform:uppercase;color:{C['muted']};">Daily weather brief</div>
  <div style="{FONT}font-size:22px;color:{C['text']};padding-top:6px;">{e(g.get('headline'))}</div>
  <div style="{FONT}font-size:13px;color:{C['muted']};padding-top:6px;">
    {e(s['place'])} &middot; {e(s['latitude'])}, {e(s['longitude'])} &middot; {e(s['generated_at'])}</div>
</td></tr>

<tr><td style="padding:20px 28px 0 28px;{FONT}font-size:14px;line-height:1.6;color:{C['text']};">{e(g.get('summary'))}</td></tr>

{section('Right now', kv_table(nowrows))}
{section('Travel guidance', kv_table(guide))}
{caution_html}
{section('Next 12 hours', hourly)}
{section('Today and tomorrow', daily)}

<tr><td style="padding:24px 28px;{FONT}font-size:11px;line-height:1.6;color:{C['muted']};">
  Data: Open-Meteo &middot; Guidance: Groq ({e(g.get('_model'))}). Advice is generated from forecast data, use your own judgement.
</td></tr>

</table></td></tr></table></body></html>"""


def render_text(s, g):
    now, um, tr = s["now"], g.get("umbrella", {}), g.get("transport", {})
    lines = [
        f"DAILY WEATHER BRIEF - {s['place']} ({s['latitude']}, {s['longitude']}) - {s['generated_at']}",
        g.get("headline", ""), "", g.get("summary", ""), "",
        f"Now: {now['condition']}, {now['temp_c']}C (feels {now['feels_c']}C), humidity {now['humidity_pct']}%, "
        f"wind {now['wind_kmh']} km/h, AQI {now['aqi_us']} ({now['aqi_label']})", "",
        f"Umbrella: {yes_no(um.get('needed'))} - {um.get('advice', '')}",
        f"Travel: {tr.get('recommendation', '')}",
        f"Car: {tr.get('car', '')}", f"Bike: {tr.get('bike', '')}",
        f"Wear: {g.get('clothing', '')}", f"Health: {g.get('health', '')}",
        f"Best time: {g.get('best_time_to_go_out', '')}", "",
    ]
    for h in s["next_hours"]:
        lines.append(f"{h['time']}  {h['temp_c']}C  rain {h['rain_prob_pct']}%  {h['condition']}")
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
        snapshot, guidance = demo_data()
        args.dry_run = True
    else:
        print(f"[weather] fetching Open-Meteo for {LATITUDE}, {LONGITUDE}")
        snapshot = build_snapshot(fetch_weather(), fetch_air_quality())
        if not GROQ_API_KEY:
            guidance = fallback_guidance(snapshot, "GROQ_API_KEY not set")
        else:
            try:
                guidance = get_guidance(snapshot)
            except Exception as exc:
                print(f"[groq] guidance failed: {exc}", file=sys.stderr)
                guidance = fallback_guidance(snapshot, str(exc)[:120])

    html_body, text_body = render_html(snapshot, guidance), render_text(snapshot, guidance)
    subject = f"Weather brief - {snapshot['place']} - {datetime.now():%d %b %Y}"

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

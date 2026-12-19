#!/usr/bin/env python3
"""Weather summary + news headlines by email. Built for GitHub Actions (stdlib only)."""
import html, json, os, smtplib, ssl, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

LATITUDE = float(os.getenv("LATITUDE") or 13.082700)
LONGITUDE = float(os.getenv("LONGITUDE") or 80.270700)
TZ = ZoneInfo(os.getenv("TIMEZONE") or "Asia/Kolkata")
TARGET_TIME = os.getenv("TARGET_TIME", "")       # HH:MM; empty = send immediately

GROQ_URL = "https://api.groq.com/openai/v1"
MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
FEEDS = {  # tried in order; the next one is used if a feed fails
    "International": [("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
                      ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml")],
    "India": [("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
              ("NDTV", "https://feeds.feedburner.com/ndtvnews-india-news")]}
WMO = {0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog",
       48: "Rime fog", 51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
       56: "Freezing drizzle", 57: "Freezing drizzle", 61: "Light rain", 63: "Rain",
       65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain", 71: "Light snow",
       73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Light showers",
       81: "Showers", 82: "Violent showers", 85: "Snow showers", 86: "Snow showers",
       95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Thunderstorm with hail"}


def log(msg):
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def fetch(url, payload=None, headers=None, retries=3):
    data = json.dumps(payload).encode() if payload else None
    hdrs = {"User-Agent": "WeatherAgent/2.0", **(headers or {})}
    if data:
        hdrs["Content-Type"] = "application/json"
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs)
            with urllib.request.urlopen(req, timeout=30) as res:
                return res.read()
        except OSError as e:
            if attempt == retries:
                raise
            log(f"Retry {attempt}: {e}")
            time.sleep(3 * attempt)


def weather():
    q = urllib.parse.urlencode({
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": str(TZ),
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "precipitation,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,precipitation_sum",
        "forecast_days": 1})
    raw = json.loads(fetch(f"https://api.open-meteo.com/v1/forecast?{q}"))
    c, d = raw["current"], {k: v[0] for k, v in raw["daily"].items()}
    return [("Current condition", WMO.get(c["weather_code"], "Unknown")),
            ("Temperature", f"{c['temperature_2m']} °C (feels like {c['apparent_temperature']} °C)"),
            ("Humidity", f"{c['relative_humidity_2m']}%"),
            ("Wind", f"{c['wind_speed_10m']} km/h"),
            ("Rain now", f"{c['precipitation']} mm"),
            ("Today's outlook", WMO.get(d["weather_code"], "Unknown")),
            ("Today's range", f"{d['temperature_2m_min']} to {d['temperature_2m_max']} °C"),
            ("Rain chance / total", f"{d['precipitation_probability_max']}% / {d['precipitation_sum']} mm")]


def place():
    q = urllib.parse.urlencode({"lat": LATITUDE, "lon": LONGITUDE, "format": "jsonv2",
                                "zoom": 14, "accept-language": "en"})
    try:
        url = f"https://nominatim.openstreetmap.org/reverse?{q}"
        return json.loads(fetch(url, retries=1))["display_name"]
    except Exception:
        return f"{LATITUDE:.6f}, {LONGITUDE:.6f}"


def summarise(rows):
    auth = {"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"}
    try:
        active = {m["id"] for m in json.loads(fetch(f"{GROQ_URL}/models", headers=auth))["data"]}
        models = [m for m in MODELS if m in active] or MODELS
    except Exception as e:
        log(f"Model list unavailable: {e}")
        models = MODELS
    prompt = ("Summarise this weather data in 3 short professional sentences. Report only the "
              "weather: no advice, no travel suggestions, no emojis, no markdown. "
              "Use only these facts:\n" + json.dumps(dict(rows), ensure_ascii=False))
    for model in models:
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "max_completion_tokens": 1500}
        if model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = "low"
        try:
            res = json.loads(fetch(f"{GROQ_URL}/chat/completions", body, auth, retries=2))
            text = res["choices"][0]["message"]["content"].strip()
            if text:
                log(f"Summary by {model}")
                return text
        except Exception as e:
            log(f"{model} failed: {e}")
    v = dict(rows)
    outlook, span = v["Today's outlook"], v["Today's range"]
    return f"{v['Current condition']} at {v['Temperature']}. Today: {outlook}, {span}."


def headlines(sources, count=2):
    for name, url in sources:
        try:
            items = []
            for item in ET.fromstring(fetch(url, retries=2)).iter("item"):
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                if title and link.startswith("http"):
                    items.append((title, link, name))
                if len(items) == count:
                    return items
        except Exception as e:
            log(f"{name} feed failed: {e}")
    return []


def build_mail(location, rows, summary, news):
    esc = html.escape
    cell = "border:1px solid #d9dde3;padding:8px 10px;text-align:left;vertical-align:top"

    def table(title, body):
        return (f'<h3 style="font-size:15px;color:#3d4a5c;margin:22px 0 8px">{title}</h3>'
                f'<table style="border-collapse:collapse;width:100%;font-size:13px">{body}</table>')

    def row(label, value):
        return f'<tr><td style="{cell};width:32%;background:#f3f5f7">{label}</td><td style="{cell}">{value}</td></tr>'

    page = ('<div style="font-family:Arial,sans-serif;color:#2f3640;max-width:700px;margin:auto">'
            '<h2 style="font-size:19px;border-bottom:2px solid #c5ccd6;padding-bottom:8px">'
            'Daily Weather and News Briefing</h2>')
    page += table("Weather summary", row("Location", esc(location)) + row("Summary", esc(summary)))
    page += table("Weather details", "".join(row(esc(k), esc(v)) for k, v in rows))
    plain = [f"Location: {location}", summary]
    for region, items in news.items():
        body = "".join(row(esc(src), f'<a style="color:#3d5a80" href="{esc(url)}">{esc(t)}</a>')
                       for t, url, src in items) or row("-", "Headlines unavailable")
        page += table(f"{region} headlines", body)
        plain += [f"\n{region} headlines"] + [f"- {t} ({src}): {url}" for t, url, src in items]
    page += ('<p style="font-size:11px;color:#7a828e;margin-top:18px">Weather: Open-Meteo.com. '
             'Place: OpenStreetMap contributors. Summary: Groq.</p></div>')
    msg = EmailMessage()
    msg["Subject"] = f"Weather and News Briefing - {datetime.now(TZ):%d %b %Y}"
    msg["From"], msg["To"] = os.environ["SENDER_EMAIL"], os.environ["RECEIVER_EMAIL"]
    msg.set_content("\n".join(plain))
    msg.add_alternative(page, subtype="html")
    return msg


def wait_until_target():
    if not TARGET_TIME:
        return
    h, m = map(int, TARGET_TIME.split(":"))
    target = datetime.now(TZ).replace(hour=h, minute=m, second=0, microsecond=0)
    left = target.timestamp() - time.time()
    if not 0 < left <= 7200:
        log("Target time passed or too far away; sending now.")
        return
    log(f"Waiting {int(left)}s until {TARGET_TIME} {TZ}")
    while (left := target.timestamp() - time.time()) > 0:
        time.sleep(min(left, 30))


def main():
    required = ["GROQ_API_KEY", "GMAIL_APP_PASSWORD", "SENDER_EMAIL", "RECEIVER_EMAIL"]
    missing = [k for k in required if not os.getenv(k)]
    if missing:
        sys.exit(f"Missing secrets: {', '.join(missing)}")
    wait_until_target()          # wait first, so the data is fresh at send time
    rows = weather()
    news = {region: headlines(src) for region, src in FEEDS.items()}
    msg = build_mail(place(), rows, summarise(rows), news)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30,
                          context=ssl.create_default_context()) as server:
        server.login(os.environ["SENDER_EMAIL"],
                     os.environ["GMAIL_APP_PASSWORD"].replace(" ", ""))
        server.send_message(msg)
    log("Mail sent")


if __name__ == "__main__":
    main()
    
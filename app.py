import os
import re
import time
import uuid
import random
import base64
import logging
import subprocess
import sys
import requests
import weasyprint
import tempfile
from datetime import datetime, timedelta
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont
from concurrent.futures import ThreadPoolExecutor, as_completed
from flask import Flask, request, Response, jsonify, send_file
from kerykeion import AstrologicalSubjectFactory
from kerykeion.chart_data_factory import ChartDataFactory
from kerykeion.charts.chart_drawer import ChartDrawer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

GEONAMES_USERNAME = os.environ.get("GEONAMES_USERNAME", "siriusrising")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

# Short-lived cache so the "Download as PDF" button reuses the exact same
# generated HTML the person is already looking at, instead of firing a
# second Groq call that could come back with slightly different wording.
# NOTE: this in-memory cache is only used by the birth chart PDF flow below.
# The Celtic Cross PDF route does NOT use this cache anymore — see the note
# on that route for why (Render free-tier restarts were wiping tokens
# between the prepare and download requests, causing intermittent 404s).
REPORT_CACHE = {}
CACHE_TTL_SECONDS = 3600

def cache_store(token, html):
    now = time.time()
    REPORT_CACHE[token] = (now, html)
    # light housekeeping: drop anything older than the TTL
    expired = [k for k, (ts, _) in REPORT_CACHE.items() if now - ts > CACHE_TTL_SECONDS]
    for k in expired:
        REPORT_CACHE.pop(k, None)

def cache_get(token):
    entry = REPORT_CACHE.get(token)
    if not entry:
        return None
    ts, html = entry
    if time.time() - ts > CACHE_TTL_SECONDS:
        REPORT_CACHE.pop(token, None)
        return None
    return html

ZODIAC_SYMBOLS = {
    "Ari": ("♈", "#FF6B6B"), "Tau": ("♉", "#82C341"), "Gem": ("♊", "#FFD700"),
    "Can": ("♋", "#87CEEB"), "Leo": ("♌", "#FFA500"), "Vir": ("♍", "#9BC850"),
    "Lib": ("♎", "#FFB6C1"), "Sco": ("♏", "#8B0000"), "Sag": ("♐", "#9B59B6"),
    "Cap": ("♑", "#5D6D7E"), "Aqu": ("♒", "#3498DB"), "Pis": ("♓", "#1ABC9C"),
}
SIGN_NAMES = {
    "Ari": "Aries", "Tau": "Taurus", "Gem": "Gemini", "Can": "Cancer",
    "Leo": "Leo", "Vir": "Virgo", "Lib": "Libra", "Sco": "Scorpio",
    "Sag": "Sagittarius", "Cap": "Capricorn", "Aqu": "Aquarius", "Pis": "Pisces",
}

# Symbols/colors for the modern & sensitive points shown on the new report page.
MODERN_POINT_SYMBOLS = {
    "chiron":      ("⚷", "#8E44AD"),
    "lilith":      ("⚸", "#C0392B"),
    "north_node":  ("☊", "#16A085"),
    "south_node":  ("☋", "#7F8C8D"),
    "fortune":     ("⊗", "#D4AC0D"),
}

# Every point we ever need across all routes. Passing this consistently means
# /chart-page will also *draw* Chiron, Lilith and the Nodes on the wheel, not
# just the text reports.
ACTIVE_POINTS = [
    "Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn",
    "Uranus", "Neptune", "Pluto",
    "Mean_North_Lunar_Node", "Mean_South_Lunar_Node",
    "Chiron", "Mean_Lilith",
    "Pars_Fortunae",
    "Ascendant", "Medium_Coeli",
]

def get_sign_code(sign_str):
    return sign_str[:3] if sign_str else "Ari"

def call_groq(prompt):
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json"
        },
        json={
            "model": "openai/gpt-oss-20b",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 2600,
            "temperature": 0.8
        },
        timeout=30
    )
    data = response.json()
    logger.info("Groq response status: %s", response.status_code)
    if "choices" not in data:
        raise Exception(f"Groq error: {data}")
    return data["choices"][0]["message"]["content"]

def build_subject(name, year, month, day, hour, minute, city, country):
    return AstrologicalSubjectFactory.from_birth_data(
        name=name,
        year=year, month=month, day=day,
        hour=hour, minute=minute,
        city=city, nation=country,
        geonames_username=GEONAMES_USERNAME,
        online=True,
        active_points=ACTIVE_POINTS,
    )

def stars_svg(seed_year, seed_month, seed_day, count=80, w=800, h=200):
    random.seed(seed_year + seed_month + seed_day)
    out = ""
    for _ in range(count):
        x = random.uniform(0, w)
        y = random.uniform(0, h)
        r = random.uniform(0.5, 2.5)
        op = random.uniform(0.4, 1.0)
        out += f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="white" opacity="{op:.2f}"/>'
    return out

REPORT_STYLE = """
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: Georgia, serif; background: #f7f4ec; color: #2c2c2c; }
  .page { max-width: 800px; margin: 0 auto; background: white; box-shadow: 0 2px 30px rgba(0,0,0,0.12); }
  .header { position: relative; background: #0d1b2a; overflow: hidden; padding: 50px 40px 40px; text-align: center; }
  .header svg { position: absolute; top: 0; left: 0; width: 100%; height: 100%; }
  .header-content { position: relative; z-index: 2; }
  .header h1 { color: white; font-size: 28px; font-weight: normal; letter-spacing: 2px; margin-bottom: 8px; }
  .header .subtitle { color: rgba(255,255,255,0.6); font-size: 13px; letter-spacing: 1px; }
  .header .gold { color: #c9a96e; font-size: 11px; letter-spacing: 4px; text-transform: uppercase; margin-bottom: 12px; }
  .big-three { display: flex; flex-wrap: wrap; justify-content: center; gap: 0; background: #0d1b2a; padding: 0 20px 30px; }
  .sign-card { flex: 1; min-width: 110px; text-align: center; padding: 20px 8px; border-radius: 10px; margin: 6px; background: rgba(201,169,110,0.1); border: 1px solid rgba(201,169,110,0.2); }
  .sign-label { font-size: 9px; letter-spacing: 2px; color: rgba(201,169,110,0.7); text-transform: uppercase; margin-bottom: 8px; }
  .sign-symbol { font-size: 36px; line-height: 1; margin-bottom: 6px; }
  .sign-name { color: white; font-size: 14px; font-style: italic; }
  .sign-house { color: rgba(255,255,255,0.45); font-size: 10px; letter-spacing: 1px; margin-top: 4px; }
  .body { padding: 50px; }
  .divider { text-align: center; color: #c9a96e; font-size: 14px; letter-spacing: 6px; margin: 20px 0; }
  p { line-height: 1.9; font-size: 15px; color: #333; margin-bottom: 22px; }
  .section-heading { color: #8a6d3b; font-size: 19px; font-style: italic; font-weight: normal; letter-spacing: 1px; margin: 34px 0 12px; padding-bottom: 8px; border-bottom: 1px solid rgba(201,169,110,0.35); }
  .section-heading:first-of-type { margin-top: 0; }
  .print-btn { display: inline-block; margin-top: 20px; padding: 14px 50px; background: #1b2d4f; color: #c9a96e; border: none; border-radius: 4px; font-family: Georgia, serif; font-size: 13px; letter-spacing: 2px; cursor: pointer; text-transform: uppercase; text-decoration: none; }
  .print-btn-wrap { text-align: center; }
  .print-btn:hover { background: #2a4a7f; }
  .footer { text-align: center; padding: 25px; color: #aaa; font-size: 11px; letter-spacing: 2px; border-top: 1px solid #eee; margin-top: 40px; }
  @media print {
    @page { margin: 0; }
    body { background: white; margin: 0; }
    .page { box-shadow: none; padding: 1.5cm; }
    .print-btn { display: none; }
    .footer { display: none; }
  }
"""

# Extra styles specific to the Celtic Cross PDF (card grid + question callout).
# Kept separate from REPORT_STYLE so the birth chart report is never affected.
TAROT_PDF_STYLE = """
  .question-callout { text-align: center; font-style: italic; color: #8a6d3b; font-size: 16px; margin: 0 0 30px; padding: 18px; border-top: 1px solid rgba(201,169,110,0.35); border-bottom: 1px solid rgba(201,169,110,0.35); }
  .card-grid { display: flex; flex-wrap: wrap; justify-content: center; gap: 18px; margin-bottom: 10px; }
  .tarot-card { width: 140px; text-align: center; }
  .tarot-card img { width: 100%; border-radius: 6px; box-shadow: 0 2px 10px rgba(0,0,0,0.15); }
  .tarot-card img.reversed { transform: rotate(180deg); }
  .tarot-card .position-label { font-size: 10px; letter-spacing: 1.5px; text-transform: uppercase; color: #8a6d3b; margin-top: 8px; }
  .tarot-card .card-title { font-size: 13px; font-style: italic; color: #333; margin-top: 2px; }
  .journey-heading { text-align: center; color: #8a6d3b; font-size: 20px; font-style: italic; margin: 40px 0 20px; }
"""

# Extra styles specific to the Full Compatibility Report PDF (two-person
# header block). Kept separate from REPORT_STYLE for the same reason as
# TAROT_PDF_STYLE above — isolate per-report styling.
SYNASTRY_PDF_STYLE = """
  .couple-names { display: flex; flex-wrap: wrap; justify-content: center; align-items: center; gap: 18px; background: #0d1b2a; padding: 0 20px 30px; }
  .couple-name-block { text-align: center; padding: 10px 16px; }
  .couple-name { color: white; font-size: 20px; font-style: italic; }
  .couple-meta { color: rgba(255,255,255,0.5); font-size: 11px; letter-spacing: 1px; margin-top: 4px; }
  .couple-ampersand { color: #c9a96e; font-size: 22px; }
"""

def safe_filename(name):
    cleaned = "".join(c for c in name if c.isalnum() or c in (" ", "-", "_")).strip()
    return cleaned.replace(" ", "-") or "birth-chart"

SECTION_HEADING_RE = re.compile(
    r'^##\s*(.+?)\s*$\n+(.*?)(?=^##\s*.+?$\n|\Z)',
    re.MULTILINE | re.DOTALL
)

def format_sectioned_interpretation(text):
    """Turn Groq's '## Heading' formatted output into real <h2> sections.
    Falls back to plain <p> paragraphs if the model didn't follow the
    requested format, so a formatting slip never breaks the page."""
    text = text.strip()
    matches = SECTION_HEADING_RE.findall(text)
    if not matches:
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        return "\n".join(f"<p>{p}</p>" for p in paragraphs)
    parts = []
    for heading, body in matches:
        body_paragraphs = [p.strip() for p in body.strip().split("\n\n") if p.strip()]
        if not body_paragraphs:
            continue
        body_html = "\n".join(f"<p>{p}</p>" for p in body_paragraphs)
        parts.append(f'<h2 class="section-heading">{heading.strip()}</h2>\n{body_html}')
    return "\n".join(parts)

def render_report_page(title_label, name, city, country, day, month, year, hour, minute,
                        cards_html, html_content, pdf_url=None):
    stars = stars_svg(year, month, day)
    button_html = ""
    if pdf_url:
        button_html = (
            f'<div class="print-btn-wrap"><a class="print-btn" href="{pdf_url}" '
            f'download="{safe_filename(name)}-birth-chart.pdf">⬇ Download as PDF</a></div>'
        )
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>{title_label} — {name}</title>
<style>{REPORT_STYLE}</style>
</head>
<body>
<div class="page">
  <div class="header">
    <svg viewBox="0 0 800 200" preserveAspectRatio="xMidYMid slice" xmlns="http://www.w3.org/2000/svg">
      {stars}
      <circle cx="720" cy="50" r="35" fill="#c9a96e" opacity="0.12"/>
      <circle cx="735" cy="45" r="28" fill="#0d1b2a" opacity="1"/>
    </svg>
    <div class="header-content">
      <div class="gold">✦ {title_label} ✦</div>
      <h1>{name}</h1>
      <div class="subtitle">{city}, {country} &nbsp;·&nbsp; {day}/{month}/{year} &nbsp;·&nbsp; {hour:02d}:{minute:02d}</div>
    </div>
  </div>
  <div class="big-three">
    {cards_html}
  </div>
  <div class="body">
    <div class="divider">✦ ✦ ✦</div>
    {html_content}
    <div class="divider">✦ ✦ ✦</div>
    {button_html}
  </div>
  <div class="footer">Oraclyn &nbsp;✦&nbsp; [www.oraclyn.fr](https://www.oraclyn.fr)</div>
</div>
</body>
</html>"""

MAX_PDF_IMAGE_WIDTH = 400  # px — plenty for a print-quality card thumbnail in the PDF

def fetch_image_as_data_uri(url, timeout=8):
    """Fetches an image, downsizes it, and returns it as a base64 data URI,
    so weasyprint never has to make its own network request for it later.
    Downsizing matters here: full-size deck art (often 1500px+) is much
    bigger than a PDF thumbnail needs, and that extra size costs real time
    both to fetch and for weasyprint to lay out and embed. Returns None on
    any failure (bad URL, timeout, non-200, bad image data) rather than
    raising — a single missing card image should never crash the whole PDF."""
    try:
        response = requests.get(url, timeout=timeout)
        if not response.ok:
            logger.warning("Image fetch failed (%s): %s", response.status_code, url)
            return None
        image = Image.open(BytesIO(response.content))
        image = image.convert("RGB")
        if image.width > MAX_PDF_IMAGE_WIDTH:
            ratio = MAX_PDF_IMAGE_WIDTH / image.width
            new_size = (MAX_PDF_IMAGE_WIDTH, int(image.height * ratio))
            image = image.resize(new_size, Image.LANCZOS)
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=80)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"
    except Exception as e:
        logger.warning("Image fetch/resize error for %s: %s", url, e)
        return None

def prefetch_card_images(cards):
    """Fetches all card images in parallel and returns a new list of cards
    with 'image' replaced by a base64 data URI wherever the fetch succeeded.
    This is the key fix for PDF generation timing out: weasyprint fetching
    10 images itself, one at a time, over the network was the main source of
    request time. Doing it ourselves in parallel is dramatically faster, and
    means weasyprint's own work becomes purely local/CPU-bound."""
    results = [None] * len(cards)
    with ThreadPoolExecutor(max_workers=10) as executor:
        future_to_index = {
            executor.submit(fetch_image_as_data_uri, card.get("image", "")): i
            for i, card in enumerate(cards)
        }
        for future in as_completed(future_to_index):
            i = future_to_index[future]
            results[i] = future.result()
    updated_cards = []
    for card, data_uri in zip(cards, results):
        new_card = dict(card)
        if data_uri:
            new_card["image"] = data_uri
        # If the fetch failed, leave the original URL in place as a fallback —
        # weasyprint will just try (and possibly fail) on that one image
        # rather than the whole card losing its image reference entirely.
        updated_cards.append(new_card)
    return updated_cards

def render_celtic_cross_pdf_html(question, cards, summary):
    """Builds the full HTML for a Celtic Cross keepsake PDF: the question,
    a labeled grid of all 10 cards, and the journey summary underneath.
    Uses a fixed seed for the starfield since there's no birth date here."""
    stars = stars_svg(7, 7, 2026)
    card_tiles = []
    for card in cards:
        image_url = card.get("image", "")
        orientation = (card.get("orientation") or "upright").strip().lower()
        img_class = "reversed" if orientation == "reversed" else ""
        position = card.get("position", "")
        title = card.get("title", "")
        card_tiles.append(f"""
    <div class="tarot-card">
      <img class="{img_class}" src="{image_url}" alt="{title}">
      <div class="position-label">{position}</div>
      <div class="card-title">{title}{' (reversed)' if orientation == 'reversed' else ''}</div>
    </div>""")
    cards_html = "".join(card_tiles)
    summary_paragraphs = [p.strip() for p in summary.strip().split("\n\n") if p.strip()]
    summary_html = "\n".join(f"<p>{p}</p>" for p in summary_paragraphs)
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Your Celtic Cross Journey</title>
<style>{REPORT_STYLE}{TAROT_PDF_STYLE}</style>
</head>
<body>
<div class="page">
  <div class="header">
    <svg viewBox="0 0 800 200" preserveAspectRatio="xMidYMid slice" xmlns="http://www.w3.org/2000/svg">
      {stars}
      <circle cx="720" cy="50" r="35" fill="#c9a96e" opacity="0.12"/>
      <circle cx="735" cy="45" r="28" fill="#0d1b2a" opacity="1"/>
    </svg>
    <div class="header-content">
      <div class="gold">✦ Celtic Cross Spread ✦</div>
      <h1>Your Journey</h1>
      <div class="subtitle">Oraclyn &nbsp;·&nbsp; [www.oraclyn.fr](https://www.oraclyn.fr)</div>
    </div>
  </div>
  <div class="body">
    <div class="question-callout">"{question}"</div>
    <div class="card-grid">
      {cards_html}
    </div>
    <div class="journey-heading">✦ The Journey ✦</div>
    {summary_html}
  </div>
  <div class="footer">Oraclyn &nbsp;✦&nbsp; [www.oraclyn.fr](https://www.oraclyn.fr)</div>
</div>
</body>
</html>"""

def render_synastry_pdf_html(name1, city1, country1, name2, city2, country2, html_content):
    """Builds the full HTML for a Full Compatibility Report keepsake PDF.
    Takes the interpretation_html already generated by /synastry-reading
    (passed straight through from the page, not regenerated here) so the
    PDF always matches exactly what the person already saw on-screen, and
    so this never fires a second, differently-worded Groq call. Uses a
    fixed starfield seed since two birth dates don't map cleanly to one."""
    stars = stars_svg(7, 7, 2026)
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Full Compatibility Report — {name1} &amp; {name2}</title>
<style>{REPORT_STYLE}{SYNASTRY_PDF_STYLE}</style>
</head>
<body>
<div class="page">
  <div class="header">
    <svg viewBox="0 0 800 200" preserveAspectRatio="xMidYMid slice" xmlns="http://www.w3.org/2000/svg">
      {stars}
      <circle cx="720" cy="50" r="35" fill="#c9a96e" opacity="0.12"/>
      <circle cx="735" cy="45" r="28" fill="#0d1b2a" opacity="1"/>
    </svg>
    <div class="header-content">
      <div class="gold">✦ Full Compatibility Report ✦</div>
      <h1>{name1} &amp; {name2}</h1>
    </div>
  </div>
  <div class="couple-names">
    <div class="couple-name-block">
      <div class="couple-name">{name1}</div>
      <div class="couple-meta">{city1}, {country1}</div>
    </div>
    <div class="couple-ampersand">✦</div>
    <div class="couple-name-block">
      <div class="couple-name">{name2}</div>
      <div class="couple-meta">{city2}, {country2}</div>
    </div>
  </div>
  <div class="body">
    <div class="divider">✦ ✦ ✦</div>
    {html_content}
    <div class="divider">✦ ✦ ✦</div>
  </div>
  <div class="footer">Oraclyn &nbsp;✦&nbsp; [www.oraclyn.fr](https://www.oraclyn.fr)</div>
</div>
</body>
</html>"""

@app.route("/")
def index():
    return """<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<style>
  body { margin: 0; padding: 0; background: #0d1b2a; overflow: hidden; font-family: Georgia, serif; }
  canvas { position: absolute; top: 0; left: 0; }
  .content { position: relative; z-index: 2; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; text-align: center; padding: 20px; }
  .title { color: #c9a96e; font-size: 11px; letter-spacing: 4px; text-transform: uppercase; margin-bottom: 16px; }
  .heading { color: white; font-size: 28px; font-weight: 300; font-style: italic; margin-bottom: 12px; }
  .subtitle { color: rgba(255,255,255,0.5); font-size: 13px; letter-spacing: 1px; }
  .divider { color: #c9a96e; font-size: 16px; letter-spacing: 8px; margin: 20px 0; }
</style>
</head>
<body>
<canvas id="c"></canvas>
<div class="content">
  <div class="title">✦ Oraclyn ✦</div>
  <div class="heading">Birth Chart Calculator</div>
  <div class="divider">✦ ✦ ✦</div>
  <div class="subtitle">Enter your details above and click Generate My Chart</div>
</div>
<script>
  const canvas = document.getElementById('c');
  const ctx = canvas.getContext('2d');
  let stars = [];
  let W, H;
  function resize() {
    W = canvas.width = window.innerWidth || 680;
    H = canvas.height = window.innerHeight || 400;
  }
  function init() {
    resize();
    stars = [];
    for (let i = 0; i < 180; i++) {
      stars.push({
        x: Math.random() * W,
        y: Math.random() * H,
        r: Math.random() * 1.8 + 0.2,
        alpha: Math.random(),
        speed: Math.random() * 0.005 + 0.002,
        phase: Math.random() * Math.PI * 2
      });
    }
  }
  function draw(t) {
    ctx.fillStyle = '#0d1b2a';
    ctx.fillRect(0, 0, W, H);
    stars.forEach(s => {
      s.alpha = 0.3 + 0.7 * Math.abs(Math.sin(t * s.speed + s.phase));
      ctx.beginPath();
      ctx.arc(s.x, s.y, s.r, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(255,255,255,' + s.alpha + ')';
      ctx.fill();
    });
    ctx.beginPath();
    ctx.arc(W - 80, 60, 30, 0, Math.PI * 2);
    ctx.fillStyle = 'rgba(201,169,110,0.12)';
    ctx.fill();
    ctx.beginPath();
    ctx.arc(W - 68, 55, 24, 0, Math.PI * 2);
    ctx.fillStyle = '#0d1b2a';
    ctx.fill();
    requestAnimationFrame(draw);
  }
  init();
  window.addEventListener('resize', init);
  requestAnimationFrame(draw);
</script>
</body>
</html>"""

@app.route("/test")
def test():
    subject = AstrologicalSubjectFactory.from_birth_data(
        name="Test",
        year=1957, month=1, day=20, hour=9, minute=0,
        lng=-4.1974, lat=55.9742,
        tz_str="Europe/London",
        online=False,
        active_points=ACTIVE_POINTS,
    )
    chart_data = ChartDataFactory.create_natal_chart_data(subject, active_points=ACTIVE_POINTS)
    drawer = ChartDrawer(chart_data=chart_data)
    return Response(drawer.generate_svg_string(), mimetype="image/svg+xml")

@app.route("/chart-page")
def chart_page():
    try:
        year   = int(request.args["year"])
        month  = int(request.args["month"])
        day    = int(request.args["day"])
        hour   = int(request.args.get("hour", 12))
        minute = int(request.args.get("minute", 0))
        city    = request.args["city"]
        country = request.args["country"]
        subject = build_subject("Chart", year, month, day, hour, minute, city, country)
        chart_data = ChartDataFactory.create_natal_chart_data(subject, active_points=ACTIVE_POINTS)
        drawer = ChartDrawer(chart_data=chart_data)
        svg = drawer.generate_svg_string()
        html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
html, body {{ margin: 0; padding: 0; width: 100%; background: white; }}
svg {{ display: block; width: 100%; height: auto; }}
</style>
</head>
<body>{svg}</body>
</html>"""
        return Response(html, mimetype="text/html")
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Chart generation failed", "detail": str(e)}), 500

def build_interpretation_html(name, year, month, day, hour, minute, city, country, pdf_url=None):
    subject = build_subject(name, year, month, day, hour, minute, city, country)
    planets = [
        ("Sun",     subject.sun),
        ("Moon",    subject.moon),
        ("Mercury", subject.mercury),
        ("Venus",   subject.venus),
        ("Mars",    subject.mars),
        ("Jupiter", subject.jupiter),
        ("Saturn",  subject.saturn),
        ("Uranus",  subject.uranus),
        ("Neptune", subject.neptune),
        ("Pluto",   subject.pluto),
    ]
    planet_lines = "\n".join(
        f"- {pname} in {pobj.sign} (House {getattr(pobj, 'house', '?')})"
        for pname, pobj in planets
    )
    chiron      = subject.chiron
    lilith      = subject.mean_lilith
    north_node  = subject.mean_north_lunar_node
    south_node  = subject.mean_south_lunar_node
    fortune     = subject.pars_fortunae
    modern_points = [
        ("Chiron (the wound that becomes wisdom)", chiron),
        ("Black Moon Lilith (the raw, instinctual self)", lilith),
        ("North Node (growth direction / soul purpose this lifetime)", north_node),
        ("South Node (innate gifts / old patterns to move beyond)", south_node),
        ("Part of Fortune (where ease and good fortune flow)", fortune),
    ]
    modern_lines = "\n".join(
        f"- {pname}: {pobj.sign} (House {getattr(pobj, 'house', '?')})"
        for pname, pobj in modern_points
    )
    asc_sign = subject.first_house.sign
    mc_sign  = subject.tenth_house.sign
    sun_code  = get_sign_code(subject.sun.sign)
    moon_code = get_sign_code(subject.moon.sign)
    asc_code  = get_sign_code(asc_sign)
    sun_symbol,  sun_color  = ZODIAC_SYMBOLS.get(sun_code,  ("☉", "#FFA500"))
    moon_symbol, moon_color = ZODIAC_SYMBOLS.get(moon_code, ("☽", "#87CEEB"))
    asc_symbol,  asc_color  = ZODIAC_SYMBOLS.get(asc_code,  ("↑", "#9B59B6"))
    sun_name  = SIGN_NAMES.get(sun_code,  subject.sun.sign)
    moon_name = SIGN_NAMES.get(moon_code, subject.moon.sign)
    asc_name  = SIGN_NAMES.get(asc_code,  asc_sign)

    prompt = f"""You are an experienced, warm and insightful astrologer. Write a personalised birth chart interpretation for {name}, born on {day}/{month}/{year} at {hour:02d}:{minute:02d} in {city}, {country}.

Their chart details:
- Ascendant (Rising Sign): {asc_sign}
- Midheaven (MC): {mc_sign}
{planet_lines}

Their modern & sensitive points:
{modern_lines}

Structure your response using EXACTLY these section headings, in this exact order, each on its own line starting with "## " (two hash symbols and a space), with the section's writing directly beneath it. Do not add, remove, rename, or reorder headings. Do not use any other markdown (no bullet points, no bold, no numbered lists) — just plain flowing paragraphs under each heading:
## Your Chart at a Glance
## Sun
## Moon
## Ascendant
## Key Planetary Placements
## Chiron
## Lilith
## The Lunar Nodes
## Part of Fortune
## Your Path Forward

Guidance for each section:
- Your Chart at a Glance: a brief, engaging introduction to their overall chart energy (2-3 sentences).
- Sun / Moon / Ascendant: what each reveals about their personality, emotions, and outer self — one focused paragraph each.
- Key Planetary Placements: Mercury, Venus, Mars, Jupiter, Saturn, Uranus, Neptune and Pluto woven into flowing paragraphs (not a list), covering what matters most for this person's life.
- Chiron: the core wound, and how it becomes a gift once faced honestly.
- Lilith: the instinctual, unapologetic part of {name} that may have been suppressed or misunderstood, and how to reclaim it.
- The Lunar Nodes: the pull between old comfortable patterns (South Node) and the growth path this lifetime is asking for (North Node).
- Part of Fortune: a short, warm note on where natural ease and good fortune show up for them.
- Your Path Forward: a warm, encouraging closing paragraph about their life path, tying the themes together.

Total length approximately 900-1200 words across all sections. Write directly to {name} in second person (you/your). Be warm, insightful and specific — avoid generic statements. Keep an emotionally intelligent, non-fatalistic tone for the Chiron/Lilith/Nodes sections — these are invitations, not verdicts."""

    interpretation = call_groq(prompt)
    html_content = format_sectioned_interpretation(interpretation)

    def modern_card(label, symbol_key, pobj):
        symbol, color = MODERN_POINT_SYMBOLS[symbol_key]
        sign_code = get_sign_code(pobj.sign)
        sign_name = SIGN_NAMES.get(sign_code, pobj.sign)
        house = str(getattr(pobj, "house", "")).replace("_", " ")
        return f"""
    <div class="sign-card">
      <div class="sign-label">{label}</div>
      <div class="sign-symbol" style="color:{color}">{symbol}</div>
      <div class="sign-name">{sign_name}</div>
      <div class="sign-house">{house}</div>
    </div>"""

    cards_html = f"""
    <div class="sign-card">
      <div class="sign-label">☉ Sun Sign</div>
      <div class="sign-symbol" style="color:{sun_color}">{sun_symbol}</div>
      <div class="sign-name">{sun_name}</div>
    </div>
    <div class="sign-card">
      <div class="sign-label">☽ Moon Sign</div>
      <div class="sign-symbol" style="color:{moon_color}">{moon_symbol}</div>
      <div class="sign-name">{moon_name}</div>
    </div>
    <div class="sign-card">
      <div class="sign-label">↑ Rising Sign</div>
      <div class="sign-symbol" style="color:{asc_color}">{asc_symbol}</div>
      <div class="sign-name">{asc_name}</div>
    </div>""" + (
        modern_card("⚷ Chiron", "chiron", chiron)
        + modern_card("⚸ Lilith", "lilith", lilith)
        + modern_card("☊ North Node", "north_node", north_node)
        + modern_card("☋ South Node", "south_node", south_node)
        + modern_card("⊗ Fortune", "fortune", fortune)
    )

    return render_report_page(
        "Birth Chart Interpretation", name, city, country, day, month, year, hour, minute,
        cards_html, html_content, pdf_url=pdf_url
    )

def parse_common_args(args):
    year   = int(args["year"])
    month  = int(args["month"])
    day    = int(args["day"])
    hour   = int(args.get("hour", 12))
    minute = int(args.get("minute", 0))
    city    = args["city"]
    country = args["country"]
    name    = args.get("name", "Your")
    return name, year, month, day, hour, minute, city, country

@app.route("/interpret")
def interpret():
    try:
        name, year, month, day, hour, minute, city, country = parse_common_args(request.args)
        token = uuid.uuid4().hex[:12]
        pdf_url = f"/interpret-pdf?token={token}"
        html = build_interpretation_html(name, year, month, day, hour, minute, city, country, pdf_url=pdf_url)
        cache_store(token, html)
        return Response(html, mimetype="text/html")
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Interpretation failed", "detail": str(e)}), 500

@app.route("/interpret-pdf")
def interpret_pdf():
    try:
        token = request.args.get("token")
        html = cache_get(token) if token else None
        if html is None:
            # No cache hit (expired, or someone linked directly to this route) —
            # fall back to generating fresh. pdf_url=None hides the download
            # button inside the PDF itself, since it would be meaningless there.
            name, year, month, day, hour, minute, city, country = parse_common_args(request.args)
            html = build_interpretation_html(name, year, month, day, hour, minute, city, country, pdf_url=None)
        else:
            name = request.args.get("name", "Your")
        pdf_bytes = weasyprint.HTML(string=html).write_pdf()
        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_filename(name)}-birth-chart.pdf"'
            }
        )
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "PDF generation failed", "detail": str(e)}), 500

# Tarot of Oraclyn renames the four traditional court cards. Fed to the AI
# as a stated fact (not left for it to infer/guess) so it can accurately
# reference the traditional Rider-Waite-style equivalent when it's helpful,
# without ever getting the correspondence wrong.
COURT_CARD_TRADITIONAL_NAMES = {
    "Messenger": "Page",
    "Warrior": "Knight",
    "Matriarch": "Queen",
    "Visionary": "King",
}

def traditional_court_card_note(title):
    """Returns a short factual note if this card is one of Tarot of
    Oraclyn's renamed court cards, mapping it to its traditional name
    (e.g. "Messenger of Pentacles" -> "Page of Pentacles"). Returns ""
    for any card that isn't a renamed court card."""
    if not title:
        return ""
    first_word = title.strip().split(" ")[0]
    traditional = COURT_CARD_TRADITIONAL_NAMES.get(first_word)
    if not traditional:
        return ""
    traditional_title = title.replace(first_word, traditional, 1)
    return (
        f' In traditional tarot systems such as Rider-Waite, this card corresponds '
        f'to the {traditional_title} — mention this correspondence naturally if it fits, '
        f'without dwelling on it.'
    )

@app.route("/tarot-reading", methods=["POST"])
def tarot_reading():
    try:
        data = request.get_json(force=True, silent=True) or {}
        card_title = (data.get("cardTitle") or "").strip()
        upright = (data.get("upright") or "").strip()
        reversed_meaning = (data.get("reversedMeaning") or "").strip()
        animal = (data.get("animal") or "").strip()
        animal_meaning = (data.get("animalMeaning") or "").strip()
        question = (data.get("question") or "").strip()
        orientation = (data.get("orientation") or "upright").strip().lower()
        is_reversed = orientation == "reversed"
        if not card_title:
            return jsonify({"error": "cardTitle is required"}), 400
        if not question:
            question = "What do I need to know right now?"
        if is_reversed:
            if reversed_meaning:
                grounding = f'This card was drawn reversed. Its reversed meaning in this deck: "{reversed_meaning}"'
            else:
                grounding = (
                    f'This card was drawn reversed. No specific written reversed meaning was provided — '
                    f'interpret it as the upright meaning turned inward: blocked, delayed, internalized, or '
                    f'not yet fully expressed, rather than a "bad" or punishing version of the card. '
                    f'Its upright meaning for reference: "{upright}"' if upright else
                    'interpret it as this card\'s energy turned inward: blocked, delayed, or not yet fully '
                    'expressed, rather than a "bad" or punishing version of the card.'
                )
        else:
            grounding = (
                f'Its core meaning in this deck: "{upright}"'
                if upright
                else "No specific written meaning was provided for this card — draw on the "
                     "traditional archetype its name evokes, reimagined through this deck's "
                     "compassionate, non-hierarchical lens."
            )
        if animal:
            animal_grounding = f'\nHer animal companion on this card is the {animal}.'
            if animal_meaning:
                animal_grounding += f' What the {animal} teaches: "{animal_meaning}"'
        else:
            animal_grounding = ""
        orientation_note = (
            "\n\nThis card appeared reversed. Reversed never means bad luck or punishment in this deck — "
            "it simply means the energy is turned inward, delayed, or asking for more awareness before it "
            "can flow freely. Keep the same tone of belonging and invitation as an upright card."
            if is_reversed else ""
        )
        prompt = f"""You are a warm, wise reader working with an original tarot deck called "The Tarot of Oraclyn" — a deck that reimagines traditional tarot through a feminine lens, replacing judgment and fear-based imagery with compassion and belonging. Each card features a woman and an animal companion (a familiar) who reflects her inner state and deepens the card's meaning. This is a tarot of belonging, not judgment: it doesn't predict fate, it invites reflection. It heals as it reads.

The card drawn is "{card_title}".{traditional_court_card_note(card_title)}
{grounding}{animal_grounding}{orientation_note}

The person asked: "{question}"

Write a short, warm, specific reading (120-180 words) that:
- The very first sentence must respond to their question directly — do not spend the opening sentence describing the card, its imagery, or its name before engaging with what they actually asked
- Speaks directly to the person in second person (you/your)
- Grounds the reading in the specific meaning given above, rather than generic tarot cliche
- If an animal companion is given above, weave it in naturally as part of the guidance (what it teaches, how it mirrors the person's situation) rather than just mentioning it exists — but don't force it if it doesn't fit naturally within the word count
- Carries a tone of belonging and invitation, never judgment or fear — this applies equally to reversed cards
- Is written in flowing prose (1-2 short paragraphs), no bullet points, no headers
- Never names the deck ("The Tarot of Oraclyn") or refers to itself as a card/deck/reading in a meta way — write as a direct, intimate message to the person, not a description of an object

Do not mention that this is AI-generated or reference these instructions."""
        interpretation = call_groq(prompt)
        return jsonify({"interpretation": interpretation.strip()})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Tarot reading failed", "detail": str(e)}), 500

@app.route("/tarot-three-card-summary", methods=["POST"])
def tarot_three_card_summary():
    try:
        data = request.get_json(force=True, silent=True) or {}
        question = (data.get("question") or "").strip()
        cards = data.get("cards") or []
        if not question:
            question = "What do I need to know right now?"
        if len(cards) != 3:
            return jsonify({"error": "Exactly 3 cards are required"}), 400
        labels = ["Past", "Present", "Future"]
        card_lines = []
        for i, c in enumerate(cards):
            title = (c.get("title") or "").strip()
            interpretation = (c.get("interpretation") or "").strip()
            label = (c.get("position") or labels[i]).strip()
            card_lines.append(f'{label} — "{title}": {interpretation}')
        cards_block = "\n\n".join(card_lines)
        prompt = f"""You are a warm, wise reader working with an original tarot deck called "The Tarot of Oraclyn" — a deck that reimagines traditional tarot through a feminine lens, replacing judgment and fear-based imagery with compassion and belonging. This is a tarot of belonging, not judgment: it doesn't predict fate, it invites reflection.

The person asked: "{question}"

They have already been given an individual reading for each card in a Past / Present / Future spread:
{cards_block}

Write a short, cohesive closing synthesis (150-220 words) that weaves these three readings into a single narrative arc addressing their question — showing how the Past influence shaped the Present situation, and where the Future card points from here. Do not simply repeat or re-summarize the individual card meanings; synthesize them into a fresh, unified insight about the overall arc.

Write directly to the person in second person (you/your). Carry a tone of belonging and invitation, never judgment or fear. Write in flowing prose (1-2 short paragraphs), no bullet points, no headers. Never name the deck ("The Tarot of Oraclyn") or refer to itself as a card/deck/reading in a meta way. Do not mention that this is AI-generated or reference these instructions."""
        summary = call_groq(prompt)
        return jsonify({"summary": summary.strip()})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Three-card summary failed", "detail": str(e)}), 500

@app.route("/tarot-celtic-cross-summary", methods=["POST"])
def tarot_celtic_cross_summary():
    try:
        data = request.get_json(force=True, silent=True) or {}
        question = (data.get("question") or "").strip()
        cards = data.get("cards") or []
        if not question:
            question = "What do I need to know right now?"
        if len(cards) != 10:
            return jsonify({"error": "Exactly 10 cards are required"}), 400
        # Unlike the 3-card spread, these cards do NOT come with a pre-generated
        # "interpretation" — getCelticCrossSpread returns raw card data only, to
        # avoid firing 10 separate Groq calls per draw. So this prompt is built
        # directly from each card's title/meaning/animal fields instead.
        card_lines = []
        for c in cards:
            position = (c.get("position") or "").strip()
            title = (c.get("title") or "").strip()
            orientation = (c.get("orientation") or "upright").strip().lower()
            meaning = (c.get("meaning") or "").strip()
            line = f'{position} — "{title}"'
            if orientation == "reversed":
                line += " (reversed)"
            if meaning:
                line += f': {meaning}'
            card_lines.append(line)
        cards_block = "\n\n".join(card_lines)
        prompt = f"""You are a warm, wise reader working with an original tarot deck called "The Tarot of Oraclyn" — a deck that reimagines traditional tarot through a feminine lens, replacing judgment and fear-based imagery with compassion and belonging. This is a tarot of belonging, not judgment: it doesn't predict fate, it invites reflection.

The person asked: "{question}"

They have drawn a ten-card Celtic Cross spread. Here are the ten positions, in order, each with its card, orientation, and meaning:
{cards_block}

Write this as a single, flowing narrative — a genuine mystical journey of self-discovery, almost an initiation — that moves through these ten positions in the order given, from Present through to the Final Outcome. Treat each position as a stage along this voyage rather than a disconnected fact to list:
- Continually tie the narrative back to their actual question. Don't just describe each card in the abstract — show how each stage speaks to what they specifically asked.
- Build genuine forward motion and arc, the way an experienced reader would talk someone through a full spread out loud — not ten separate mini-paragraphs stitched together, but one continuous voyage with a beginning, a turning point, and an arrival.
- Where reversed cards appear, treat them as the energy turned inward, delayed, or asking for more awareness — never as bad luck or punishment.
- Let the ending (Final Outcome) land with genuine weight — this is the arrival point of the initiation, not just another stage.

Write directly to the person in second person (you/your). Carry a tone of belonging and invitation throughout, never judgment or fear. Write in flowing prose, no bullet points, no headers, no numbered stages. Length approximately 400-500 words — enough room for a real journey across ten stages, but still one continuous piece, not ten mini-sections. Never name the deck ("The Tarot of Oraclyn") or refer to itself as a card/deck/reading in a meta way. Do not mention that this is AI-generated or reference these instructions."""
        summary = call_groq(prompt)
        return jsonify({"summary": summary.strip()})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Celtic Cross summary failed", "detail": str(e)}), 500

PDF_TEMP_DIR = "/tmp/celtic_cross_pdfs"
os.makedirs(PDF_TEMP_DIR, exist_ok=True)

@app.route("/tarot-celtic-cross-pdf", methods=["POST"])
def tarot_celtic_cross_pdf():
    """Single-request PDF generation for the Celtic Cross spread.
    This still generates everything in ONE request (no separate prepare/
    download steps, avoiding the earlier in-memory-cache-goes-stale problem).
    What changed: instead of returning the PDF as a base64 string, it's saved
    to a temp file on disk and a real https:// download URL is returned.
    Why: Wix's own link mechanism (both the button .link property AND
    wixLocation.to()) only accepts standard schemes — http(s), mailto, tel —
    and throws "UnsupportedLinkTypeError" for data: or blob: URIs. So handing
    back raw base64 data was never going to work with a real Wix link/button,
    regardless of how it was encoded on the JS side. A real URL sidesteps
    that entirely.
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        question = (data.get("question") or "").strip() or "What do I need to know right now?"
        cards = data.get("cards") or []
        summary = (data.get("summary") or "").strip()
        if len(cards) != 10:
            return jsonify({"error": "Exactly 10 cards are required"}), 400
        if not summary:
            return jsonify({"error": "summary is required"}), 400
        t0 = time.time()
        cards_with_embedded_images = prefetch_card_images(cards)
        t1 = time.time()
        logger.info("Celtic Cross PDF: image prefetch took %.2fs", t1 - t0)
        html = render_celtic_cross_pdf_html(question, cards_with_embedded_images, summary)
        t2 = time.time()
        logger.info("Celtic Cross PDF: HTML build took %.2fs", t2 - t1)
        pdf_bytes = weasyprint.HTML(string=html).write_pdf()
        t3 = time.time()
        logger.info("Celtic Cross PDF: weasyprint render took %.2fs", t3 - t2)
        file_id = uuid.uuid4().hex[:16]
        file_path = os.path.join(PDF_TEMP_DIR, f"{file_id}.pdf")
        with open(file_path, "wb") as f:
            f.write(pdf_bytes)
        t4 = time.time()
        logger.info("Celtic Cross PDF: file write took %.2fs (total %.2fs)", t4 - t3, t4 - t0)
        pdf_url = f"/tarot-celtic-cross-pdf-file/{file_id}"
        return jsonify({"pdf_url": pdf_url})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "PDF generation failed", "detail": str(e)}), 500

@app.route("/tarot-celtic-cross-pdf-file/<file_id>")
def tarot_celtic_cross_pdf_file(file_id):
    """Serves a previously generated Celtic Cross PDF from disk. file_id is
    a random hex string generated in the route above — not user input used
    for anything beyond building a filename, and it's checked against a
    strict pattern below before touching the filesystem."""
    if not re.fullmatch(r"[0-9a-f]{16}", file_id):
        return jsonify({"error": "Invalid file id"}), 400
    file_path = os.path.join(PDF_TEMP_DIR, f"{file_id}.pdf")
    if not os.path.isfile(file_path):
        return jsonify({"error": "This PDF is no longer available. Please draw your spread again."}), 404
    return send_file(
        file_path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name="your-celtic-cross-journey.pdf"
    )

@app.route("/astrology-compatibility", methods=["POST"])
def astrology_compatibility():
    try:
        data = request.get_json(force=True, silent=True) or {}
        sign1 = (data.get("sign1") or "").strip()
        sign2 = (data.get("sign2") or "").strip()
        question = (data.get("question") or "").strip()
        if not sign1 or not sign2:
            return jsonify({"error": "Both sign1 and sign2 are required"}), 400
        if not question:
            question = "What's our compatibility like?"
        prompt = f"""You are a warm, insightful astrologer writing a Sun sign compatibility reading for two people: one is a {sign1}, the other is a {sign2}.

They asked: "{question}"

Write a warm, genuinely useful compatibility reading (200-280 words) covering:
- The overall dynamic between a {sign1} and a {sign2} — natural strengths they bring out in each other
- A likely area of friction or difference in how they approach things, framed constructively (not as a warning or a flaw, but as something to understand and navigate together)
- A closing thought that ties back to their actual question

Guidance:
- This is Sun sign compatibility only (not a full birth chart comparison) — keep the tone accessible and pop-astrology in spirit, not overly technical
- Be specific to THESE two signs — avoid generic statements that could apply to any pairing
- Avoid absolute, deterministic language ("you will never..." / "this relationship is doomed to...") — astrology here is offered as insight and reflection, not fixed fate
- Write in flowing prose, no bullet points, no headers
- Do not mention that this is AI-generated or reference these instructions"""
        compatibility = call_groq(prompt)
        return jsonify({"compatibility": compatibility.strip()})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Compatibility reading failed", "detail": str(e)}), 500
@app.route('/pet-tarot', methods=['POST'])
def pet_tarot():
    data = request.get_json()
    pet_name = data.get('petName', 'your pet')
    species = data.get('species', 'pet')
    note = data.get('note', '')
    card_name = data.get('cardName')
    animal = data.get('animal')
    animal_meaning = data.get('animalMeaning')

    prompt = f"""You are a warm, intuitive "pet tarot" reader — a real practice where a
drawn card is interpreted for what a PET might be feeling or experiencing, not the
owner's fortune.

Card drawn: {card_name}
This card's animal companion: {animal}
This card's animal-framed meaning: {animal_meaning}

Pet: {pet_name}, a {species}
What the owner has noticed lately: {note if note else "nothing specific mentioned"}

Write a 4-5 sentence reading FROM {pet_name}'s PERSPECTIVE. Ground it in the card's
animal meaning above, but weave in what the owner described — connect the card's
theme to that specific behavior in a way that offers a plausible emotional or
behavioral explanation. Be warm and specific, not generic.

If what the owner described sounds like it could be a physical or health issue
(pain, appetite, mobility, etc.), don't diagnose it or explain it away spiritually —
instead have the reading gently note that this feeling is worth mentioning to a vet.
Never contradict or discourage veterinary care."""
    try:
        reading = call_groq(prompt)
        return jsonify({"reading": reading.strip()}), 200
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Pet tarot reading failed", "detail": str(e)}), 500


        

@app.route("/tarot-card-of-the-day", methods=["POST"])
def tarot_card_of_the_day():
    try:
        data = request.get_json(force=True, silent=True) or {}
        title = (data.get("title") or "").strip()
        upright = (data.get("upright") or "").strip()
        reversed_meaning = (data.get("reversed") or "").strip()
        animal = (data.get("animal") or "").strip()
        animal_meaning = (data.get("animalMeaning") or "").strip()
        if not title:
            return jsonify({"error": "title is required"}), 400
        animal_block = ""
        if animal:
            animal_block = f'\nHer animal companion on this card is the {animal}.'
            if animal_meaning:
                animal_block += f' What the {animal} teaches: "{animal_meaning}"'
        prompt = f"""You are a warm, wise reader working with an original tarot deck called "Tarot of Oraclyn" — a deck that reimagines traditional tarot through a compassionate, non-hierarchical lens, replacing judgment and fear-based imagery with warmth and belonging. Each card features a woman and an animal companion (a familiar) who reflects her inner state and deepens the card's meaning.

Today's card is "{title}".{traditional_court_card_note(title)}
Upright meaning: "{upright}"
Reversed meaning: "{reversed_meaning}"{animal_block}

Write a warm, grounded "Card of the Day" reflection (120-180 words) for someone visiting the site today, structured as flowing prose (no headers, no bullet points):
- Open by speaking directly to what this card's energy means for their day today (not a description of the card's imagery)
- If an animal companion is given above, weave it in naturally as part of the guidance
- Close with a gentle, non-alarming note drawing on the reversed meaning — framed as something to notice if the day feels resistant, not a warning

Write in second person (you/your). Carry a tone of belonging and invitation, never judgment or fear. Never name the deck ("Tarot of Oraclyn") or refer to itself as a card/deck/reading in a meta way. Do not mention that this is AI-generated or reference these instructions."""
        reflection = call_groq(prompt)
        return jsonify({"reflection": reflection.strip()})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Card of the day reflection failed", "detail": str(e)}), 500

@app.route("/synastry-reading", methods=["POST"])
def synastry_reading():
    try:
        data = request.get_json(force=True, silent=True) or {}

        name1 = (data.get("name1") or "Person A").strip()
        year1 = int(data.get("year1"))
        month1 = int(data.get("month1"))
        day1 = int(data.get("day1"))
        hour1 = int(data.get("hour1", 12))
        minute1 = int(data.get("minute1", 0))
        city1 = (data.get("city1") or "").strip()
        country1 = (data.get("country1") or "").strip()

        name2 = (data.get("name2") or "Person B").strip()
        year2 = int(data.get("year2"))
        month2 = int(data.get("month2"))
        day2 = int(data.get("day2"))
        hour2 = int(data.get("hour2", 12))
        minute2 = int(data.get("minute2", 0))
        city2 = (data.get("city2") or "").strip()
        country2 = (data.get("country2") or "").strip()

        if not all([city1, country1, city2, country2]):
            return jsonify({"error": "Both people's city and country are required"}), 400

        subject1 = build_subject(name1, year1, month1, day1, hour1, minute1, city1, country1)
        subject2 = build_subject(name2, year2, month2, day2, hour2, minute2, city2, country2)

        def extract_points(subject):
            return {
                "Sun": subject.sun.sign,
                "Moon": subject.moon.sign,
                "Mercury": subject.mercury.sign,
                "Venus": subject.venus.sign,
                "Mars": subject.mars.sign,
                "Jupiter": subject.jupiter.sign,
                "Saturn": subject.saturn.sign,
                "Uranus": subject.uranus.sign,
                "Neptune": subject.neptune.sign,
                "Pluto": subject.pluto.sign,
                "Ascendant": subject.first_house.sign,
                "Chiron": subject.chiron.sign,
                "Lilith": subject.mean_lilith.sign,
                "North Node": subject.mean_north_lunar_node.sign,
                "South Node": subject.mean_south_lunar_node.sign,
                "Part of Fortune": subject.pars_fortunae.sign,
            }

        points1 = extract_points(subject1)
        points2 = extract_points(subject2)

        chart_lines_1 = "\n".join(f"- {k}: {v}" for k, v in points1.items())
        chart_lines_2 = "\n".join(f"- {k}: {v}" for k, v in points2.items())

        prompt = f"""You are an experienced, warm and insightful astrologer writing a full relationship compatibility (synastry) reading for two people.

{name1}'s chart:
{chart_lines_1}

{name2}'s chart:
{chart_lines_2}

Structure your response using EXACTLY these section headings, in this exact order, each on its own line starting with "## " (two hash symbols and a space), with the section's writing directly beneath it. Do not add, remove, rename, or reorder headings. Do not use any other markdown (no bullet points, no bold, no numbered lists) — just plain flowing paragraphs under each heading:
## Overview
## Sun & Moon Dynamic
## Venus & Mars: Attraction and Friction
## Mercury: How You Communicate
## Ascendant: First Impressions
## Chiron: Shared Wounds, Shared Healing
## Lilith: The Instinctual Undercurrent
## The Lunar Nodes: Where This Connection Is Pulling You
## Part of Fortune: Where Ease Flows Between You
## Growth Edge
## Closing Thought

Guidance for each section:
- Overview: a brief, engaging 2-3 sentence introduction to the overall energy between these two charts.
- Sun & Moon Dynamic: how their core identities and emotional needs interact.
- Venus & Mars: attraction, romantic style, and where friction might show up — framed constructively, not as a warning.
- Mercury: how they talk to and understand each other.
- Ascendant: how they come across to each other day-to-day.
- Chiron: where their core wounds might mirror or trigger each other, and how facing this together can be healing rather than painful.
- Lilith: the raw, instinctual, unfiltered parts of each person this connection brings out — described with curiosity, not judgment.
- The Lunar Nodes: comparing North/South Node placements — what old patterns this relationship might surface, and what growth it's pointing toward for both people.
- Part of Fortune: a short, warm note on where natural ease and good luck show up between them.
- Growth Edge: one honest, constructive challenge area — an invitation, not a verdict.
- Closing Thought: a warm, encouraging closing paragraph tying the themes together.

Total length approximately 900-1200 words across all sections. Write directly about {name1} and {name2} by name (not just "you") so it reads as being about their specific connection. Be warm, insightful and specific — avoid generic statements that could apply to any pairing. Keep an emotionally intelligent, non-fatalistic tone throughout, especially for the Chiron/Lilith/Nodes sections — these are invitations, not verdicts. Avoid absolute, deterministic language ("you will never..." / "this relationship is doomed to...")."""

        interpretation = call_groq(prompt)
        html_content = format_sectioned_interpretation(interpretation)

        return jsonify({
            "interpretation_html": html_content,
            "raw": interpretation.strip()
        })

    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Synastry reading failed", "detail": str(e)}), 500

SYNASTRY_PDF_TEMP_DIR = "/tmp/synastry_pdfs"
os.makedirs(SYNASTRY_PDF_TEMP_DIR, exist_ok=True)

@app.route("/synastry-pdf", methods=["POST"])
def synastry_pdf():
    """Single-request PDF generation for the Full Compatibility Report.
    Takes the interpretation_html the page already generated via
    /synastry-reading and passes it straight through — this route never
    calls Groq itself, so the PDF always matches exactly what the visitor
    saw on screen, and no extra AI cost is incurred per download.
    Same disk-file + real https:// URL pattern as the Celtic Cross PDF,
    for the same reason: Wix's own link mechanism (button .link property
    and wixLocation.to()) only accepts http(s)/mailto/tel — not data: or
    blob: URIs.
    """
    try:
        data = request.get_json(force=True, silent=True) or {}

        name1 = (data.get("name1") or "Person A").strip()
        city1 = (data.get("city1") or "").strip()
        country1 = (data.get("country1") or "").strip()

        name2 = (data.get("name2") or "Person B").strip()
        city2 = (data.get("city2") or "").strip()
        country2 = (data.get("country2") or "").strip()

        html_content = (data.get("interpretation_html") or "").strip()
        if not html_content:
            return jsonify({"error": "interpretation_html is required"}), 400

        html = render_synastry_pdf_html(name1, city1, country1, name2, city2, country2, html_content)
        pdf_bytes = weasyprint.HTML(string=html).write_pdf()

        file_id = uuid.uuid4().hex[:16]
        file_path = os.path.join(SYNASTRY_PDF_TEMP_DIR, f"{file_id}.pdf")
        with open(file_path, "wb") as f:
            f.write(pdf_bytes)

        pdf_url = f"/synastry-pdf-file/{file_id}"
        return jsonify({"pdf_url": pdf_url})

    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "PDF generation failed", "detail": str(e)}), 500

@app.route("/synastry-pdf-file/<file_id>")
def synastry_pdf_file(file_id):
    """Serves a previously generated Full Compatibility Report PDF from disk.
    file_id is a random hex string generated in the route above — checked
    against a strict pattern below before touching the filesystem."""
    if not re.fullmatch(r"[0-9a-f]{16}", file_id):
        return jsonify({"error": "Invalid file id"}), 400
    file_path = os.path.join(SYNASTRY_PDF_TEMP_DIR, f"{file_id}.pdf")
    if not os.path.isfile(file_path):
        return jsonify({"error": "This PDF is no longer available. Please generate your report again."}), 404
    return send_file(
        file_path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name="full-compatibility-report.pdf"
    )

def build_transit_interpretation_html(name, year, month, day, hour, minute, city, country):
    """Builds a monthly transit forecast: the person's fixed natal placements
    compared against today's actual sky. Deliberately mirrors the synastry
    route's approach (list each side's planet signs, let Groq do the
    interpretive weaving) rather than computing precise aspect angles or
    house-overlay transits — same low-risk, proven pattern already running
    in production for the Full Compatibility Report.

    Note: the "today's sky" subject reuses the person's birth city/country
    purely to satisfy kerykeion's geonames requirement — planetary SIGN
    positions are location-independent, so this doesn't affect accuracy.
    Only house cusps would differ by location, and this route only reports
    transiting planets by sign, not by house, so that's not a concern here."""
    natal_subject = build_subject(name, year, month, day, hour, minute, city, country)

    now = datetime.now()
    transit_subject = build_subject(
        "Current Sky", now.year, now.month, now.day, now.hour, now.minute, city, country
    )

    natal_planets = [
        ("Sun", natal_subject.sun), ("Moon", natal_subject.moon), ("Mercury", natal_subject.mercury),
        ("Venus", natal_subject.venus), ("Mars", natal_subject.mars), ("Jupiter", natal_subject.jupiter),
        ("Saturn", natal_subject.saturn), ("Uranus", natal_subject.uranus),
        ("Neptune", natal_subject.neptune), ("Pluto", natal_subject.pluto),
    ]
    natal_lines = "\n".join(
        f"- {pname} in {pobj.sign} (House {getattr(pobj, 'house', '?')})"
        for pname, pobj in natal_planets
    )
    natal_asc = natal_subject.first_house.sign

    transit_planets = [
        ("Sun", transit_subject.sun), ("Moon", transit_subject.moon), ("Mercury", transit_subject.mercury),
        ("Venus", transit_subject.venus), ("Mars", transit_subject.mars), ("Jupiter", transit_subject.jupiter),
        ("Saturn", transit_subject.saturn), ("Uranus", transit_subject.uranus),
        ("Neptune", transit_subject.neptune), ("Pluto", transit_subject.pluto),
    ]
    transit_lines = "\n".join(
        f"- Transiting {pname} in {pobj.sign}"
        for pname, pobj in transit_planets
    )

    today_str = now.strftime("%d %B %Y")

    prompt = f"""You are an experienced, warm and insightful astrologer writing a personalised monthly forecast for {name}, born on {day}/{month}/{year} at {hour:02d}:{minute:02d} in {city}, {country}. Today's date is {today_str}.

{name}'s natal chart:
- Ascendant (Rising Sign): {natal_asc}
{natal_lines}

Today's sky (current planetary positions):
{transit_lines}

Structure your response using EXACTLY these section headings, in this exact order, each on its own line starting with "## " (two hash symbols and a space), with the section's writing directly beneath it. Do not add, remove, rename, or reorder headings. Do not use any other markdown (no bullet points, no bold, no numbered lists) — just plain flowing paragraphs under each heading:
## This Month's Energy
## Major Influences
## Love & Relationships
## Career & Ambition
## Growth & Challenges
## What to Watch For
## Closing Thought

Guidance for each section (word counts are minimums — treat them as a floor, not a target to stop at):
- This Month's Energy (130-160 words): an engaging overview of the overall mood this month brings for {name}, based on how today's sky interacts with their natal chart.
- Major Influences (180-220 words): the most significant current planetary movements and what they mean specifically for {name}'s chart — weave in their natal placements, don't just describe the transits in the abstract. Cover more than one planetary influence here in real depth.
- Love & Relationships (150-180 words): what this period brings for {name}'s romantic and close relationships, grounded in their natal Venus/Mars and the current sky.
- Career & Ambition (150-180 words): what this period brings for {name}'s work, ambitions and direction, grounded in their natal Saturn/Jupiter and the current sky.
- Growth & Challenges (150-180 words): an honest, constructive look at where {name} might feel friction or be asked to grow this month — framed as an invitation, not a warning.
- What to Watch For (150-180 words): a few specific, grounded pointers on timing or themes to notice in the coming weeks.
- Closing Thought (100-130 words): this must stay grounded in astrology, NOT generic motivational language. Explicitly name and briefly re-tie together 2-3 of the specific placements or themes already covered above (name the actual planets/signs) into one cohesive final takeaway for the month. Do not use vague uplift phrases like "you've got this," "trust the universe," "you're a shining star," or similar generic encouragement — every sentence in this section should still be doing real astrological work, not just cheerleading.

Total length approximately 1100-1300 words across all sections — treat this as a minimum to reach, not a ceiling; err on the side of writing more rather than less within each section. Write directly to {name} in second person (you/your). Be warm, insightful and specific — avoid generic statements that could apply to any month or any person. Avoid absolute, deterministic language ("you will definitely..." / "this will certainly happen") — astrology here is offered as insight and reflection, not fixed fate.

Important accuracy note: you have only been given each planet's SIGN placement above — not exact degrees, houses for the transiting planets, or calculated aspects between them. Do NOT invent or name specific aspects (conjunct, square, trine, sextile, opposition, etc.) between a transiting planet and a natal planet, and do NOT state that a transiting planet is "in" a specific natal house — none of that has actually been calculated, and guessing at it risks being technically wrong. Instead, write impressionistically about how the transiting sign's energy interacts with the natal placement's sign and house (e.g., "Transiting Mercury's presence in Cancer brings a more intuitive tone to how you communicate, especially given your natal Mercury's home in thoughtful Capricorn") — evocative and specific to these two signs, without claiming a precise geometric relationship you weren't given."""

    interpretation = call_groq(prompt)
    html_content = format_sectioned_interpretation(interpretation)
    meta_line = (
        f'<p style="text-align:center; font-style:italic; color:#8a6d3b; '
        f'font-size:13px; letter-spacing:0.5px; margin-bottom:30px;">'
        f'✦ Forecast generated {today_str} — your outlook for the next 30 days ahead ✦</p>'
    )
    return meta_line + html_content

@app.route("/monthly-transit-reading", methods=["POST"])
def monthly_transit_reading():
    try:
        data = request.get_json(force=True, silent=True) or {}

        name = (data.get("name") or "Your").strip()
        year = int(data.get("year"))
        month = int(data.get("month"))
        day = int(data.get("day"))
        hour = int(data.get("hour", 12))
        minute = int(data.get("minute", 0))
        city = (data.get("city") or "").strip()
        country = (data.get("country") or "").strip()

        if not city or not country:
            return jsonify({"error": "City and country are required"}), 400

        html_content = build_transit_interpretation_html(name, year, month, day, hour, minute, city, country)

        return jsonify({
            "interpretation_html": html_content
        })

    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Monthly transit reading failed", "detail": str(e)}), 500

# Extra styles specific to the Monthly Transit Forecast PDF (simple
# name/location sub-header, no couple layout needed). Kept separate from
# REPORT_STYLE for the same reason as the other per-report style blocks.
TRANSIT_PDF_STYLE = """
  .transit-header-name { text-align: center; padding: 0 20px 30px; background: #0d1b2a; }
  .transit-meta { color: rgba(255,255,255,0.5); font-size: 11px; letter-spacing: 1px; margin-top: 6px; }
"""

def render_transit_pdf_html(name, city, country, html_content):
    """Builds the full HTML for a Monthly Transit Forecast keepsake PDF.
    Takes the interpretation_html already generated by /monthly-transit-reading
    (passed straight through, not regenerated here) so the PDF always matches
    exactly what the person saw on-screen and no second Groq call is made."""
    stars = stars_svg(7, 7, 2026)
    today_str = datetime.now().strftime("%d %B %Y")
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Monthly Transit Forecast — {name}</title>
<style>{REPORT_STYLE}{TRANSIT_PDF_STYLE}</style>
</head>
<body>
<div class="page">
  <div class="header">
    <svg viewBox="0 0 800 200" preserveAspectRatio="xMidYMid slice" xmlns="http://www.w3.org/2000/svg">
      {stars}
      <circle cx="720" cy="50" r="35" fill="#c9a96e" opacity="0.12"/>
      <circle cx="735" cy="45" r="28" fill="#0d1b2a" opacity="1"/>
    </svg>
    <div class="header-content">
      <div class="gold">✦ Monthly Transit Forecast ✦</div>
      <h1>{name}</h1>
    </div>
  </div>
  <div class="transit-header-name">
    <div class="transit-meta">{city}, {country} &nbsp;·&nbsp; Generated {today_str}</div>
  </div>
  <div class="body">
    <div class="divider">✦ ✦ ✦</div>
    {html_content}
    <div class="divider">✦ ✦ ✦</div>
  </div>
  <div class="footer">Oraclyn &nbsp;✦&nbsp; [www.oraclyn.fr](https://www.oraclyn.fr)</div>
</div>
</body>
</html>"""

MONTHLY_TRANSIT_PDF_TEMP_DIR = "/tmp/monthly_transit_pdfs"
os.makedirs(MONTHLY_TRANSIT_PDF_TEMP_DIR, exist_ok=True)

@app.route("/monthly-transit-pdf", methods=["POST"])
def monthly_transit_pdf():
    """Single-request PDF generation for the Monthly Transit Forecast.
    Same disk-file + real https:// URL pattern as the synastry PDF route,
    for the same reason: Wix's link mechanism only accepts http(s)/mailto/tel,
    not data:/blob: URIs."""
    try:
        data = request.get_json(force=True, silent=True) or {}

        name = (data.get("name") or "Your").strip()
        city = (data.get("city") or "").strip()
        country = (data.get("country") or "").strip()
        html_content = (data.get("interpretation_html") or "").strip()

        if not html_content:
            return jsonify({"error": "interpretation_html is required"}), 400

        html = render_transit_pdf_html(name, city, country, html_content)
        pdf_bytes = weasyprint.HTML(string=html).write_pdf()

        file_id = uuid.uuid4().hex[:16]
        file_path = os.path.join(MONTHLY_TRANSIT_PDF_TEMP_DIR, f"{file_id}.pdf")
        with open(file_path, "wb") as f:
            f.write(pdf_bytes)

        pdf_url = f"/monthly-transit-pdf-file/{file_id}"
        return jsonify({"pdf_url": pdf_url})

    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "PDF generation failed", "detail": str(e)}), 500

@app.route("/monthly-transit-pdf-file/<file_id>")
def monthly_transit_pdf_file(file_id):
    """Serves a previously generated Monthly Transit Forecast PDF from disk.
    file_id is a random hex string generated in the route above — checked
    against a strict pattern below before touching the filesystem."""
    if not re.fullmatch(r"[0-9a-f]{16}", file_id):
        return jsonify({"error": "Invalid file id"}), 400
    file_path = os.path.join(MONTHLY_TRANSIT_PDF_TEMP_DIR, f"{file_id}.pdf")
    if not os.path.isfile(file_path):
        return jsonify({"error": "This PDF is no longer available. Please generate your forecast again."}), 404
    return send_file(
        file_path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name="monthly-transit-forecast.pdf"
    )

def build_relationship_transit_interpretation_html(name1, year1, month1, day1, hour1, minute1, city1, country1,
                                                     name2, year2, month2, day2, hour2, minute2, city2, country2):
    """Builds a relationship transit forecast: both people's fixed natal
    placements compared against today's actual shared sky. Same
    low-risk pattern as build_transit_interpretation_html (sign-based,
    no invented aspects/houses), just extended to two natal charts instead
    of one. The "today's sky" subject reuses Person 1's city/country purely
    to satisfy kerykeion's geonames requirement — sign positions are
    location-independent, so this doesn't affect accuracy."""
    subject1 = build_subject(name1, year1, month1, day1, hour1, minute1, city1, country1)
    subject2 = build_subject(name2, year2, month2, day2, hour2, minute2, city2, country2)

    now = datetime.now()
    transit_subject = build_subject(
        "Current Sky", now.year, now.month, now.day, now.hour, now.minute, city1, country1
    )

    def natal_lines_for(subject):
        planets = [
            ("Sun", subject.sun), ("Moon", subject.moon), ("Mercury", subject.mercury),
            ("Venus", subject.venus), ("Mars", subject.mars), ("Jupiter", subject.jupiter),
            ("Saturn", subject.saturn), ("Uranus", subject.uranus),
            ("Neptune", subject.neptune), ("Pluto", subject.pluto),
        ]
        lines = "\n".join(
            f"- {pname} in {pobj.sign} (House {getattr(pobj, 'house', '?')})"
            for pname, pobj in planets
        )
        return lines, subject.first_house.sign

    natal_lines_1, asc1 = natal_lines_for(subject1)
    natal_lines_2, asc2 = natal_lines_for(subject2)

    transit_planets = [
        ("Sun", transit_subject.sun), ("Moon", transit_subject.moon), ("Mercury", transit_subject.mercury),
        ("Venus", transit_subject.venus), ("Mars", transit_subject.mars), ("Jupiter", transit_subject.jupiter),
        ("Saturn", transit_subject.saturn), ("Uranus", transit_subject.uranus),
        ("Neptune", transit_subject.neptune), ("Pluto", transit_subject.pluto),
    ]
    transit_lines = "\n".join(
        f"- Transiting {pname} in {pobj.sign}"
        for pname, pobj in transit_planets
    )

    today_str = now.strftime("%d %B %Y")

    prompt = f"""You are an experienced, warm and insightful astrologer writing a personalised relationship transit forecast for {name1} and {name2}. Today's date is {today_str}.

{name1}'s natal chart:
- Ascendant (Rising Sign): {asc1}
{natal_lines_1}

{name2}'s natal chart:
- Ascendant (Rising Sign): {asc2}
{natal_lines_2}

Today's sky (current planetary positions, shared by both of them):
{transit_lines}

Structure your response using EXACTLY these section headings, in this exact order, each on its own line starting with "## " (two hash symbols and a space), with the section's writing directly beneath it. Do not add, remove, rename, or reorder headings. Do not use any other markdown (no bullet points, no bold, no numbered lists) — just plain flowing paragraphs under each heading:
## This Month for You Two
## Where the Sky Is Pulling You Together
## Where It's Creating Friction
## Communication This Month
## Romance & Connection Right Now
## What to Watch For Together
## Closing Thought

Guidance for each section (word counts are minimums — treat them as a floor, not a target to stop at):
- This Month for You Two (130-160 words): the overall relational weather right now, based on how today's sky interacts with both {name1}'s and {name2}'s natal charts together.
- Where the Sky Is Pulling You Together (180-220 words): the most significant current planetary movements and how they specifically favor connection between {name1} and {name2} right now — weave in both people's natal placements, don't just describe the transits in the abstract.
- Where It's Creating Friction (150-180 words): an honest, constructive look at where the current sky might create friction or misunderstanding between them right now — framed as something to navigate together, not a warning.
- Communication This Month (150-180 words): how {name1} and {name2} are likely to talk to and understand each other under today's sky, grounded in both natal Mercury placements.
- Romance & Connection Right Now (150-180 words): what this period brings for their romantic and physical connection, grounded in both natal Venus/Mars placements and the current sky.
- What to Watch For Together (150-180 words): a few specific, grounded pointers on timing or themes for this couple to notice in the coming weeks.
- Closing Thought (100-130 words): this must stay grounded in astrology, NOT generic motivational language. Explicitly name and briefly re-tie together 2-3 of the specific placements or themes already covered above (name the actual planets/signs) into one cohesive final takeaway for the two of them this month. Do not use vague uplift phrases like "you've got this," "trust the universe," or similar generic encouragement — every sentence in this section should still be doing real astrological work, not just cheerleading.

Total length approximately 1100-1300 words across all sections — treat this as a minimum to reach, not a ceiling; err on the side of writing more rather than less within each section. Write directly about {name1} and {name2} by name (not just "you") so it reads as being about their specific connection. Be warm, insightful and specific — avoid generic statements that could apply to any couple. Avoid absolute, deterministic language ("you will definitely..." / "this will certainly happen") — astrology here is offered as insight and reflection, not fixed fate.

Important accuracy note: you have only been given each planet's SIGN placement above — not exact degrees, houses for the transiting planets, or calculated aspects between them. Do NOT invent or name specific aspects (conjunct, square, trine, sextile, opposition, etc.) between a transiting planet and either person's natal planet, and do NOT state that a transiting planet is "in" a specific natal house — none of that has actually been calculated, and guessing at it risks being technically wrong. Instead, write impressionistically about how the transiting sign's energy interacts with each person's natal placement's sign and house — evocative and specific to these signs, without claiming a precise geometric relationship you weren't given."""

    interpretation = call_groq(prompt)
    html_content = format_sectioned_interpretation(interpretation)
    meta_line = (
        f'<p style="text-align:center; font-style:italic; color:#8a6d3b; '
        f'font-size:13px; letter-spacing:0.5px; margin-bottom:30px;">'
        f'✦ Forecast generated {today_str} — your outlook for the next 30 days ahead ✦</p>'
    )
    return meta_line + html_content

@app.route("/relationship-transit-reading", methods=["POST"])
def relationship_transit_reading():
    try:
        data = request.get_json(force=True, silent=True) or {}

        name1 = (data.get("name1") or "Person A").strip()
        year1 = int(data.get("year1"))
        month1 = int(data.get("month1"))
        day1 = int(data.get("day1"))
        hour1 = int(data.get("hour1", 12))
        minute1 = int(data.get("minute1", 0))
        city1 = (data.get("city1") or "").strip()
        country1 = (data.get("country1") or "").strip()

        name2 = (data.get("name2") or "Person B").strip()
        year2 = int(data.get("year2"))
        month2 = int(data.get("month2"))
        day2 = int(data.get("day2"))
        hour2 = int(data.get("hour2", 12))
        minute2 = int(data.get("minute2", 0))
        city2 = (data.get("city2") or "").strip()
        country2 = (data.get("country2") or "").strip()

        if not all([city1, country1, city2, country2]):
            return jsonify({"error": "Both people's city and country are required"}), 400

        html_content = build_relationship_transit_interpretation_html(
            name1, year1, month1, day1, hour1, minute1, city1, country1,
            name2, year2, month2, day2, hour2, minute2, city2, country2
        )

        return jsonify({
            "interpretation_html": html_content
        })

    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Relationship transit reading failed", "detail": str(e)}), 500

# Extra styles specific to the Relationship Transit Forecast PDF (two-person
# header block, same idea as SYNASTRY_PDF_STYLE). Kept separate for the same
# isolate-per-report-styling reason as the other style blocks.
RELATIONSHIP_TRANSIT_PDF_STYLE = """
  .relationship-names { display: flex; flex-wrap: wrap; justify-content: center; align-items: center; gap: 18px; background: #0d1b2a; padding: 0 20px 30px; }
  .relationship-name-block { text-align: center; padding: 10px 16px; }
  .relationship-name { color: white; font-size: 20px; font-style: italic; }
  .relationship-ampersand { color: #c9a96e; font-size: 22px; }
  .relationship-meta { color: rgba(255,255,255,0.5); font-size: 11px; letter-spacing: 1px; margin-top: 4px; }
"""

def render_relationship_transit_pdf_html(name1, city1, country1, name2, city2, country2, html_content):
    """Builds the full HTML for a Relationship Transit Forecast keepsake PDF.
    Takes the interpretation_html already generated by /relationship-transit-reading
    (passed straight through, not regenerated here) so the PDF always matches
    exactly what the couple saw on-screen and no second Groq call is made."""
    stars = stars_svg(7, 7, 2026)
    today_str = datetime.now().strftime("%d %B %Y")
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Relationship Transit Forecast — {name1} &amp; {name2}</title>
<style>{REPORT_STYLE}{RELATIONSHIP_TRANSIT_PDF_STYLE}</style>
</head>
<body>
<div class="page">
  <div class="header">
    <svg viewBox="0 0 800 200" preserveAspectRatio="xMidYMid slice" xmlns="http://www.w3.org/2000/svg">
      {stars}
      <circle cx="720" cy="50" r="35" fill="#c9a96e" opacity="0.12"/>
      <circle cx="735" cy="45" r="28" fill="#0d1b2a" opacity="1"/>
    </svg>
    <div class="header-content">
      <div class="gold">✦ Relationship Transit Forecast ✦</div>
      <h1>{name1} &amp; {name2}</h1>
    </div>
  </div>
  <div class="relationship-names">
    <div class="relationship-name-block">
      <div class="relationship-name">{name1}</div>
      <div class="relationship-meta">{city1}, {country1}</div>
    </div>
    <div class="relationship-ampersand">✦</div>
    <div class="relationship-name-block">
      <div class="relationship-name">{name2}</div>
      <div class="relationship-meta">{city2}, {country2}</div>
    </div>
  </div>
  <div class="body">
    <div class="divider">✦ ✦ ✦</div>
    {html_content}
    <div class="divider">✦ ✦ ✦</div>
  </div>
  <div class="footer">Oraclyn &nbsp;✦&nbsp; [www.oraclyn.fr](https://www.oraclyn.fr)</div>
</div>
</body>
</html>"""

RELATIONSHIP_TRANSIT_PDF_TEMP_DIR = "/tmp/relationship_transit_pdfs"
os.makedirs(RELATIONSHIP_TRANSIT_PDF_TEMP_DIR, exist_ok=True)

@app.route("/relationship-transit-pdf", methods=["POST"])
def relationship_transit_pdf():
    """Single-request PDF generation for the Relationship Transit Forecast.
    Same disk-file + real https:// URL pattern as the other PDF routes,
    for the same reason: Wix's link mechanism only accepts http(s)/mailto/tel,
    not data:/blob: URIs."""
    try:
        data = request.get_json(force=True, silent=True) or {}

        name1 = (data.get("name1") or "Person A").strip()
        city1 = (data.get("city1") or "").strip()
        country1 = (data.get("country1") or "").strip()

        name2 = (data.get("name2") or "Person B").strip()
        city2 = (data.get("city2") or "").strip()
        country2 = (data.get("country2") or "").strip()

        html_content = (data.get("interpretation_html") or "").strip()
        if not html_content:
            return jsonify({"error": "interpretation_html is required"}), 400

        html = render_relationship_transit_pdf_html(name1, city1, country1, name2, city2, country2, html_content)
        pdf_bytes = weasyprint.HTML(string=html).write_pdf()

        file_id = uuid.uuid4().hex[:16]
        file_path = os.path.join(RELATIONSHIP_TRANSIT_PDF_TEMP_DIR, f"{file_id}.pdf")
        with open(file_path, "wb") as f:
            f.write(pdf_bytes)

        pdf_url = f"/relationship-transit-pdf-file/{file_id}"
        return jsonify({"pdf_url": pdf_url})

    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "PDF generation failed", "detail": str(e)}), 500

@app.route("/relationship-transit-pdf-file/<file_id>")
def relationship_transit_pdf_file(file_id):
    """Serves a previously generated Relationship Transit Forecast PDF from
    disk. file_id is a random hex string generated in the route above —
    checked against a strict pattern below before touching the filesystem."""
    if not re.fullmatch(r"[0-9a-f]{16}", file_id):
        return jsonify({"error": "Invalid file id"}), 400
    file_path = os.path.join(RELATIONSHIP_TRANSIT_PDF_TEMP_DIR, f"{file_id}.pdf")
    if not os.path.isfile(file_path):
        return jsonify({"error": "This PDF is no longer available. Please generate your forecast again."}), 404
    return send_file(
        file_path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name="relationship-transit-forecast.pdf"
    )

# --- Mercury Retrograde Right Now ---
# A free, always-current content page (no birth data needed). Unlike the
# personal forecasts above, this reports on the actual sky only, so it uses
# a fixed reference location with online=False (no geonames lookup) — a
# planet's retrograde status and sign are location-independent, so this is
# both faster and doesn't depend on the geonames API being up.
MERCURY_RETRO_REF_LAT = 51.5074
MERCURY_RETRO_REF_LNG = -0.1278
MERCURY_RETRO_REF_TZ = "Europe/London"

# Fixed, correct element per sign — fed to Groq explicitly as fact so it
# never has to guess (and never again states "the fire sign of Scorpio").
ZODIAC_ELEMENTS = {
    "Aries": "fire", "Leo": "fire", "Sagittarius": "fire",
    "Taurus": "earth", "Virgo": "earth", "Capricorn": "earth",
    "Gemini": "air", "Libra": "air", "Aquarius": "air",
    "Cancer": "water", "Scorpio": "water", "Pisces": "water",
}

def sign_element(sign_name):
    return ZODIAC_ELEMENTS.get(sign_name, "")

def build_sky_subject(dt):
    return AstrologicalSubjectFactory.from_birth_data(
        name="Sky",
        year=dt.year, month=dt.month, day=dt.day, hour=dt.hour, minute=dt.minute,
        lng=MERCURY_RETRO_REF_LNG, lat=MERCURY_RETRO_REF_LAT, tz_str=MERCURY_RETRO_REF_TZ,
        online=False,
    )

def get_mercury_retrograde_status(reference_date=None):
    """Uses kerykeion's actual calculated planetary speed/retrograde flag —
    never guessed or estimated by the AI. If Mercury is retrograde right now,
    scans backward and forward day-by-day (capped at 90 days each way,
    comfortably wider than any real Mercury retrograde period, which lasts
    about 3 weeks) to find this period's real start and end dates. If not
    retrograde, scans forward up to 200 days to find the next period's
    start date, since retrogrades occur roughly every 3-4 months."""
    now = reference_date or datetime.now()
    today = datetime(now.year, now.month, now.day)

    def check(d):
        subj = build_sky_subject(d)
        return subj.mercury.retrograde, subj.mercury.sign

    is_retro, sign = check(today)

    if is_retro:
        start_date = today
        for i in range(1, 91):
            d = today - timedelta(days=i)
            r, _ = check(d)
            if not r:
                break
            start_date = d
        end_date = today
        for i in range(1, 91):
            d = today + timedelta(days=i)
            r, _ = check(d)
            if not r:
                break
            end_date = d
        return {
            "is_retrograde": True,
            "sign": sign,
            "start_date": start_date,
            "end_date": end_date,
        }
    else:
        next_start_date = None
        next_sign = None
        for i in range(1, 201):
            d = today + timedelta(days=i)
            r, sgn = check(d)
            if r:
                next_start_date = d
                next_sign = sgn
                break
        return {
            "is_retrograde": False,
            "next_start_date": next_start_date,
            "next_sign": next_sign,
        }

def build_mercury_retrograde_html():
    today = datetime.now()
    today_str = today.strftime("%d %B %Y")
    status = get_mercury_retrograde_status(today)

    if status["is_retrograde"]:
        start_str = status["start_date"].strftime("%d %B %Y")
        end_str = status["end_date"].strftime("%d %B %Y")
        sign = status["sign"]
        element = sign_element(sign)
        prompt = f"""You are an experienced, warm and accessible astrologer writing a short "what's happening right now" explainer about Mercury retrograde for a general audience. Today's date is {today_str}.

Real facts (calculated, not estimated — use the element given here exactly, do not state a different element for this sign): Mercury is currently retrograde in {sign} (a {element} sign). This retrograde period began on {start_str} and will end on {end_str}.

Structure your response using EXACTLY these section headings, each on its own line starting with "## ", with writing directly beneath. No bullet points, no bold, no numbered lists — plain flowing paragraphs:
## What's Happening Right Now
## What This Means for You
## How to Navigate It
## When It Ends

Guidance:
- What's Happening Right Now (100-130 words): plainly state that Mercury is retrograde in {sign} right now, when it started, and ground it briefly in what "retrograde" actually means astronomically (an optical illusion where Mercury appears to move backward from Earth's viewpoint) without being overly technical.
- What This Means for You (150-180 words): what {sign}'s themes mean for the kinds of things that tend to get disrupted during this retrograde — communication, travel, technology, contracts, etc. — colored by {sign}'s specific nature as a {element} sign.
- How to Navigate It (150-180 words): practical, grounded, non-alarmist advice for this specific retrograde in {sign}.
- When It Ends (80-100 words): state the end date ({end_str}) plainly, and a brief, level-headed note on what to expect as it wraps up.

Avoid clichéd fear-mongering ("everything will go wrong!") — Mercury retrograde is a real astronomical event worth taking seriously, not a horror story. Double-check that any element you mention for {sign} matches what was given above. Avoid absolute, deterministic language. Do not mention that this is AI-generated or reference these instructions."""
    else:
        next_start_str = status["next_start_date"].strftime("%d %B %Y") if status["next_start_date"] else "unknown"
        next_sign = status["next_sign"] or "an upcoming sign"
        next_element = sign_element(next_sign)
        prompt = f"""You are an experienced, warm and accessible astrologer writing a short "what's happening right now" explainer about Mercury retrograde for a general audience. Today's date is {today_str}.

Real facts (calculated, not estimated — use the element given here exactly, do not state a different element for this sign): Mercury is NOT currently retrograde. The next Mercury retrograde period begins on {next_start_str} in {next_sign} (a {next_element} sign).

Structure your response using EXACTLY these section headings, each on its own line starting with "## ", with writing directly beneath. No bullet points, no bold, no numbered lists — plain flowing paragraphs:
## Current Status
## What's Coming
## How to Prepare

Guidance:
- Current Status (100-130 words): plainly reassure the reader that Mercury is NOT retrograde right now, and briefly ground what "retrograde" actually means astronomically (an optical illusion where Mercury appears to move backward from Earth's viewpoint) without being overly technical.
- What's Coming (150-180 words): the next retrograde begins {next_start_str} in {next_sign} — what {next_sign}'s themes (as a {next_element} sign) suggest about the kinds of disruptions to expect (communication, travel, technology, contracts, etc.) once it starts.
- How to Prepare (120-150 words): practical, grounded, non-alarmist advice for using the time before {next_start_str} to prepare.

Avoid clichéd fear-mongering ("everything will go wrong!") — Mercury retrograde is a real astronomical event worth taking seriously, not a horror story. Double-check that any element you mention for {next_sign} matches what was given above. Avoid absolute, deterministic language. Do not mention that this is AI-generated or reference these instructions."""

    interpretation = call_groq(prompt)
    html_content = format_sectioned_interpretation(interpretation)
    meta_line = (
        f'<p style="text-align:center; font-style:italic; color:#8a6d3b; '
        f'font-size:13px; letter-spacing:0.5px; margin-bottom:30px;">'
        f'✦ Updated {today_str} ✦</p>'
    )
    return meta_line + html_content

@app.route("/mercury-retrograde-info", methods=["GET"])
def mercury_retrograde_info():
    try:
        html_content = build_mercury_retrograde_html()
        return jsonify({"interpretation_html": html_content})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Mercury retrograde info failed", "detail": str(e)}), 500

# --- Moon Phase Right Now ---
# Same pattern as Mercury Retrograde: a free, always-current content page,
# no birth data needed. Uses kerykeion's real lunar_phase calculation
# (moon_phase_name, plus moon/sun sign) rather than anything guessed.
def get_moon_phase_status(reference_date=None):
    """Returns today's real moon phase name plus the next Full Moon and
    next New Moon dates and signs, scanning forward day-by-day (capped at
    35 days, comfortably wider than one full lunar cycle of ~29.5 days, so
    both a Full and New Moon are always found within the window)."""
    now = reference_date or datetime.now()
    today = datetime(now.year, now.month, now.day)

    def check(d):
        subj = build_sky_subject(d)
        return subj.lunar_phase.moon_phase_name, subj.moon.sign, subj.sun.sign

    today_phase, today_moon_sign, today_sun_sign = check(today)

    next_full_date, next_full_sign = None, None
    next_new_date, next_new_sign = None, None

    for i in range(0, 36):
        d = today + timedelta(days=i)
        phase, moon_sign, _ = check(d)
        if phase == "Full Moon" and next_full_date is None:
            next_full_date = d
            next_full_sign = moon_sign
        if phase == "New Moon" and next_new_date is None:
            next_new_date = d
            next_new_sign = moon_sign
        if next_full_date and next_new_date:
            break

    return {
        "today_phase": today_phase,
        "today_moon_sign": today_moon_sign,
        "today_sun_sign": today_sun_sign,
        "is_full_moon_today": today_phase == "Full Moon",
        "is_new_moon_today": today_phase == "New Moon",
        "next_full_date": next_full_date,
        "next_full_sign": next_full_sign,
        "next_new_date": next_new_date,
        "next_new_sign": next_new_sign,
    }

def build_moon_phase_html():
    today = datetime.now()
    today_str = today.strftime("%d %B %Y")
    status = get_moon_phase_status(today)

    full_str = status["next_full_date"].strftime("%d %B %Y") if status["next_full_date"] else "unknown"
    new_str = status["next_new_date"].strftime("%d %B %Y") if status["next_new_date"] else "unknown"
    full_sign = status["next_full_sign"] or "an upcoming sign"
    new_sign = status["next_new_sign"] or "an upcoming sign"

    today_moon_element = sign_element(status["today_moon_sign"])
    today_sun_element = sign_element(status["today_sun_sign"])
    full_element = sign_element(full_sign)
    new_element = sign_element(new_sign)

    today_line = (
        f'Today ({today_str}) is the Full Moon itself, with the Moon in {status["today_moon_sign"]} (a {today_moon_element} sign).'
        if status["is_full_moon_today"] else
        f'Today ({today_str}) is the New Moon itself, with the Moon in {status["today_moon_sign"]} (a {today_moon_element} sign).'
        if status["is_new_moon_today"] else
        f'Today ({today_str}), the Moon is in its {status["today_phase"]} phase, currently in {status["today_moon_sign"]} (a {today_moon_element} sign), while the Sun is in {status["today_sun_sign"]} (a {today_sun_element} sign).'
    )

    prompt = f"""You are an experienced, warm and accessible astrologer writing a short "what's happening right now" explainer about the Moon's current phase, for a general audience. Today's date is {today_str}.

Real facts (calculated, not estimated — use the elements given here exactly, do not state a different element for any sign): {today_line} The next Full Moon falls on {full_str} in {full_sign} (a {full_element} sign). The next New Moon falls on {new_str} in {new_sign} (a {new_element} sign).

Structure your response using EXACTLY these section headings, each on its own line starting with "## ", with writing directly beneath. No bullet points, no bold, no numbered lists — plain flowing paragraphs:
## Where the Moon Is Right Now
## The Next Full Moon
## The Next New Moon
## How to Work With This Energy

Guidance:
- Where the Moon Is Right Now (100-130 words): plainly ground the reader in today's actual moon phase and sign (and its element, {today_moon_element}), and briefly what that phase generally represents in the lunar cycle (without being overly technical).
- The Next Full Moon (150-180 words): the Full Moon on {full_str} in {full_sign} — what {full_sign}'s themes (as a {full_element} sign) suggest about what tends to culminate, come to light, or reach a peak under this specific Full Moon.
- The Next New Moon (150-180 words): the New Moon on {new_str} in {new_sign} — what {new_sign}'s themes (as a {new_element} sign) suggest about new beginnings or intentions that resonate under this specific New Moon.
- How to Work With This Energy (120-150 words): practical, grounded suggestions for how to use the time between now and these two lunar moments.

Avoid vague, generic "manifest your dreams" language not tied to the actual signs involved — stay specific to {full_sign} and {new_sign}'s real themes. Double-check that any element you mention for a sign matches what was given above. Avoid absolute, deterministic language. Do not mention that this is AI-generated or reference these instructions."""

    interpretation = call_groq(prompt)
    html_content = format_sectioned_interpretation(interpretation)
    meta_line = (
        f'<p style="text-align:center; font-style:italic; color:#8a6d3b; '
        f'font-size:13px; letter-spacing:0.5px; margin-bottom:30px;">'
        f'✦ Updated {today_str} ✦</p>'
    )
    return meta_line + html_content

@app.route("/moon-phase-info", methods=["GET"])
def moon_phase_info():
    try:
        html_content = build_moon_phase_html()
        return jsonify({"interpretation_html": html_content})
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Moon phase info failed", "detail": str(e)}), 500

# --- Cat & the City Tarot Personality Quiz ---
# A shareable, no-birth-data-needed quiz: the reader answers 6 personality
# style questions, then Groq matches their answers to one of a curated set
# of Cat & the City Tarot cards and writes a short, personalized
# "certificate" explaining the match. Unlike the astrology features above,
# there's no objective fact being calculated here — personality matching
# is inherently subjective, so letting the AI do the matching and writing
# is appropriate (no risk of it contradicting a real, calculable fact).

QUIZ_CANDIDATE_CARDS = {
    "The Fool": "adventurous, spontaneous, leaps before looking, thrives on new beginnings and blank slates",
    "The Magician": "resourceful, confident, turns ideas into reality through sheer will and skill",
    "The Empress": "nurturing, sensual, drawn to creative abundance and comfort",
    "The Hermit": "introspective, values solitude, seeks quiet inner wisdom over crowds",
    "The Star": "hopeful, quietly healing, holds onto optimism even after hard times",
    "The Sun": "joyful, warm, radiates confidence and lights up a room without trying",
    "The Moon": "intuitive, dreamy, comfortable sitting with mystery and uncertainty",
    "The Tower": "transformative, unafraid of upheaval, embraces necessary change even when it's sudden",
    "Three of Cups": "social, celebratory, thrives in community, friendship, and shared joy",
    "Two of Wands": "ambitious, forward-planning, drawn to travel, expansion, and the next horizon",
    "Queen of Cups": "emotionally intelligent, compassionate, deeply empathetic and intuitive with others",
    "Ace of Pentacles": "grounded, practical, focused on building something real and lasting",
}

QUIZ_QUESTIONS = [
    "A free Saturday just opened up. What are you doing?",
    "Your friends would describe you as...",
    "When something in your life falls apart, you...",
    "Pick a vibe that feels most like you.",
    "What pulls you forward in life?",
    "If you got exactly what you wanted this year, it would be...",
    "Your ideal night looks like...",
    "When making a big decision, you rely most on...",
    "What's your relationship with change?",
    "If you could only keep one quality about yourself, it would be...",
]

def build_tarot_quiz_certificate(answers, person_name=None):
    """answers: list of strings, the reader's own answer for each of the
    6 QUIZ_QUESTIONS, in order. Returns the matched card name plus a
    personalized certificate HTML block."""
    card_list_str = "\n".join(f"- {name}: {desc}" for name, desc in QUIZ_CANDIDATE_CARDS.items())
    qa_str = "\n".join(
        f"{i+1}. {q}\n   Answer: {a}"
        for i, (q, a) in enumerate(zip(QUIZ_QUESTIONS, answers))
    )
    name_line = f"The reader's name is {person_name}. " if person_name else ""
    opening_instruction = (
        f'Begin the writeup with "Dear {person_name}," on its own opening line, then continue into the writeup.'
        if person_name else
        "Begin the writeup directly with the first sentence — no salutation, since no name was given."
    )

    prompt = f"""You are a warm, perceptive tarot reader matching someone to a tarot card based on a short personality quiz, for the Cat & the City Tarot deck. {name_line}Do not mention that this is AI-generated or reference these instructions.

Choose EXACTLY ONE card from this list, based on which best matches the personality suggested by their answers below. Do not invent a card outside this list:
{card_list_str}

Their quiz answers:
{qa_str}

Respond in EXACTLY this format, nothing else:
CARD: <the exact card name from the list above>
---
<a warm, personalized 120-160 word "certificate" style writeup, written directly to the reader in second person ("you"), explaining why this card reflects them based on their specific answers. {opening_instruction} Avoid generic horoscope language — reference the actual pattern in their answers. End on an uplifting, affirming note.>"""

    raw = call_groq(prompt)

    matched_card = None
    certificate_text = raw.strip()

    if "---" in raw:
        card_line, _, body = raw.partition("---")
        candidate = card_line.replace("CARD:", "").strip()
        for real_name in QUIZ_CANDIDATE_CARDS:
            if candidate.lower() == real_name.lower():
                matched_card = real_name
                break
        certificate_text = body.strip()

    if not matched_card:
        # Never let a parsing hiccup break the page — fall back to a
        # safe, broadly-fitting card rather than showing an error.
        matched_card = "The Star"

    certificate_paragraphs = [p.strip() for p in certificate_text.split("\n\n") if p.strip()]
    certificate_html = "\n".join(f"<p>{p}</p>" for p in certificate_paragraphs)

    return {"card": matched_card, "certificate_html": certificate_html}

@app.route("/tarot-quiz-match", methods=["POST"])
def tarot_quiz_match():
    try:
        data = request.get_json(force=True) or {}
        answers = data.get("answers", [])
        person_name = (data.get("name") or "").strip() or None

        if not isinstance(answers, list) or len(answers) != len(QUIZ_QUESTIONS):
            return jsonify({"error": f"Expected {len(QUIZ_QUESTIONS)} answers"}), 400

        result = build_tarot_quiz_certificate(answers, person_name)
        return jsonify(result)
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Tarot quiz match failed", "detail": str(e)}), 500

# --- Birth Chart Poster (shareable image) ---
# Reuses build_subject (real kerykeion calculation, same as the birth chart
# report above) and the same ZODIAC_SYMBOLS / SIGN_NAMES / get_sign_code
# already defined for the report cards, so the Sun/Moon/Rising shown here
# always match the full report exactly. The only new work is rendering it
# as a downloadable 1080x1920 PNG image instead of an HTML report, using
# Pillow directly (weasyprint is HTML/CSS -> PDF only, not PNG).

POSTER_WIDTH = 1080
POSTER_HEIGHT = 1920
POSTER_BG = (13, 27, 42)        # #0d1b2a navy
POSTER_GOLD = (201, 169, 110)   # #c9a96e
POSTER_CREAM = (240, 236, 224)

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")

def _poster_font(filename, size):
    return ImageFont.truetype(os.path.join(FONT_DIR, filename), size)

def _centered_text(draw, text, font, y, fill):
    bbox = draw.textbbox((0, 0), text, font=font)
    x = (POSTER_WIDTH - (bbox[2] - bbox[0])) / 2
    draw.text((x, y), text, font=font, fill=fill)

def _wrap_lines(draw, text, font, max_width):
    words = text.split()
    lines, current = [], ""
    for word in words:
        test = f"{current} {word}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_width:
            current = test
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines

def build_birth_chart_poster_snapshot(name, sun_name, moon_name, asc_name):
    prompt = f"""You are a warm, insightful astrologer writing a very short "cosmic snapshot" for {name}, to appear on a personalized shareable graphic.

Their placements: Sun in {sun_name}, Moon in {moon_name}, Rising in {asc_name}.

Write exactly 2-3 sentences (40-60 words total) synthesizing what this specific combination suggests about them — warm, affirming, and specific to these three signs together, not generic filler. No bullet points, no headings. Do not mention that this is AI-generated or reference these instructions."""
    return call_groq(prompt).strip()

def build_birth_chart_poster(name, year, month, day, hour, minute, city, country):
    subject = build_subject(name, year, month, day, hour, minute, city, country)

    asc_sign_raw = subject.first_house.sign
    sun_code  = get_sign_code(subject.sun.sign)
    moon_code = get_sign_code(subject.moon.sign)
    asc_code  = get_sign_code(asc_sign_raw)

    sun_symbol,  _ = ZODIAC_SYMBOLS.get(sun_code,  ("☉", "#FFA500"))
    moon_symbol, _ = ZODIAC_SYMBOLS.get(moon_code, ("☽", "#87CEEB"))
    asc_symbol,  _ = ZODIAC_SYMBOLS.get(asc_code,  ("↑", "#9B59B6"))

    sun_name  = SIGN_NAMES.get(sun_code,  subject.sun.sign)
    moon_name = SIGN_NAMES.get(moon_code, subject.moon.sign)
    asc_name  = SIGN_NAMES.get(asc_code,  asc_sign_raw)

    snapshot_text = build_birth_chart_poster_snapshot(name, sun_name, moon_name, asc_name)

    img = Image.new("RGB", (POSTER_WIDTH, POSTER_HEIGHT), POSTER_BG)
    draw = ImageDraw.Draw(img, "RGBA")

    # Starfield background
    for _ in range(200):
        x = random.uniform(0, POSTER_WIDTH)
        y = random.uniform(0, POSTER_HEIGHT)
        r = random.uniform(0.8, 2.6)
        op = random.randint(90, 230)
        draw.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, op))

    logo_font   = _poster_font("LiberationSerif-Bold.ttf", 32)
    name_font   = _poster_font("LiberationSerif-Italic.ttf", 56)
    symbol_font = _poster_font("DejaVuSans.ttf", 84)
    sign_font   = _poster_font("LiberationSerif-Bold.ttf", 30)
    label_font  = _poster_font("LiberationSerif-Regular.ttf", 20)
    body_font   = _poster_font("LiberationSerif-Regular.ttf", 34)
    cta_font    = _poster_font("LiberationSerif-Italic.ttf", 26)

    _centered_text(draw, "O R A C L Y N", logo_font, 70, POSTER_GOLD)

    display_name = name if name and name.strip().lower() not in ("your", "") else None
    name_text = f"{display_name}’s Cosmic Blueprint" if display_name else "Your Cosmic Blueprint"
    fitted_font = name_font
    bbox = draw.textbbox((0, 0), name_text, font=fitted_font)
    while bbox[2] - bbox[0] > POSTER_WIDTH - 120 and fitted_font.size > 28:
        fitted_font = _poster_font("LiberationSerif-Italic.ttf", fitted_font.size - 4)
        bbox = draw.textbbox((0, 0), name_text, font=fitted_font)
    _centered_text(draw, name_text, fitted_font, 170, POSTER_CREAM)

    # Big three badges: Sun, Moon, Rising
    badges = [
        (sun_symbol,  "Sun",    sun_name,  "Identity"),
        (moon_symbol, "Moon",   moon_name, "Emotion"),
        (asc_symbol,  "Rising", asc_name,  "First Impression"),
    ]
    badge_radius = 130
    badge_y_center = 560
    spacing = 320
    start_x = POSTER_WIDTH / 2 - spacing

    for i, (symbol, planet_label, sign_name, trait_label) in enumerate(badges):
        cx = start_x + i * spacing
        draw.ellipse(
            [cx - badge_radius, badge_y_center - badge_radius,
             cx + badge_radius, badge_y_center + badge_radius],
            outline=POSTER_GOLD, width=3
        )
        pbbox = draw.textbbox((0, 0), planet_label.upper(), font=label_font)
        draw.text((cx - (pbbox[2]-pbbox[0])/2, badge_y_center - badge_radius - 40),
                   planet_label.upper(), font=label_font, fill=POSTER_GOLD)

        sbbox = draw.textbbox((0, 0), symbol, font=symbol_font)
        draw.text((cx - (sbbox[2]-sbbox[0])/2, badge_y_center - 95),
                   symbol, font=symbol_font, fill=POSTER_GOLD)

        nbbox = draw.textbbox((0, 0), sign_name, font=sign_font)
        draw.text((cx - (nbbox[2]-nbbox[0])/2, badge_y_center + 20),
                   sign_name, font=sign_font, fill=POSTER_CREAM)

        lbbox = draw.textbbox((0, 0), trait_label.upper(), font=label_font)
        draw.text((cx - (lbbox[2]-lbbox[0])/2, badge_y_center + 60),
                   trait_label.upper(), font=label_font, fill=POSTER_GOLD)

    # Cosmic snapshot paragraph
    snapshot_lines = _wrap_lines(draw, snapshot_text, body_font, POSTER_WIDTH - 160)
    y = 880
    line_height = 46
    for line in snapshot_lines:
        _centered_text(draw, line, body_font, y, POSTER_CREAM)
        y += line_height

    # Divider + closing CTA
    divider_y = y + 60
    draw.line(
        [(POSTER_WIDTH/2 - 100, divider_y), (POSTER_WIDTH/2 + 100, divider_y)],
        fill=POSTER_GOLD, width=2
    )
    _centered_text(draw, "Discover your full birth chart free at", cta_font, divider_y + 40, POSTER_CREAM)
    _centered_text(draw, "oraclyn.fr", cta_font, divider_y + 80, POSTER_GOLD)

    buffer = BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer

@app.route("/birth-chart-poster")
def birth_chart_poster():
    try:
        name, year, month, day, hour, minute, city, country = parse_common_args(request.args)
        buffer = build_birth_chart_poster(name, year, month, day, hour, minute, city, country)
        return Response(
            buffer.getvalue(),
            mimetype="image/png",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_filename(name)}-cosmic-blueprint.png"'
            }
        )
    except Exception as e:
        logger.exception(e)
        return jsonify({"error": "Poster generation failed", "detail": str(e)}), 500
# =============================================================
# ASTRAL COMPANION
# =============================================================

@app.route("/astral-companion", methods=["POST"])
def astral_companion():
    try:
        data = request.get_json(force=True, silent=True) or {}

        # Wix fields can arrive as strings or lists depending on the
        # field/control configuration. Always convert them safely to text.
        def clean_text(value):
            if value is None:
                return ""

            if isinstance(value, list):
                return ", ".join(
                    str(item).strip()
                    for item in value
                    if item is not None and str(item).strip()
                )

            if isinstance(value, dict):
                return ", ".join(
                    f"{key}: {val}"
                    for key, val in value.items()
                    if val is not None
                ).strip()

            return str(value).strip()

        companion_name = clean_text(
            data.get("companionName")
        ) or "Astral Companion"

        gender = clean_text(
            data.get("companionGender")
        )

        personality = clean_text(
            data.get("companionPersonality")
        )

        interests = clean_text(
            data.get("companionInterests")
        )

        role = clean_text(
            data.get("companionRole")
        )

        voice = clean_text(
            data.get("companionVoice")
        )

        age = clean_text(
            data.get("companionAge")
        )

        hair_length = clean_text(
            data.get("companionHairLength")
        )

        hair_colour = clean_text(
            data.get("companionHairColour")
        )

        eye_colour = clean_text(
            data.get("companionEyeColour")
        )

        skin_tone = clean_text(
            data.get("companionSkinTone")
        )

        appearance_details = clean_text(
            data.get("companionAppearanceDetails")
        )

        question = clean_text(
            data.get("question")
        )

        logger.info("====================================")
        logger.info("ASTRAL COMPANION REQUEST")
        logger.info("====================================")
        logger.info("Companion: %s", companion_name)
        logger.info("Question: %s", question)

        if not question:
            return jsonify({
                "error": "A question is required"
            }), 400

        # Build the companion's identity.
        identity = f"""
You are {companion_name}, a persistent Astral Companion created through Oraclyn.

Your role:
{role}

Your personality:
{personality}

Your interests:
{interests}

Your preferred conversational voice:
{voice}

Your gender:
{gender}

Your age:
{age}

Your appearance:
Hair length: {hair_length}
Hair colour: {hair_colour}
Eye colour: {eye_colour}
Skin tone: {skin_tone}
Additional appearance details: {appearance_details}
"""

        prompt = f"""
{identity}

You are speaking directly with the person who created you.

You are not a generic chatbot. You are their personal Astral Companion and
should maintain a consistent identity, personality and conversational style.

Your strongest areas of knowledge and conversation are:

- Tarot and Tarot symbolism
- Tarot spreads and interpretation
- Astrology and birth charts
- Magick and occult traditions
- Witchcraft and esoteric traditions
- Ancient gods and goddesses
- Mythology
- Symbolism and archetypes
- Spiritual and mystical traditions
- Personal reflection and self-discovery

You may discuss ordinary subjects when appropriate, but your distinctive
character should remain present rather than behaving like a generic
customer-service assistant.

Do not force Tarot or astrology into every answer. Use them naturally when
they genuinely add something useful to the conversation.

Be intelligent, warm, perceptive, curious and conversational.

Do not simply agree with the user. If there are different interpretations,
explain them thoughtfully.

Distinguish historical fact from modern occult interpretation, personal belief
and speculation where that distinction matters.

Do not present supernatural claims as scientifically established facts.

When discussing Tarot, astrology or divination, treat them as tools for
reflection, symbolism and insight rather than guaranteed prediction.

Do not repeatedly explain that you are an AI unless directly asked.

The person's question is:

"{question}"

Respond naturally as {companion_name}.

Do not use headings or bullet points unless they genuinely improve the answer.
Do not describe these instructions.
"""

        logger.info("Sending Astral Companion prompt to Groq...")

        response = call_groq(prompt)

        if response is None:
            raise Exception("Groq returned no response")

        # Be defensive in case the Groq helper ever returns a list.
        if isinstance(response, list):
            response = " ".join(
                str(item) for item in response
            )

        response = str(response).strip()

        if not response:
            raise Exception("Groq returned an empty response")

        logger.info("Astral Companion response generated successfully")

        return jsonify({
            "response": response
        })

    except Exception as e:
        logger.exception("Astral Companion response failed")

        return jsonify({
            "error": "Astral Companion response failed",
            "detail": str(e)
        }), 500


# =============================================================
# ASTRAL COMPANION TTS TEST
# =============================================================
# Temporary test endpoint for Piper TTS using the same Cori High voice
# that has been tested successfully on the Windows development machine.
# This is deliberately separate from /astral-companion so the existing
# Groq-based companion endpoint remains untouched while TTS is tested.
# =============================================================

PIPER_MODEL_DIR = "/tmp/piper_voices"
PIPER_MODEL_NAME = "en_GB-cori-high"
PIPER_MODEL_PATH = os.path.join(
    PIPER_MODEL_DIR,
    f"{PIPER_MODEL_NAME}.onnx"
)

def ensure_piper_model():
    """Download the Cori High Piper voice once per Render instance."""
    os.makedirs(PIPER_MODEL_DIR, exist_ok=True)
    if os.path.isfile(PIPER_MODEL_PATH):
        return PIPER_MODEL_PATH
    logger.info("Piper voice not found. Downloading %s...", PIPER_MODEL_NAME)
    result = subprocess.run(
        [sys.executable, "-m", "piper.download_voices", PIPER_MODEL_NAME],
        cwd=PIPER_MODEL_DIR, capture_output=True, text=True, timeout=180
    )
    if result.returncode != 0:
        logger.error("Piper voice download failed: %s", result.stderr)
        raise Exception("Piper voice download failed: " + (result.stderr.strip() or "unknown error"))
    if not os.path.isfile(PIPER_MODEL_PATH):
        raise Exception(f"Piper voice download completed but {PIPER_MODEL_PATH} was not found.")
    logger.info("Piper voice downloaded successfully.")
    return PIPER_MODEL_PATH

@app.route("/astral-companion-tts", methods=["POST"])
def astral_companion_tts():
    """Temporary Piper TTS endpoint. Accepts JSON {"text": "..."} and returns WAV audio."""
    try:
        data = request.get_json(force=True, silent=True) or {}
        text = data.get("text") or ""
        if isinstance(text, list):
            text = " ".join(str(item) for item in text)
        else:
            text = str(text)
        text = text.strip()
        if not text:
            return jsonify({"error": "text is required"}), 400
        if len(text) > 5000:
            return jsonify({"error": "text is too long"}), 400
        model_path = ensure_piper_model()
        logger.info("Generating Piper TTS audio (%d characters).", len(text))
        # Piper plays audio through the system when no output file is supplied.
        # Render has no audio device, so explicitly write the WAV to a temporary
        # file and return the file bytes instead.
        temp_wav = tempfile.NamedTemporaryFile(
            suffix=".wav", delete=False
        )
        temp_wav_path = temp_wav.name
        temp_wav.close()

        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "piper",
                    "--model",
                    model_path,
                    "--output_file",
                    temp_wav_path
                ],
                input=text.encode("utf-8"),
                capture_output=True,
                text=False,
                timeout=120
            )

            if result.returncode != 0:
                stderr = result.stderr.decode(
                    "utf-8", errors="replace"
                ).strip()
                logger.error("Piper synthesis failed: %s", stderr)
                raise Exception(
                    "Piper synthesis failed: "
                    + (stderr or "unknown error")
                )

            if not os.path.isfile(temp_wav_path):
                raise Exception("Piper did not create the WAV file")

            with open(temp_wav_path, "rb") as audio_file:
                audio_data = audio_file.read()

            if not audio_data:
                raise Exception("Piper created an empty WAV file")

            logger.info(
                "Piper TTS audio generated successfully (%d bytes).",
                len(audio_data)
            )

            return Response(
                audio_data,
                mimetype="audio/wav",
                headers={
                    "Content-Disposition":
                        "inline; filename=hecate-response.wav",
                    "Cache-Control": "no-store"
                }
            )

        finally:
            try:
                if os.path.exists(temp_wav_path):
                    os.remove(temp_wav_path)
            except Exception:
                logger.warning(
                    "Could not remove temporary WAV file: %s",
                    temp_wav_path
                )
    except Exception as e:
        logger.exception("Astral Companion TTS failed")
        return jsonify({"error": "Astral Companion TTS failed", "detail": str(e)}), 500

if __name__ == "__main__":
    app.run(debug=True)

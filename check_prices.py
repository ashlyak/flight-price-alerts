"""Check Google Flights fares for each route and email when a fare drops
the configured percentage below its baseline.

Env vars: GMAIL_ADDRESS, GMAIL_APP_PASSWORD (Gmail app password).
State (lowest fare already alerted per route) is kept in state.json.
"""
import json
import os
import smtplib
import sys
import time
from datetime import date, timedelta
from email.mime.text import MIMEText
from pathlib import Path

from fast_flights import FlightQuery, Passengers, create_query
from playwright.sync_api import sync_playwright

ORIGIN = "BLR"
ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "routes.json").read_text())
STATE_FILE = ROOT / "state.json"
DATES_PER_MONTH = 4  # departure dates sampled across each month window
RETRIES = 2
TIME_BUDGET_SECONDS = 25 * 60  # stop looking up new dates after this, so runs never hang
_page = None

# Reads every itinerary row on a rendered Google Flights results page.
EXTRACT_JS = """
() => [...document.querySelectorAll('li')].map(li => li.innerText)
  .filter(t => /round trip/.test(t) && /₹/.test(t))
  .map(t => {
    const lines = t.split('\\n').map(l => l.trim()).filter(Boolean);
    const price = parseInt(t.match(/₹([\\d,]+)/)[1].replace(/,/g, ''), 10);
    return [price, lines[3] || ''];
  })
"""


def get_page():
    global _page
    if _page is None:
        pw = sync_playwright().start()
        browser = pw.chromium.launch()
        _page = browser.new_page(locale="en-IN", viewport={"width": 1280, "height": 2000})
    return _page


def fetch_options(url):
    """Load the results page in a real browser (results stream in after load)."""
    page = get_page()
    page.goto(url, timeout=45000)
    # wait (up to ~40s) until itineraries show and Google stops "Fetching results"
    for _ in range(40):
        text = page.inner_text("body")
        if "round trip" in text and "Fetching results" not in text:
            break
        page.wait_for_timeout(1000)
    page.wait_for_timeout(1500)
    if "unusual traffic" in page.inner_text("body"):
        raise RuntimeError("Google showed a robot check to this GitHub server; skipped")
    options = [tuple(o) for o in page.evaluate(EXTRACT_JS)]
    if not options and os.environ.get("ONLY_ROUTE"):
        print("    page text:", page.inner_text("body")[:1500].replace("\n", " | "))
    named = [o for o in options if o[1]]  # nested list items repeat rows without the airline
    return named or options


SEND_SUMMARY = os.environ.get("SEND_SUMMARY") == "true"


def candidate_trips(route):
    if "trips" in route:
        return [tuple(t) for t in route["trips"]]
    nights = route.get("nights", CONFIG["default_nights"])
    start, end = (date.fromisoformat(d) for d in route["month_window"])
    last_dep = end - timedelta(days=nights)
    today = date.today()
    span = (last_dep - start).days
    months = max(1, round(span / 30))
    n = DATES_PER_MONTH * months
    deps = sorted({start + timedelta(days=round(i * span / max(1, n - 1))) for i in range(n)})
    return [(d.isoformat(), (d + timedelta(days=nights)).isoformat()) for d in deps if d > today]


def cheapest(route, dep, ret):
    """Cheapest round trip for these dates; tries each destination airport."""
    airports = route["to"] if isinstance(route["to"], list) else [route["to"]]
    best = None
    for airport in airports:
        query = create_query(
            flights=[
                FlightQuery(date=dep, from_airport=ORIGIN, to_airport=airport),
                FlightQuery(date=ret, from_airport=airport, to_airport=ORIGIN),
            ],
            trip="round-trip",
            seat="economy",
            passengers=Passengers(adults=route["adults"]),
            language="en",
            currency="INR",
            max_stops=route["max_stops"],
        )
        url = query.url() + "&gl=IN"
        options = fetch_options(url)
        print(f"  {route['id']} {airport} {dep}: {len(options)} options, cheapest {min(options) if options else None}")
        if options:
            price, airlines = min(options)
            if best is None or price < best[0]:
                best = (price, f"{airlines} to {airport}" if len(airports) > 1 else airlines, url)
    return best


def send_email(subject, body):
    addr = os.environ["GMAIL_ADDRESS"]
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, addr, addr
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(addr, os.environ["GMAIL_APP_PASSWORD"])
        s.send_message(msg)


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    factor = 1 - CONFIG["drop_percent"] / 100
    alerts, errors, checked, summary = [], [], 0, []

    started = time.monotonic()
    only = os.environ.get("ONLY_ROUTE")
    for route in CONFIG["routes"]:
        if only and route["id"] != only:
            continue
        threshold = route["baseline_inr"] * factor
        best = None
        for dep, ret in candidate_trips(route):
            if time.monotonic() - started > TIME_BUDGET_SECONDS:
                errors.append(f"{route['id']} {dep}: skipped, time budget used up")
                continue
            found, last_err = None, None
            for attempt in range(RETRIES):
                try:
                    found = cheapest(route, dep, ret)
                    checked += 1
                    last_err = None
                    break
                except Exception as e:  # Google sometimes returns an unparseable page
                    last_err = e
                    time.sleep(5)
            if last_err is not None:
                errors.append(f"{route['id']} {dep}: {last_err}")
            if found and (best is None or found[0] < best[0]):
                best = (*found, dep, ret)
            time.sleep(3)
        if best is None:
            continue
        price, airlines, url, dep, ret = best
        line = f"{route['name']}: ₹{price:,} ({dep} → {ret}, {airlines}); alert below ₹{threshold:,.0f}"
        print(line)
        summary.append(line)
        last_alerted = state.get(route["id"])
        if price <= threshold and (last_alerted is None or price < last_alerted):
            alerts.append(
                f"{route['name']}, {route['adults']} passenger(s)\n"
                f"  Now ₹{price:,} round trip ({dep} → {ret}, {airlines})\n"
                f"  Baseline ₹{route['baseline_inr']:,}, which is {100 * (1 - price / route['baseline_inr']):.0f}% lower\n"
                f"  {url}\n"
            )
            state[route["id"]] = price
        elif price > threshold and route["id"] in state:
            del state[route["id"]]  # fare went back up: allow a fresh alert next time

    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")

    if alerts:
        send_email(
            f"✈️ Flight price drop: {len(alerts)} route(s) 25%+ cheaper",
            "These fares are now at least 25% below your baseline:\n\n" + "\n".join(alerts),
        )
        print(f"Sent alert for {len(alerts)} route(s)")
    if SEND_SUMMARY:
        send_email(
            "✈️ Flight price checker: current fares (test)",
            "This is a test summary. Real alerts only arrive when a fare is 25%+ below baseline.\n\n"
            "Cheapest fare found per route this run:\n\n" + "\n".join(summary)
            + (f"\n\n{len(errors)} of {checked + len(errors)} lookups could not be read this run." if errors else ""),
        )
        print("Sent summary email")
    if errors:
        print(f"{len(errors)} lookups failed:\n" + "\n".join(errors), file=sys.stderr)
    if checked == 0:
        if _page is not None:
            print("Last page:", _page.url, _page.title(), _page.inner_text("body")[:6000], file=sys.stderr)
        if not os.environ.get("ONLY_ROUTE"):  # no warning emails for debug runs
          send_email(
            "⚠️ Flight price checker could not read any fares",
            "Every Google Flights lookup failed on this run. Google may have changed its page.\n\n"
            + "\n".join(errors[:20]),
        )
        sys.exit(1)


if __name__ == "__main__":
    main()

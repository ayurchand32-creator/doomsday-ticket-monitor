from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "monitors.json"
STATE_PATH = ROOT / "state.json"

STATUS_RANK = {
    "unknown": 0,
    "upcoming": 1,
    "booking_option": 2,
    "showtimes": 3,
}

BOOKING_TERMS = (
    "buy ticket",
    "book ticket",
    "book now",
    "buy now",
    "select seat",
    "select seats",
    "choose seats",
    "advance booking",
    "advance",
)

TIME_RE = re.compile(r"\b(?:0?[1-9]|1[0-2]):[0-5][0-9]\s?(?:AM|PM)\b", re.I)


def log(message: str) -> None:
    print(message, flush=True)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        log(f"Could not read {path.name}; using a clean default: {exc}")
        return default


def normalized(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().lower()


def has_movie_title(text: str, title: str) -> bool:
    text_n = normalized(text).replace(":", " ")
    title_n = normalized(title).replace(":", " ")
    if title_n in text_n:
        return True
    # Some pages omit punctuation or use a hyphen instead of a colon.
    return "avengers" in text_n and "doomsday" in text_n


def open_page(browser, url: str, name: str):
    page = browser.new_page()
    page.set_default_navigation_timeout(40_000)
    response = None
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=40_000)
        # Allow client-side React/other JavaScript content to render.
        page.wait_for_timeout(5_000)
        if response is not None and response.status >= 400:
            raise RuntimeError(f"HTTP {response.status}")
        return page
    except Exception as exc:
        page.close()
        raise RuntimeError(f"{name}: could not load page: {exc}") from exc


def body_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=8_000)
    except Exception:
        return ""


def target_link_contexts(page, id_fragments: list[str]) -> list[dict[str, str]]:
    """Find links/buttons for a known movie ID and collect nearby card text."""
    return page.evaluate(
        """(fragments) => {
          const out = [];
          const nodes = [...document.querySelectorAll('a[href], button, [role="button"]')];
          for (const el of nodes) {
            const href = (el.getAttribute('href') || '').toLowerCase();
            if (!fragments.some(f => href.includes(String(f).toLowerCase()))) continue;
            const linkText = (el.innerText || el.getAttribute('aria-label') || '').trim();
            const contexts = [];
            let p = el;
            for (let level = 0; p && level < 8; level++, p = p.parentElement) {
              const visibleText = (p.innerText || '').trim();
              const imageText = [...(p.querySelectorAll ? p.querySelectorAll('img') : [])]
                .map(img => `${img.alt || ''} ${img.title || ''}`).join(' ')
                .trim();
              const combined = `${visibleText} ${imageText}`.replace(/\\s+/g, ' ').trim();
              if (combined && combined.length <= 1400) contexts.push(combined);
            }
            const withMovie = contexts
              .filter(t => /avengers/i.test(t) && /doomsday/i.test(t))
              .sort((a, b) => a.length - b.length);
            const withStatus = contexts
              .filter(t => /N\\/A|advance|buy ticket|buy now|view detail|18\\s*dec/i.test(t))
              .sort((a, b) => a.length - b.length);
            const context = withMovie[0] || withStatus[0] || contexts.sort((a, b) => b.length - a.length)[0] || linkText;
            out.push({ href: el.href || href, linkText, context });
          }
          return out;
        }""",
        id_fragments,
    )


def generic_movie_context(page, title: str) -> str:
    terms = [part for part in re.split(r"[^a-z0-9]+", title.lower()) if part]
    return page.evaluate(
        """(terms) => {
          const nodes = [...document.querySelectorAll('a, button, [role="button"], h1, h2, h3, article, li, div, span')];
          const matches = nodes.filter(el => {
            const text = (el.innerText || '').trim().toLowerCase();
            return text.length > 0 && text.length < 1200 && terms.every(t => text.includes(t));
          }).sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
          if (!matches.length) return '';
          let p = matches[0];
          let best = (p.innerText || '').trim();
          for (let i = 0; p && i < 5; i++, p = p.parentElement) {
            const value = (p.innerText || '').trim();
            if (value && value.length <= 1400) best = value;
            if (value && /buy ticket|book now|show times|select seats/i.test(value)) break;
          }
          return best;
        }""",
        terms,
    )


def classify_qfx_upcoming(page, source: dict[str, Any], movie_title: str) -> tuple[str, str]:
    movie_id = str(source.get("movie_id", "723"))
    contexts = target_link_contexts(page, [f"movie-details/{movie_id}", f"/{movie_id}/"])
    context = " | ".join(item.get("context", "") for item in contexts)
    if not contexts:
        text = body_text(page)
        if has_movie_title(text, movie_title):
            # The whole page can contain booking buttons for unrelated films.
            # Without isolating the Doomsday card, do not infer a booking signal.
            return "upcoming", "Doomsday text appears on QFX Upcoming, but its individual card/status could not be isolated."
        return "unknown", "Movie card/link was not found in the rendered QFX Upcoming page."

    context_n = normalized(context)
    if any(term in context_n for term in BOOKING_TERMS):
        return "booking_option", f"QFX upcoming card shows a booking/advance indicator: {context[:420]}"
    return "upcoming", f"QFX upcoming card is present; no booking action is advertised yet: {context[:420]}"


def classify_qfx_booking(page, source: dict[str, Any], movie_title: str) -> tuple[str, str]:
    text = body_text(page)
    title_seen = has_movie_title(text, movie_title)
    if not title_seen:
        # The route itself is movie-specific; keep this as an inconclusive observation,
        # not evidence that tickets are available or unavailable.
        return "unknown", "Movie title was not visible in the rendered QFX booking page."

    if re.search(r"no shows found", text, re.I):
        return "upcoming", "QFX booking page is movie-specific but currently says 'No shows found'."

    times = TIME_RE.findall(text)
    venue_names = [
        "Chhaya Center", "Civil Mall", "Labim Mall", "Rising Mall",
        "City Square Mall", "Durbar Cinemax", "Guna Cinema",
        "Bhatbhateni Bhaktapur", "Jalma", "Trade Mall",
    ]
    venues = [venue for venue in venue_names if venue.lower() in text.lower()]
    if times and (venues or re.search(r"select date|time slots|pick seats", text, re.I)):
        return "showtimes", f"QFX booking page contains showtime(s): {', '.join(times[:8])}; venues shown: {', '.join(venues) or 'see booking page' }"

    if any(term in normalized(text) for term in BOOKING_TERMS):
        return "booking_option", "QFX booking page shows a booking action, but no confirmed showtime was detected."

    return "upcoming", "QFX movie-specific booking page loaded, but no showtimes are displayed yet."


def classify_one_home(page, source: dict[str, Any]) -> dict[str, tuple[str, str]]:
    results: dict[str, tuple[str, str]] = {}
    for variant in source.get("variants", []):
        label = variant.get("label", variant.get("name", "version"))
        movie_id = str(variant["movie_id"])
        contexts = target_link_contexts(page, [movie_id])
        if not contexts:
            results[movie_id] = ("unknown", f"One Cinemas homepage card for {label} was not found.")
            continue

        # Use the button text and local movie-card text only. Do not match Buy Ticket
        # buttons belonging to other movies elsewhere on the homepage.
        link_text = " ".join(item.get("linkText", "") for item in contexts)
        card_text = " ".join(item.get("context", "") for item in contexts)
        local_text = normalized(link_text + " " + card_text)
        if "buy ticket" in local_text or "book now" in local_text:
            results[movie_id] = (
                "booking_option",
                f"One Cinemas {label} card now exposes a Buy Ticket/Book Now action: {card_text[:350]}",
            )
        else:
            results[movie_id] = (
                "upcoming",
                f"One Cinemas {label} is still listed without a booking action (typically View Detail): {card_text[:350]}",
            )
    return results


def classify_one_detail(page, source: dict[str, Any], movie_title: str) -> tuple[str, str]:
    text = body_text(page)
    title = page.title()
    combined = f"{title}\n{text}"
    if not has_movie_title(combined, movie_title):
        return "unknown", "The detail page did not visibly identify Avengers: Doomsday; no booking conclusion drawn."

    times = TIME_RE.findall(text)
    has_show_section = bool(re.search(r"show\s*times|select dates|select date", text, re.I))
    venues = [name for name in ("Eyeplex Mall", "Kalimati Trade Center") if name.lower() in text.lower()]
    if times and (has_show_section or venues):
        return "showtimes", f"One Cinemas {source.get('variant', '')} page has showtime(s): {', '.join(times[:8])}; venues: {', '.join(venues) or 'see page'}"

    if "buy ticket" in normalized(text) or "book now" in normalized(text):
        return "booking_option", f"One Cinemas {source.get('variant', '')} detail page exposes a booking action."

    return "upcoming", f"One Cinemas {source.get('variant', '')} movie details are present, but no showtimes are visible."


def classify_generic(page, source: dict[str, Any], movie_title: str) -> tuple[str, str]:
    context = generic_movie_context(page, movie_title)
    if not context:
        return "unknown", "Movie-specific card/context was not found on this page."
    text_n = normalized(context)
    times = TIME_RE.findall(context)
    if times and any(term in text_n for term in BOOKING_TERMS):
        return "showtimes", f"Movie-specific card contains showtime(s): {', '.join(times[:8])}"
    if any(term in text_n for term in BOOKING_TERMS):
        return "booking_option", f"Movie-specific card contains a booking action: {context[:400]}"
    return "upcoming", f"Movie is listed, but no booking action is visible: {context[:400]}"


def check_source(browser, source: dict[str, Any], movie_title: str) -> dict[str, Any]:
    name = source["name"]
    kind = source["type"]
    try:
        page = open_page(browser, source["url"], name)
        try:
            if kind == "qfx_upcoming":
                status, detail = classify_qfx_upcoming(page, source, movie_title)
                return {"id": source["id"], "status": status, "detail": detail}
            if kind == "qfx_booking":
                status, detail = classify_qfx_booking(page, source, movie_title)
                return {"id": source["id"], "status": status, "detail": detail}
            if kind == "one_home":
                variants = classify_one_home(page, source)
                labels = {
                    str(item["movie_id"]): item.get("label", item.get("name", "version"))
                    for item in source.get("variants", [])
                }
                return {
                    "id": source["id"],
                    "status": "group",
                    "variants": {
                        movie_id: {
                            "name": f"{source['name']} — {labels.get(movie_id, movie_id)}",
                            "status": status,
                            "detail": detail,
                        }
                        for movie_id, (status, detail) in variants.items()
                    },
                }
            if kind == "one_detail":
                status, detail = classify_one_detail(page, source, movie_title)
                return {"id": source["id"], "status": status, "detail": detail}
            if kind == "generic":
                status, detail = classify_generic(page, source, movie_title)
                return {"id": source["id"], "status": status, "detail": detail}
            return {"id": source["id"], "status": "unknown", "detail": f"Unsupported source type: {kind}"}
        finally:
            page.close()
    except Exception as exc:
        return {"id": source["id"], "status": "unknown", "detail": str(exc)}


def flatten_results(results: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    flattened: dict[str, dict[str, str]] = {}
    for result in results:
        if result.get("status") == "group":
            for variant_id, variant in result.get("variants", {}).items():
                flattened[f"{result['id']}:{variant_id}"] = variant
        else:
            flattened[result["id"]] = {
                "name": result.get("name", result["id"]),
                "status": result.get("status", "unknown"),
                "detail": result.get("detail", ""),
            }
    return flattened


def send_telegram(message: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing from GitHub Actions secrets.")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": message}).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Never print the bot token or the full request URL.
        raise RuntimeError(f"Telegram API returned HTTP {exc.code}.") from exc
    if not result.get("ok"):
        raise RuntimeError("Telegram API did not confirm message delivery.")
    log("Telegram notification sent.")


def read_previous_state() -> dict[str, dict[str, str]]:
    data = load_json(STATE_PATH, {})
    if data.get("version") == 3 and isinstance(data.get("statuses"), dict):
        return data["statuses"]
    # The earlier prototype used a different state format. Start a clean v3 baseline.
    return {}


def build_alerts(current: dict[str, dict[str, str]], previous: dict[str, dict[str, str]]) -> list[str]:
    alerts: list[str] = []
    for source_id, observation in current.items():
        status = observation.get("status", "unknown")
        old_status = previous.get(source_id, {}).get("status", "unknown")
        if STATUS_RANK.get(status, 0) <= STATUS_RANK.get(old_status, 0):
            continue
        if status == "booking_option":
            alerts.append(f"🟠 POSSIBLE ADVANCE BOOKING: {observation.get('name', source_id)}\n{observation.get('detail', '')}")
        elif status == "showtimes":
            alerts.append(f"🚨 SHOWTIMES DETECTED: {observation.get('name', source_id)}\n{observation.get('detail', '')}")
    return alerts


def save_state(current: dict[str, dict[str, str]], previous: dict[str, dict[str, str]]) -> None:
    # Preserve the last positive state when a website temporarily blocks or fails.
    saved: dict[str, dict[str, str]] = {}
    for source_id, observation in current.items():
        status = observation.get("status", "unknown")
        old = previous.get(source_id, {"status": "unknown", "detail": ""})
        if status == "unknown" and STATUS_RANK.get(old.get("status", "unknown"), 0) > 0:
            saved[source_id] = old
        elif STATUS_RANK.get(status, 0) < STATUS_RANK.get(old.get("status", "unknown"), 0):
            saved[source_id] = old
        else:
            saved[source_id] = {
                "name": observation.get("name", source_id),
                "status": status,
                "detail": observation.get("detail", ""),
            }

    data = {"version": 3, "statuses": saved}
    temporary = STATE_PATH.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    temporary.replace(STATE_PATH)


def main() -> int:
    if not CONFIG_PATH.exists():
        log("ERROR: monitors.json is missing.")
        return 2
    config = load_json(CONFIG_PATH, {})
    movie_title = config.get("movie_title", "Avengers: Doomsday")
    sources = config.get("sources", [])
    if not sources:
        log("ERROR: monitors.json contains no sources.")
        return 2

    previous = read_previous_state()
    results: list[dict[str, Any]] = []

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                locale="en-US",
                timezone_id="Asia/Kathmandu",
                viewport={"width": 1440, "height": 1000},
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            for source in sources:
                result = check_source(context, source, movie_title)
                if result.get("status") != "group":
                    result["name"] = source["name"]
                results.append(result)
                if result.get("status") == "group":
                    for variant_id, variant in result.get("variants", {}).items():
                        log(f"{source['name']} [{variant_id}]: {variant['status'].upper()} — {variant['detail']}")
                else:
                    log(f"{source['name']}: {result.get('status', 'unknown').upper()} — {result.get('detail', '')}")
            context.close()
        finally:
            browser.close()

    current = flatten_results(results)
    alerts = build_alerts(current, previous)
    if alerts:
        message = "🎬 AVENGERS: DOOMSDAY — KATHMANDU TICKET MONITOR\n\n" + "\n\n".join(alerts)
        message += "\n\nOpen the cinema website to verify and book."
        send_telegram(message)
    else:
        log("No new booking-stage change detected; no Telegram alert is needed.")

    save_state(current, previous)
    log("Monitoring cycle completed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

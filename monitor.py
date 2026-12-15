
import json
import os
import re
import urllib.request
import urllib.error
from html.parser import HTMLParser

SITES = {
    "QFX Cinemas": "https://www.qfxcinemas.com/movie-details/723/1/3",
    "One Cinemas 2D": "https://www.onecinemas.com/moviedetail/5380/Avengers:-Doomsday-(2D)",
    "One Cinemas 3D": "https://www.onecinemas.com/moviedetail/5382/Avengers:-Doomsday-(3D)",
}

BOOKING_WORDS = [
    "book ticket", "buy ticket", "select seat",
    "select seats", "book seats", "choose seats",
    "select showtime", "book now"
]

class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.links = []
        self.current_link = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)

        if tag == "a":
            self.current_link = {
                "href": attrs.get("href", ""),
                "text": ""
            }

        if tag in ("button", "input"):
            value = attrs.get("value", "")
            aria = attrs.get("aria-label", "")
            title = attrs.get("title", "")
            self.links.append({
                "href": "",
                "text": " ".join([value, aria, title])
            })

    def handle_data(self, data):
        self.text.append(data)
        if self.current_link is not None:
            self.current_link["text"] += " " + data

    def handle_endtag(self, tag):
        if tag == "a" and self.current_link is not None:
            self.links.append(self.current_link)
            self.current_link = None

def check_site(name, url):
    try:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml"
            }
        )

        with urllib.request.urlopen(request, timeout=30) as response:
            html = response.read().decode("utf-8", errors="replace")

        parser = PageParser()
        parser.feed(html)

        page_text = re.sub(
            r"\s+", " ", " ".join(parser.text)
        ).lower()

        if "avengers" not in page_text or "doomsday" not in page_text:
            print(f"{name}: Movie not confirmed on returned page.")
            return "uncertain"

        candidates = []

        for link in parser.links:
            label = re.sub(r"\s+", " ", link["text"]).strip().lower()
            href = link["href"].strip().lower()

            if href.startswith(("#", "javascript:", "mailto:")):
                continue

            if any(word in label or word in href for word in BOOKING_WORDS):
                candidates.append(label or href)

        if candidates:
            print(f"{name}: POSSIBLE BOOKING ACTION FOUND: {candidates}")
            return "possible"

        print(f"{name}: Movie found, no booking action detected.")
        return "not_found"

    except urllib.error.HTTPError as error:
        print(f"{name}: Website access blocked or refused (HTTP {error.code}).")
        return "blocked"

    except Exception as error:
        print(f"{name}: Check failed: {error}")
        return "uncertain"

def send_telegram(message):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    data = json.dumps({
        "chat_id": chat_id,
        "text": message
    }).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"}
    )

    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.loads(response.read().decode("utf-8"))

    if not result.get("ok"):
        raise RuntimeError("Telegram notification failed.")

def main():
    results = {}

    for name, url in SITES.items():
        results[name] = check_site(name, url)

    previous = {}

    if os.path.exists("state.json"):
        try:
            with open("state.json", "r") as file:
                previous = json.load(file)
        except (json.JSONDecodeError, OSError):
            previous = {}

    new_candidates = [
        name for name, status in results.items()
        if status == "possible"
        and previous.get(name) != "possible"
    ]

    if new_candidates:
        message = (
            "⚠️ POSSIBLE DOOMSDAY BOOKING ACTION\n\n"
            + "\n".join(new_candidates)
            + "\n\nThis is not confirmation of ticket availability. "
            "Open the cinema website and verify."
        )
        send_telegram(message)

    with open("state.json", "w") as file:
        json.dump(results, file, indent=2)

    print("Monitoring check completed.")

if __name__ == "__main__":
    main()

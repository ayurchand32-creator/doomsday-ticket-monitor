
import json
import os
import re
import urllib.request
from html.parser import HTMLParser

SITES = {
    "QFX Cinemas": "https://www.qfxcinemas.com/",
    "One Cinemas": "https://www.onecinemas.com/",
}

MOVIE_WORDS = ["avengers", "doomsday"]

BOOKING_WORDS = [
    "buy ticket",
    "book now",
    "book ticket",
    "select seat",
    "select seats",
    "book seats",
]

class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

def get_page_text(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0"}
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        html = response.read().decode("utf-8", errors="replace")

    parser = TextExtractor()
    parser.feed(html)
    return re.sub(r"\s+", " ", " ".join(parser.parts)).lower()

def check_site(name, url):
    try:
        text = get_page_text(url)

        positions = [
            match.start()
            for match in re.finditer(r"avengers", text)
        ]

        if not positions:
            print(f"{name}: Movie not found on page.")
            return False

        for position in positions:
            # Inspect nearby text around the movie listing.
            section = text[max(0, position - 700):position + 1200]

            if "doomsday" not in section:
                continue

            if any(word in section for word in BOOKING_WORDS):
                print(f"{name}: POSSIBLE BOOKING OPEN!")
                return True

        print(f"{name}: Listed, but no booking button detected.")
        return False

    except Exception as error:
        print(f"{name}: Could not check page: {error}")
        return False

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
        raise RuntimeError("Telegram could not send the alert.")

def main():
    results = {}

    for name, url in SITES.items():
        results[name] = check_site(name, url)

    previous = {}

    if os.path.exists("state.json"):
        with open("state.json", "r") as file:
            previous = json.load(file)

    newly_available = [
        name for name, available in results.items()
        if available and not previous.get(name, False)
    ]

    if newly_available:
        message = (
            "🚨 AVENGERS: DOOMSDAY TICKET ALERT!\n\n"
            "Possible booking buttons detected at:\n"
            + "\n".join(newly_available)
            + "\n\nOpen the cinema website and verify immediately."
        )
        send_telegram(message)

    with open("state.json", "w") as file:
        json.dump(results, file, indent=2)

    print("Monitoring check completed.")

if __name__ == "__main__":
    main()

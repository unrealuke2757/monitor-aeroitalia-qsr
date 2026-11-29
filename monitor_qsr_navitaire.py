import os
import json
from datetime import datetime, timedelta, timezone
from playwright.sync_api import sync_playwright
from playwright_stealth import stealth_sync

def main():
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    test_url = f"https://www.aeroitalia.com/booking/flights?origin=QSR&destination=MXP&departureDate={tomorrow}&adults=1&tripType=OW"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="it-IT",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        page = context.new_page()
        stealth_sync(page)

        json_urls = []
        def log_res(res):
            ct = res.headers.get("content-type", "")
            if "json" in ct or "api" in res.url.lower():
                json_urls.append(f"[{res.status}] {res.url}")

        page.on("response", log_res)

        print(f"1) Provo URL diretto: {test_url}")
        resp = page.goto(test_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(5000)
        print(f"   Status: {resp.status if resp else 'None'} | URL finale: {page.url}")
        print(f"   Titolo pagina: {page.title()}")

        print("\n2) Provo Homepage https://www.aeroitalia.com ...")
        resp2 = page.goto("https://www.aeroitalia.com", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(5000)
        print(f"   Status: {resp2.status if resp2 else 'None'} | URL finale: {page.url}")
        print(f"   Titolo pagina: {page.title()}")

        print(f"\n3) Chiamate API/JSON intercettate ({len(json_urls)}):")
        for u in json_urls[:25]:
            print("  ", u)

        browser.close()

if __name__ == "__main__":
    main()

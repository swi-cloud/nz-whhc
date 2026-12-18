#!/usr/bin/env python3
"""Watch the DOC booking page for White Horse Hill Campsite and send a phone
alert (via ntfy.sh) when a chosen night stops showing as booked.

Settings come from environment variables (set in check.yml):
  NTFY_TOPIC    required  your private ntfy topic name
  TARGET_DAY    optional  default 18
  TARGET_MONTH  optional  default January
  HEARTBEAT     optional  "true" sends a quiet "still watching" message
  TEST_ALERT    optional  "true" sends a test message whatever the result
"""

import os
import re
import urllib.request
from pathlib import Path

URL = os.environ.get(
    "BOOKING_URL", "https://bookings.doc.govt.nz/Web/Default.aspx#!park/837/2758"
)
SITE_NAME = "White Horse Hill Campsite"
TARGET_DAY = os.environ.get("TARGET_DAY", "18").strip().zfill(2)
TARGET_MONTH = os.environ.get("TARGET_MONTH", "January").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
HEARTBEAT = os.environ.get("HEARTBEAT", "").strip().lower() == "true"
TEST_ALERT = os.environ.get("TEST_ALERT", "").strip().lower() == "true"
MAX_WEEKS = 10  # how many times to press "Next Week" while looking for the date
DEBUG_DIR = Path("debug")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# A cell value in the grid rows: either "X" (nothing) or a number.
TOKEN = r"(?<![A-Za-z0-9])(X|\d+)(?![A-Za-z0-9])"


def parse_grid(text):
    """Turn the visible page text into a list of
    {"month", "day", "people", "sites"} dicts, one per day column."""
    label = re.search(r"Previous Week\s*(.*?)\s*Next Week", text, re.S)
    head = re.search(r"Next Week(.*?)Available # of People", text, re.S)
    rows = re.search(
        r"Available # of People(.*?)Number of sites available(.*?)Maximum Capacity",
        text,
        re.S,
    )
    if not (label and head and rows):
        raise RuntimeError("Could not find the availability grid in the page text.")

    months = re.findall(r"[A-Za-z]+", label.group(1))  # e.g. ["January", "February"]
    days = re.findall(r"(?<![A-Za-z0-9])[MTWFS]\s*(\d{2})(?![A-Za-z0-9])", head.group(1))
    people = re.findall(TOKEN, rows.group(1))
    sites = re.findall(TOKEN, rows.group(2))
    if not months or not days or not (len(days) == len(people) == len(sites)):
        raise RuntimeError(
            f"Grid did not parse cleanly: months={months} days={len(days)} "
            f"people={len(people)} sites={len(sites)}"
        )

    # The month label can span two months, e.g. "December - January". The month
    # changes where the day number wraps back down (31 -> 01).
    grid = []
    month_index = 0
    previous = None
    for day, ppl, st in zip(days, people, sites):
        number = int(day)
        if previous is not None and number < previous:
            month_index += 1
        previous = number
        grid.append(
            {
                "month": months[min(month_index, len(months) - 1)],
                "day": day,
                "people": ppl,
                "sites": st,
            }
        )
    return grid


def find_target(grid):
    for cell in grid:
        if cell["day"] == TARGET_DAY and cell["month"].lower() == TARGET_MONTH.lower():
            return cell
    return None


def is_open(value):
    return value.isdigit() and int(value) > 0


def notify(title, message, priority="default", tags=""):
    if not NTFY_TOPIC:
        print(f"[no NTFY_TOPIC set] would send: {title} - {message}")
        return
    headers = {"Title": title, "Priority": priority, "Click": URL}
    if tags:
        headers["Tags"] = tags
    request = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        print("ntfy responded with status", response.status)


def read_target_cell():
    """Open the page, press Next Week until the target date is on screen, and
    return its grid cell."""
    from playwright.sync_api import sync_playwright

    DEBUG_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="en-NZ",
            timezone_id="Pacific/Auckland",
            viewport={"width": 1600, "height": 1100},
        )
        page = context.new_page()
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            page.get_by_text("Number of sites available").first.wait_for(timeout=90000)
            page.wait_for_timeout(1500)

            for _ in range(MAX_WEEKS + 1):
                grid = parse_grid(page.inner_text("body"))
                cell = find_target(grid)
                if cell:
                    first, last = grid[0], grid[-1]
                    print(
                        f"Grid shows {first['day']} {first['month']} to "
                        f"{last['day']} {last['month']} ({len(grid)} days)."
                    )
                    return cell
                page.get_by_text("Next Week").first.click()
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                page.wait_for_timeout(2000)

            raise RuntimeError(
                f"Never saw {TARGET_DAY} {TARGET_MONTH} in the grid after "
                f"{MAX_WEEKS} presses of Next Week."
            )
        except Exception:
            # Keep evidence so a failed run can be diagnosed.
            try:
                page.screenshot(path=str(DEBUG_DIR / "page.png"), full_page=True)
                (DEBUG_DIR / "page.txt").write_text(page.inner_text("body"))
            except Exception:
                pass
            raise
        finally:
            browser.close()


def main():
    cell = read_target_cell()
    open_now = is_open(cell["sites"]) or is_open(cell["people"])
    summary = (
        f"{TARGET_DAY} {TARGET_MONTH}: sites available = {cell['sites']}, "
        f"places available = {cell['people']}"
    )
    print(summary)

    if open_now:
        notify(
            f"{SITE_NAME}: {TARGET_DAY} {TARGET_MONTH} is AVAILABLE",
            f"{summary}. Open the booking page now.",
            priority="urgent",
            tags="tent,tada",
        )
    elif TEST_ALERT:
        notify(
            "Test alert",
            f"Your White Horse Hill checker is working. Right now: {summary} (X means booked).",
            priority="default",
            tags="white_check_mark",
        )
    elif HEARTBEAT:
        notify(
            "Still watching",
            f"{SITE_NAME}: {TARGET_DAY} {TARGET_MONTH} is still booked.",
            priority="low",
            tags="eyes",
        )


if __name__ == "__main__":
    main()

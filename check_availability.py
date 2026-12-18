#!/usr/bin/env python3
"""Watch the DOC booking page for White Horse Hill Campsite and send a phone
alert (via ntfy.sh) when a chosen night stops showing as booked.

Settings come from environment variables (set in check.yml):
  NTFY_TOPIC    required  your private ntfy topic name
  TARGET_DAY    optional  default 18
  TARGET_MONTH  optional  default January
  TARGET_YEAR   optional  default 2027
  HEARTBEAT     optional  "true" sends a quiet "still watching" message
  TEST_ALERT    optional  "true" sends a test message whatever the result
"""

import os
import re
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

URL = os.environ.get(
    "BOOKING_URL", "https://bookings.doc.govt.nz/Web/Default.aspx#!park/837/2758"
)
SITE_NAME = "White Horse Hill Campsite"
TARGET_DAY = os.environ.get("TARGET_DAY", "18").strip().zfill(2)
TARGET_MONTH = os.environ.get("TARGET_MONTH", "January").strip()
TARGET_YEAR = int(os.environ.get("TARGET_YEAR", "2027"))
TARGET_NIGHTS = int(os.environ.get("TARGET_NIGHTS", "1"))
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


def target_date():
    """Return the requested arrival date, validating the configured date."""
    try:
        return datetime.strptime(
            f"{TARGET_DAY} {TARGET_MONTH} {TARGET_YEAR}", "%d %B %Y"
        ).date()
    except (ValueError, TypeError):
        raise ValueError(
            f"Invalid target date: {TARGET_DAY} {TARGET_MONTH} {TARGET_YEAR}. "
            "Check TARGET_DAY, TARGET_MONTH and TARGET_YEAR."
        )


def _ordinal(day):
    """Return the English ordinal suffix used in React DatePicker labels."""
    if 10 <= day % 100 <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _picker_is_open(page):
    """DOC's picker popover uses react-datepicker-popper (not .react-datepicker)."""
    popper = page.locator(".react-datepicker-popper")
    return popper.count() > 0 and popper.first.is_visible()


def _open_picker(page):
    """Open the DOC date picker only when it is not already open."""
    if _picker_is_open(page):
        return
    page.locator("#custom-datepicker-calendar").click(timeout=10000)
    page.locator(".react-datepicker-popper").wait_for(
        state="visible", timeout=20000
    )


def _visible_month_headers(page):
    headers = page.locator(".react-datepicker__current-month")
    return [headers.nth(i).inner_text().strip() for i in range(headers.count())]


def _ensure_picker_month_visible(page, wanted):
    """Navigate the DOC React date picker until the requested month is rendered."""
    expected = wanted.strftime("%B %Y")
    for _ in range(24):
        if any(expected.lower() in header.lower() for header in _visible_month_headers(page)):
            return
        next_buttons = page.locator(
            ".react-datepicker__navigation--next:not(.react-datepicker__navigation--next--disabled)"
        )
        if not next_buttons.count():
            raise RuntimeError(
                f"Could not navigate the date picker to {expected}. "
                f"Visible months: {_visible_month_headers(page)}"
            )
        next_buttons.last.click(timeout=10000)
        page.wait_for_timeout(200)
    raise RuntimeError(
        f"Date picker did not show {expected} after 24 month-navigation clicks. "
        f"Visible months: {_visible_month_headers(page)}"
    )


def _click_picker_day(page, wanted):
    """Click the exact enabled date using the aria-label found in DOC's live DOM."""
    _open_picker(page)
    _ensure_picker_month_visible(page, wanted)

    label = (
        f"Choose {wanted.strftime('%A')}, {wanted.strftime('%B')} "
        f"{_ordinal(wanted.day)}, {wanted.year}"
    )
    day = page.locator(
        f'.react-datepicker__day[aria-label="{label}"][aria-disabled="false"]'
    )

    # Fallback if DOC changes the aria-label, while still restricting the
    # search to the correct month and excluding disabled/out-of-month days.
    if day.count() == 0:
        expected_month = wanted.strftime("%B %Y")
        containers = page.locator(".react-datepicker__month-container")
        for index in range(containers.count()):
            container = containers.nth(index)
            heading = container.locator(".react-datepicker__current-month")
            if heading.count() and expected_month.lower() in heading.inner_text().lower():
                day = container.locator(
                    f'.react-datepicker__day--{wanted.day:03d}'
                    ':not(.react-datepicker__day--outside-month)'
                    ':not(.react-datepicker__day--disabled)'
                )
                break

    if day.count() != 1:
        raise RuntimeError(
            f"Could not uniquely identify enabled date {wanted.isoformat()} in DOC's calendar. "
            f"Expected aria-label: {label!r}; matching enabled elements: {day.count()}; "
            f"visible months: {_visible_month_headers(page)}"
        )

    day.scroll_into_view_if_needed(timeout=10000)
    day.click(timeout=15000)
    page.wait_for_timeout(400)


def select_booking_dates(page):
    """Select the target arrival/departure dates and verify DOC accepted them."""
    arrival = target_date()
    departure = arrival + timedelta(days=TARGET_NIGHTS)
    button = page.locator("#custom-datepicker-calendar")
    button.wait_for(state="visible", timeout=90000)

    # The DOC page renders a multi-month picker. Its real visible popover class
    # is .react-datepicker-popper; there is no .react-datepicker root element.
    _open_picker(page)
    _click_picker_day(page, arrival)

    # A range picker may stay open after the arrival click or close it. Reopen
    # only if it closed; clicking the button while already open would close it.
    _open_picker(page)
    _click_picker_day(page, departure)

    expected_start = f"{arrival.strftime('%a, %b')} {arrival.day}"
    expected_end = f"{departure.strftime('%a, %b')} {departure.day}"
    page.wait_for_function(
        """([startText, endText]) => {
            const button = document.querySelector('#custom-datepicker-calendar');
            const label = button?.getAttribute('aria-label') || '';
            return label.includes(startText) && label.includes(endText);
        }""",
        arg=[expected_start, expected_end],
        timeout=30000,
    )

    selected_label = button.get_attribute("aria-label") or ""
    print(
        f"DOC accepted booking range: {arrival.strftime('%d %B %Y')} "
        f"to {departure.strftime('%d %B %Y')}. Picker label: {selected_label}"
    )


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


# --------------------------------------------------------------------------
# Browser steps
# --------------------------------------------------------------------------

DESCRIBE_NEXT_WEEK_JS = """
() => {
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const own = Array.from(el.childNodes)
      .filter(n => n.nodeType === 3).map(n => n.textContent).join('');
    if (/next\\s*week/i.test(own)) {
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      out.push({
        outer: el.outerHTML.slice(0, 500),
        parent: el.parentElement ? el.parentElement.outerHTML.slice(0, 800) : '',
        rect: [r.x, r.y, r.width, r.height],
        display: cs.display,
        visibility: cs.visibility,
        pointerEvents: cs.pointerEvents,
      });
    }
  }
  return JSON.stringify(out, null, 2);
}
"""


def save_debug(page, error=None):
    """Keep evidence and the exception so a failed run can be diagnosed."""
    DEBUG_DIR.mkdir(exist_ok=True)
    steps = [
        ("page.png", lambda: page.screenshot(path=str(DEBUG_DIR / "page.png"), full_page=True)),
        ("page.txt", lambda: (DEBUG_DIR / "page.txt").write_text(page.inner_text("body"))),
        ("page.html", lambda: (DEBUG_DIR / "page.html").write_text(page.content())),
        (
            "next_week.json",
            lambda: (DEBUG_DIR / "next_week.json").write_text(page.evaluate(DESCRIBE_NEXT_WEEK_JS)),
        ),
    ]
    if error is not None:
        steps.append(("error.txt", lambda: (DEBUG_DIR / "error.txt").write_text(
            f"{type(error).__name__}: {error}\n"
        )))
    for name, action in steps:
        try:
            action()
        except Exception as error:  # never let debugging hide the real error
            print(f"Could not save {name}: {error}")


def first_day_shown(page):
    """The (month, day) of the first column, or None while the grid redraws."""
    try:
        grid = parse_grid(page.inner_text("body"))
        return (grid[0]["month"], grid[0]["day"])
    except Exception:
        return None


def next_week_candidates(page):
    """Visible elements that look like the 'Next Week' control."""
    pattern = re.compile(r"Next\s*Week", re.I)
    found = []
    for locator in (
        page.get_by_role("button", name=pattern),
        page.get_by_role("link", name=pattern),
        page.get_by_text(pattern),
    ):
        for i in range(locator.count()):
            element = locator.nth(i)
            try:
                if element.is_visible():
                    found.append(element)
            except Exception:
                pass
    return found


def press_next_week(page):
    """Move the grid forward one week and make sure it really moved.

    Tries each visible 'Next Week' element with a normal click, then a forced
    click, then a click sent straight to the element by script.
    """
    before = first_day_shown(page)
    candidates = next_week_candidates(page)
    if not candidates:
        raise RuntimeError("No visible 'Next Week' control found on the page.")

    methods = [
        ("normal click", lambda el: el.click(timeout=5000)),
        ("forced click", lambda el: el.click(force=True, timeout=5000)),
        ("script click", lambda el: el.evaluate("node => node.click()")),
    ]
    tried = []
    for index, element in enumerate(candidates):
        try:
            element.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        for method_name, method in methods:
            try:
                method(element)
            except Exception as error:
                tried.append(f"candidate {index} {method_name}: {str(error).splitlines()[0]}")
                continue
            # Wait for the grid to redraw with a different first day.
            for _ in range(20):
                page.wait_for_timeout(500)
                now = first_day_shown(page)
                if now is not None and now != before:
                    print(f"Moved forward using candidate {index} ({method_name}).")
                    return
            tried.append(f"candidate {index} {method_name}: clicked but the grid did not change")
    raise RuntimeError("Could not move the grid forward. Tried:\n  " + "\n  ".join(tried))


def read_target_cell():
    """Open the page, select the target night, and return its availability cell."""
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
            page.locator("#custom-datepicker-calendar").wait_for(
                state="visible", timeout=90000
            )
            select_booking_dates(page)

            # The DOC Site List grid is only populated after an arrival and
            # departure date have been selected.
            page.get_by_text("Number of sites available", exact=True).wait_for(
                state="visible", timeout=90000
            )
            page.wait_for_timeout(1500)

            # Verify that the selected date range has refreshed the Site List.
            # Do not silently parse the default (today's) date range.
            first_grid = None
            for _ in range(30):
                try:
                    first_grid = parse_grid(page.inner_text("body"))
                    if find_target(first_grid):
                        break
                except RuntimeError:
                    pass
                page.wait_for_timeout(1000)
            if not first_grid or not find_target(first_grid):
                raise RuntimeError(
                    f"DOC accepted the date range, but {TARGET_DAY} {TARGET_MONTH} "
                    f"{TARGET_YEAR} did not appear in the Site List after 30 seconds. "
                    f"The grid may not have refreshed for the selected dates."
                )

            for press in range(MAX_WEEKS + 1):
                grid = parse_grid(page.inner_text("body"))
                first, last = grid[0], grid[-1]
                print(
                    f"Window {press}: {first['day']} {first['month']} to "
                    f"{last['day']} {last['month']} ({len(grid)} days)."
                )
                cell = find_target(grid)
                if cell:
                    return cell
                press_next_week(page)

            raise RuntimeError(
                f"Never saw {TARGET_DAY} {TARGET_MONTH} {TARGET_YEAR} in the grid after "
                f"{MAX_WEEKS} presses of Next Week."
            )
        except Exception as error:
            save_debug(page, error)
            raise
        finally:
            browser.close()


def main():
    cell = read_target_cell()
    open_now = is_open(cell["sites"]) or is_open(cell["people"])
    summary = (
        f"{TARGET_DAY} {TARGET_MONTH} {TARGET_YEAR}: sites available = {cell['sites']}, "
        f"places available = {cell['people']}"
    )
    print(summary)

    if TEST_ALERT:
        notify(
            "Test alert",
            f"Your White Horse Hill checker is working. Right now: {summary} (X means booked).",
            priority="default",
            tags="white_check_mark",
        )
    elif open_now:
        notify(
            f"{SITE_NAME}: {TARGET_DAY} {TARGET_MONTH} {TARGET_YEAR} is AVAILABLE",
            f"{summary}. Open the booking page now.",
            priority="urgent",
            tags="tent,tada",
        )
    elif HEARTBEAT:
        notify(
            "Still watching",
            f"{SITE_NAME}: {TARGET_DAY} {TARGET_MONTH} {TARGET_YEAR} is still booked.",
            priority="low",
            tags="eyes",
        )


if __name__ == "__main__":
    main()

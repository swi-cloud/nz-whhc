#!/usr/bin/env python3
"""Watch the DOC booking page for White Horse Hill Campsite and send a phone
alert (via ntfy.sh) when a chosen night stops showing as booked.

Settings come from environment variables (set in check.yml):
  NTFY_TOPIC    required  your private ntfy topic name
  TARGET_DAY    optional  booking arrival day; default 17
  TARGET_MONTH  optional  default January
  TARGET_YEAR   optional  default 2027
  CHECK_DAYS    optional  comma-separated availability days; default TARGET_DAY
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
TARGET_DAY = os.environ.get("TARGET_DAY", "17").strip().zfill(2)
TARGET_MONTH = os.environ.get("TARGET_MONTH", "January").strip()
TARGET_YEAR = int(os.environ.get("TARGET_YEAR", "2027"))
TARGET_NIGHTS = int(os.environ.get("TARGET_NIGHTS", "1"))
CHECK_DAYS_RAW = os.environ.get("CHECK_DAYS", TARGET_DAY).strip()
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
    """Find the configured arrival-date cell (legacy single-date helper)."""
    for cell in grid:
        if cell["day"] == TARGET_DAY and cell["month"].lower() == TARGET_MONTH.lower():
            return cell
    return None


def check_dates():
    """Return all calendar dates whose nightly availability should be checked.

    CHECK_DAYS is a comma-separated list such as "17,18,19". TARGET_DAY remains
    the arrival date used by the DOC date picker; CHECK_DAYS controls which
    daily columns in the availability grid are inspected.
    """
    try:
        month_number = datetime.strptime(TARGET_MONTH, "%B").month
        day_numbers = [int(part.strip()) for part in CHECK_DAYS_RAW.split(",") if part.strip()]
        if not day_numbers:
            raise ValueError("CHECK_DAYS is empty")
        if len(day_numbers) != len(set(day_numbers)):
            raise ValueError("CHECK_DAYS contains duplicate days")
        return [date(TARGET_YEAR, month_number, day) for day in day_numbers]
    except (ValueError, TypeError) as error:
        raise ValueError(
            f"Invalid CHECK_DAYS/TARGET_MONTH/TARGET_YEAR configuration: "
            f"CHECK_DAYS={CHECK_DAYS_RAW!r}, TARGET_MONTH={TARGET_MONTH!r}, "
            f"TARGET_YEAR={TARGET_YEAR}. Use comma-separated valid day numbers, "
            "for example CHECK_DAYS=17,18,19."
        ) from error


def find_cell_for_date(grid, wanted):
    """Find one parsed grid cell by its month/day."""
    for cell in grid:
        if (
            cell["day"] == f"{wanted.day:02d}"
            and cell["month"].lower() == wanted.strftime("%B").lower()
        ):
            return cell
    return None


def find_cells_for_dates(grid, wanted_dates):
    """Return an ISO-date-keyed mapping for every requested date found."""
    found = {}
    for wanted in wanted_dates:
        cell = find_cell_for_date(grid, wanted)
        if cell is not None:
            found[wanted.isoformat()] = cell
    return found


def format_cell_summary(wanted, cell):
    """Format one date's availability in a concise, unambiguous way."""
    status = "AVAILABLE" if (is_open(cell["sites"]) or is_open(cell["people"])) else "BOOKED"
    return (
        f"{wanted.strftime('%d %B %Y')}: sites available = {cell['sites']}, "
        f"places available = {cell['people']} ({status})"
    )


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


def _picker_button_text(page):
    """Return the user-visible text in DOC's date-range button."""
    button = page.locator("#custom-datepicker-calendar")
    return " ".join(button.inner_text().split())


def _short_picker_date(value):
    """DOC displays dates like 'Mon, Jan 18' (without the year)."""
    return f"{value.strftime('%a, %b')} {value.day}"


def _wait_for_start_date(page, arrival, timeout=12000):
    """Wait until DOC shows the requested arrival and is asking for an end date."""
    expected = _short_picker_date(arrival)
    page.wait_for_function(
        """(expected) => {
            const button = document.querySelector('#custom-datepicker-calendar');
            const text = (button?.innerText || '').replace(/\\s+/g, ' ').trim();
            return text.startsWith(expected) && /end date/i.test(text);
        }""",
        arg=expected,
        timeout=timeout,
    )


def _wait_for_complete_range(page, arrival, departure, timeout=20000):
    """Wait for the actual visible button text to show both selected dates."""
    expected_start = _short_picker_date(arrival)
    expected_end = _short_picker_date(departure)
    page.wait_for_function(
        """(dates) => {
            const [start, end] = dates;
            const button = document.querySelector('#custom-datepicker-calendar');
            const text = (button?.innerText || '')
                .replace(/[–—]/g, '-')
                .replace(/\\s+/g, ' ')
                .trim();
            return text.includes(start) && text.includes(end) && !/end date/i.test(text);
        }""",
        arg=[expected_start, expected_end],
        timeout=timeout,
    )


def _select_range_attempt(page, arrival, departure):
    """Make one fully verified attempt to select arrival and departure."""
    _open_picker(page)
    _click_picker_day(page, arrival)
    print(f"After arrival click: {_picker_button_text(page)}")

    # Verify the arrival before clicking the departure. This catches an
    # off-by-one or a reset in the DOC date picker before it can go unnoticed.
    try:
        _wait_for_start_date(page, arrival)
    except Exception as error:
        current = _picker_button_text(page)
        raise RuntimeError(
            f"DOC did not retain the requested arrival date {arrival.isoformat()}. "
            f"Expected the date button to show '{_short_picker_date(arrival)} - End Date'; "
            f"it currently shows '{current}'. Original wait error: {error}"
        ) from error

    # The calendar may close after the first selection. Reopen it only when
    # necessary, then verify that the arrival is still selected before choosing
    # the departure date.
    _open_picker(page)
    current = _picker_button_text(page)
    print(f"After ensuring calendar is open for departure: {current}")
    if not current.startswith(_short_picker_date(arrival)) or "end date" not in current.lower():
        raise RuntimeError(
            "DOC changed the arrival selection when its calendar was reopened. "
            f"Expected '{_short_picker_date(arrival)} - End Date'; got '{current}'."
        )

    _click_picker_day(page, departure)
    print(f"After departure click: {_picker_button_text(page)}")
    try:
        _wait_for_complete_range(page, arrival, departure)
    except Exception as error:
        current = _picker_button_text(page)
        raise RuntimeError(
            f"DOC did not complete the requested date range "
            f"{arrival.isoformat()} to {departure.isoformat()}. "
            f"Expected both dates in the date button; it currently shows '{current}'. "
            f"Original wait error: {error}"
        ) from error


def select_booking_dates(page):
    """Select and verify the target arrival/departure dates in DOC's picker."""
    arrival = target_date()
    departure = arrival + timedelta(days=TARGET_NIGHTS)
    button = page.locator("#custom-datepicker-calendar")
    button.wait_for(state="visible", timeout=90000)

    print(
        f"Selecting DOC booking dates: arrival={arrival.isoformat()}, "
        f"departure={departure.isoformat()}, nights={TARGET_NIGHTS}"
    )

    # The previous attempt exposed a picker state where the requested night
    # was not retained as the start date. Retry the complete range once, but
    # only proceed to availability parsing if the visible range is verified.
    errors = []
    for attempt in (1, 2):
        try:
            _select_range_attempt(page, arrival, departure)
            selected_text = _picker_button_text(page)
            print(
                f"DOC accepted booking range on attempt {attempt}: "
                f"{arrival.strftime('%d %B %Y')} to "
                f"{departure.strftime('%d %B %Y')}. Button: {selected_text}"
            )
            return
        except Exception as error:
            errors.append(f"attempt {attempt}: {error}")
            print(f"Date selection attempt {attempt} failed: {error}")

    raise RuntimeError(
        "Could not select and verify the DOC booking date range after two attempts. "
        "No availability check or notification was made.\n  " + "\n  ".join(errors)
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
    steps.append(("run_context.txt", lambda: (DEBUG_DIR / "run_context.txt").write_text(
        f"Booking arrival: {TARGET_DAY} {TARGET_MONTH} {TARGET_YEAR}\n"
        f"Target nights: {TARGET_NIGHTS}\n"
        f"Availability dates checked: {', '.join(d.strftime('%d %B %Y') for d in check_dates())}\n"
        f"Visible date button: {_picker_button_text(page) if page.locator('#custom-datepicker-calendar').count() else '[not present]'}\n"
    )))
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


def _wait_for_target_availability_cells(page, wanted_dates=None, timeout=90000):
    """Wait for the date-specific people and site buttons for every target day.

    DOC renders responsive duplicate row headings. Instead of waiting for those
    headings, wait for each date-specific data button in the actual calendar.
    """
    wanted_dates = wanted_dates or check_dates()
    for wanted in wanted_dates:
        target = wanted.strftime("%m/%d/%Y")
        checks = (
            (
                "people availability",
                f'button[aria-label^="Available # of People {target} -"]:visible',
            ),
            (
                "site availability",
                f'button[aria-label^="Number of sites available {target} -"]:visible',
            ),
        )

        for description, selector in checks:
            locator = page.locator(selector)
            try:
                locator.wait_for(state="visible", timeout=timeout)
            except Exception as error:
                raise RuntimeError(
                    f"DOC did not render the target-date {description} button for "
                    f"{target}. Selector: {selector!r}. This means the availability "
                    f"grid is not ready or DOC changed its markup. Original error: {error}"
                ) from error

            count = locator.count()
            if count != 1:
                raise RuntimeError(
                    f"Expected exactly one visible target-date {description} button "
                    f"for {target}, found {count}. Selector: {selector!r}"
                )
            print(
                f"Confirmed {wanted.strftime('%d %B %Y')} {description}: "
                f"{locator.get_attribute('aria-label')}"
            )


def read_target_cells():
    """Open DOC, select the booking range, and return every requested date cell."""
    from playwright.sync_api import sync_playwright

    wanted_dates = check_dates()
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

            # Wait for the actual date-specific data buttons for every requested
            # day. No assumptions about responsive row-heading visibility.
            _wait_for_target_availability_cells(page, wanted_dates, timeout=90000)
            page.wait_for_timeout(500)

            # Verify the selected range refreshed the grid and that all requested
            # dates are represented. Keep searching subsequent weekly windows if
            # a requested date is not in the current 21-day view.
            found = {}
            for press in range(MAX_WEEKS + 1):
                grid = parse_grid(page.inner_text("body"))
                first, last = grid[0], grid[-1]
                print(
                    f"Window {press}: {first['day']} {first['month']} to "
                    f"{last['day']} {last['month']} ({len(grid)} days)."
                )
                found.update(find_cells_for_dates(grid, wanted_dates))
                missing = [d for d in wanted_dates if d.isoformat() not in found]
                if not missing:
                    return {d.isoformat(): found[d.isoformat()] for d in wanted_dates}
                if press < MAX_WEEKS:
                    print(
                        "Still looking for: "
                        + ", ".join(d.strftime('%d %B %Y') for d in missing)
                    )
                    press_next_week(page)

            missing = [d.strftime("%d %B %Y") for d in wanted_dates if d.isoformat() not in found]
            raise RuntimeError(
                "Could not find all requested dates in the DOC availability grid: "
                + ", ".join(missing)
            )
        except Exception as error:
            save_debug(page, error)
            raise
        finally:
            browser.close()


def main():
    cells = read_target_cells()
    wanted_dates = check_dates()
    summaries = [format_cell_summary(wanted, cells[wanted.isoformat()]) for wanted in wanted_dates]
    open_dates = [
        wanted for wanted in wanted_dates
        if is_open(cells[wanted.isoformat()]["sites"])
        or is_open(cells[wanted.isoformat()]["people"])
    ]
    summary = "\n".join(summaries)

    print("Availability results:")
    for line in summaries:
        print(line)

    checked_label = " and ".join(wanted.strftime("%-d %B") for wanted in wanted_dates)
    if TEST_ALERT:
        notify(
            "Test alert",
            f"Your White Horse Hill checker is working. Dates checked: {checked_label}.\n{summary} (X means booked).",
            priority="default",
            tags="white_check_mark",
        )
    elif open_dates:
        available_label = ", ".join(wanted.strftime("%-d %B") for wanted in open_dates)
        notify(
            f"{SITE_NAME}: availability found for {available_label}",
            f"Availability detected for: {available_label}.\n{summary}\nOpen the booking page now.",
            priority="urgent",
            tags="tent,tada",
        )
    elif HEARTBEAT:
        notify(
            "Still watching",
            f"{SITE_NAME}: all checked dates are still booked.\n{summary}",
            priority="low",
            tags="eyes",
        )


if __name__ == "__main__":
    main()



import argparse
import json
import logging
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from bs4 import BeautifulSoup

try:
    from webdriver_manager.chrome import ChromeDriverManager
except ImportError:  # optional convenience dependency
    ChromeDriverManager = None


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

BASE_URL = "https://impds.nic.in/sale/"
STATE_NAME = "GOA"
DEFAULT_DISTRICTS = ["NORTH GOA", "SOUTH GOA"]
DEFAULT_MONTHS = [("2026", "03"), ("2026", "04")]  # (year, month) as on-site
MONTH_LABELS = {
    "01": "Jan", "02": "Feb", "03": "Mar", "04": "Apr",
    "05": "May", "06": "Jun", "07": "Jul", "08": "Aug",
    "09": "Sep", "10": "Oct", "11": "Nov", "12": "Dec",
}

DATA_DIR = Path(__file__).parent / "data" / "raw"
LOG_DIR = Path(__file__).parent / "logs"
DEBUG_DIR = Path(__file__).parent / "debug"  # screenshots/html on failure

PAGE_WAIT_TIMEOUT = 25          # seconds to wait for an element to appear
POST_CLICK_SETTLE = 0.6         # small pause after a click before reading DOM
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 4


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #

def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("fps_scraper")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S")

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    fh = logging.FileHandler(LOG_DIR / "scrape.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    return logger


log = setup_logging()


# --------------------------------------------------------------------------- #
# Selectors - the single place to tweak if the site's markup changes
# --------------------------------------------------------------------------- #

class Selectors:
    """All CSS/XPath locators live here so they're easy to fix in one place
    if the site markup changes."""

    # --- Top nav "month-year" label that opens the "Select Transaction
    #     Details" popup. Confirmed via live DOM inspection - it's a
    #     Bootstrap modal trigger targeting #myModal10, e.g.:
    #     <a class="done" href="#" data-bs-toggle="modal"
    #        data-bs-target="#myModal10"><i class="fa fa-calendar"></i>
    #        July-2026 </a>
    #     Using the attribute directly instead of text-matching - it's
    #     exact and won't break if the displayed month/year text changes. ---
    TOP_NAV_MONTH_LABEL = (By.CSS_SELECTOR, "a[data-bs-target='#myModal10']")
    SELECT_TRANSACTION_MODAL_ID = "myModal10"

    # --- "Select Transaction Details" modal (#myModal10) ---
    # NOT USED ANYMORE - kept only for reference. select_month() now
    # navigates directly via URL (?month=N&year=YYYY), confirmed working
    # and far more reliable than clicking through this popup.
    # NOTE: using '.' rather than text() below - text() only returns DIRECT
    # text-node children individually, so contains(text(), X) silently only
    # checks the first one and misses anything after a nested <i>/<span>
    # (this is exactly what broke TOP_NAV_MONTH_LABEL above). '.' gives the
    # full concatenated string-value of the element instead.
    YEAR_OPTION = (By.XPATH, f"//div[@id='{SELECT_TRANSACTION_MODAL_ID}']//a[normalize-space(.)='{{year}}']")
    MONTH_OPTION = (By.XPATH, f"//div[@id='{SELECT_TRANSACTION_MODAL_ID}']//a[normalize-space(.)='{{month_label}}']")

    # --- Home dashboard summary cards ---
    # Confirmed via real page source: the "States" card's active-count is a
    # literal link to this modal - "Active <a href="#myModal11">33</a> / Total 34"
    STATES_CARD = (By.XPATH, "//a[contains(@href,'myModal11')]")
    # Districts/FPS cards only become clickable drill-downs *after* a state
    # is selected, so their markup wasn't visible on the all-India page -
    # still unverified, same "grab outerHTML if this breaks" caveat applies.
    DISTRICTS_CARD = (By.XPATH, "//*[contains(translate(.,'districts','DISTRICTS'),'DISTRICTS') and (self::a or self::div or self::h4 or self::p)]")
    # Confirmed via real DOM on the DISTRICT page (not the homepage - an
    # earlier snapshot was mistakenly taken from the homepage and had the
    # wrong, much larger nationwide count). The real element is a plain
    # <span> styled to look like a link via underline CSS, not an <a>:
    #   <span class="counter1 counter_num3" style="...underline;">240</span>
    # "counter_num3" - guessing this is positionally the 3rd of a
    # States/Districts/FPS counter triplet on this page; matching on that
    # class is more specific than text-matching a number that changes.
    FPS_CARD_LINK = (By.XPATH, "//span[contains(@class,'counter_num3')]")

    # --- "Live States" modal ---
    # Confirmed via real page source: state markers use a `title` attribute,
    # not visible link text, e.g. <a href="#" title="GOA"><img .../></a>.
    # Matching on title (with a text-based OR as backup in case the modal's
    # own list renders differently from the map overlay markers).
    STATE_LINK_TEMPLATE = (By.XPATH, "//a[@title='{state}' or normalize-space(.)='{state}']")

    # --- "Live District" modal ---
    # Same title-attribute convention observed for states likely applies
    # here too - matching both title and text as a hedge until confirmed.
    DISTRICT_LINK_TEMPLATE = (By.XPATH, "//a[@title='{district}' or normalize-space(translate(., 'abcdefghijklmnopqrstuvwxyz', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'))='{district}']")

    # --- FPS list page ---
    FPS_LIST_PANEL = (By.XPATH, "//*[contains(@class,'fps-list') or contains(@id,'fpsList') or contains(@id,'fps_list')]")
    FPS_LIST_ITEMS = (By.XPATH, "//*[contains(@class,'fps-list') or contains(@id,'fpsList') or contains(@id,'fps_list')]//li//a | //*[contains(@class,'fps-list') or contains(@id,'fpsList') or contains(@id,'fps_list')]//a")
    # Fallback: any left-hand list of "id : name" style links on the page
    FPS_LIST_ITEMS_FALLBACK = (By.XPATH, "//a[contains(.,':')]")

    RIGHT_PANEL = (By.XPATH, "//*[contains(@class,'right-panel') or contains(@id,'rightPanel') or contains(@id,'fpsDetails') or contains(@id,'fps_details')]")

    # --- Coarse Grains "+" expand toggle inside the Distributed Quantity table ---
    COARSE_GRAINS_TOGGLE = (By.XPATH, "//tr[contains(translate(normalize-space(.),'coarse grains','COARSE GRAINS'),'COARSE GRAINS')]//*[self::a or self::span or self::i][contains(@class,'plus') or contains(.,'+')]")


def _by_text_exact(tag_xpath_any="*", text=""):
    """Helper to build an XPath matching an element by exact visible text
    (uses '.' - the element's full string-value - not text(), which only
    checks direct text-node children and breaks around nested icons/spans)."""
    return (By.XPATH, f"//{tag_xpath_any}[normalize-space(.)='{text}']")


# --------------------------------------------------------------------------- #
# Data structures
# --------------------------------------------------------------------------- #

@dataclass
class FPSRecord:
    year: str
    month: str
    state: str
    district: str
    fps_id: str
    fps_name: str
    summary: dict = field(default_factory=dict)
    number_of_transaction: dict = field(default_factory=dict)
    number_of_transacted_ration_card: dict = field(default_factory=dict)
    distributed_quantity_kg: dict = field(default_factory=dict)
    scrape_status: str = "ok"          # ok | partial | failed
    scrape_notes: list = field(default_factory=list)

    def to_dict(self):
        return {
            "year": self.year,
            "month": self.month,
            "state": self.state,
            "district": self.district,
            "fps_id": self.fps_id,
            "fps_name": self.fps_name,
            "summary": self.summary,
            "number_of_transaction": self.number_of_transaction,
            "number_of_transacted_ration_card": self.number_of_transacted_ration_card,
            "distributed_quantity_kg": self.distributed_quantity_kg,
            "scrape_status": self.scrape_status,
            "scrape_notes": self.scrape_notes,
        }


# --------------------------------------------------------------------------- #
# Utility helpers
# --------------------------------------------------------------------------- #

def slugify(text: str) -> str:
    text = text.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    return text.strip("_")


def clean_number(raw: Optional[str]):
    """'1,234.56' -> 1234.56 ; '' / '-' / None -> 0.0 ; leaves non-numeric as-is."""
    if raw is None:
        return 0.0
    txt = str(raw).strip().replace(",", "")
    if txt in ("", "-", "--", "N/A", "NA", "null"):
        return 0.0
    try:
        val = float(txt)
        return int(val) if val.is_integer() else val
    except ValueError:
        return txt  # leave untouched if genuinely not numeric


def with_retries(fn, *args, what="operation", retries=MAX_RETRIES, **kwargs):
    """Run fn(*args, **kwargs) with retries + exponential-ish backoff.
    Fails immediately (no point retrying) if the browser session itself has
    died - that needs a driver rebuild, which happens one level up in main()."""
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - deliberately broad, this is a scraper
            if is_dead_session(exc):
                log.error("  browser session died during %s - not retrying locally, propagating up", what)
                raise
            last_exc = exc
            log.warning("  retry %s/%s for %s failed: %s", attempt, retries, what, exc)
            time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    log.error("  giving up on %s after %s attempts: %s", what, retries, last_exc)
    raise last_exc


def save_debug_snapshot(driver, tag: str):
    """On failure, dump a screenshot + HTML so selectors can be fixed offline."""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        driver.save_screenshot(str(DEBUG_DIR / f"{tag}_{stamp}.png"))
        (DEBUG_DIR / f"{tag}_{stamp}.html").write_text(driver.page_source, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# Selenium driver setup
# --------------------------------------------------------------------------- #

def build_driver(headless: bool = True) -> webdriver.Chrome:
    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1600,1000")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
    # Government sites often run basic bot-detection that specifically looks
    # for the automation flags Selenium sets by default - strip those out.
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    if ChromeDriverManager is not None:
        service = Service(ChromeDriverManager().install())
        driver = webdriver.Chrome(service=service, options=options)
    else:
        # Assumes `chromedriver` is already on PATH
        driver = webdriver.Chrome(options=options)

    driver.set_page_load_timeout(60)
    # Patch navigator.webdriver back to undefined - the single most common
    # signal naive bot-detection checks for.
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"},
    )
    return driver


def wait_for(driver, locator, timeout=PAGE_WAIT_TIMEOUT, clickable=False):
    condition = EC.element_to_be_clickable(locator) if clickable else EC.presence_of_element_located(locator)
    return WebDriverWait(driver, timeout).until(condition)


def get_url(driver, url: str, timeout=PAGE_WAIT_TIMEOUT):
    """driver.get() plus an explicit wait for document.readyState == complete.
    A plain driver.get() returns as soon as the initial HTML response comes
    back - it does NOT wait for the page's own JS to finish setting up the
    nav/modals, which is what was timing out here.

    Also retries the navigation itself: the site has been resetting the
    connection intermittently (WinError 10054 / ConnectionResetError) on
    plain page loads, not just on element waits, and that wasn't being
    caught anywhere before - one reset was enough to kill the whole run.
    """
    def _do_get():
        driver.get(url)

    with_retries(_do_get, what=f"navigate to {url}", retries=MAX_RETRIES)

    try:
        WebDriverWait(driver, timeout).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
    except TimeoutException:
        log.warning("  page did not report readyState=complete within %ss, continuing anyway", timeout)
    time.sleep(1.0)  # small buffer for any post-load JS/AJAX to settle

    iframes = driver.find_elements(By.TAG_NAME, "iframe")
    if iframes:
        srcs = [f.get_attribute("src") for f in iframes]
        log.info("  page has %d iframe(s): %s", len(iframes), srcs)


def find_clickable_anywhere(driver, locator, timeout=PAGE_WAIT_TIMEOUT):
    """
    Try to find+wait-for a clickable element in the main document first.
    If that fails, check any <iframe>s on the page and search inside each
    one - some government dashboards embed their actual content in a frame,
    which Selenium cannot see into unless you explicitly switch to it, even
    though the element is plainly visible on screen to a human.
    """
    driver.switch_to.default_content()
    try:
        return WebDriverWait(driver, timeout).until(EC.element_to_be_clickable(locator)), None
    except TimeoutException:
        pass

    iframes = driver.find_elements(By.TAG_NAME, "iframe")
    if iframes:
        log.info("  not found in main document, checking %d iframe(s)...", len(iframes))
    for i, frame in enumerate(iframes):
        try:
            driver.switch_to.default_content()
            driver.switch_to.frame(frame)
            el = WebDriverWait(driver, 5).until(EC.element_to_be_clickable(locator))
            log.info("  found it inside iframe #%d", i)
            return el, frame
        except TimeoutException:
            continue

    driver.switch_to.default_content()
    raise TimeoutException(
        f"Element not found in main document or any of {len(iframes)} iframe(s): {locator}"
    )


def safe_click(driver, locator, timeout=PAGE_WAIT_TIMEOUT):
    el, frame = find_clickable_anywhere(driver, locator, timeout=timeout)
    try:
        el.click()
    except ElementClickInterceptedException:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
        time.sleep(0.3)
        driver.execute_script("arguments[0].click();", el)
    time.sleep(POST_CLICK_SETTLE)
    # Note: if the click was inside an iframe, we deliberately stay switched
    # into that frame's context afterward (driver.switch_to.frame persists)
    # so the caller's next find/click on content revealed inside that same
    # frame keeps working. Call driver.switch_to.default_content() manually
    # if you need to get back to the top-level page.
    return el


# --------------------------------------------------------------------------- #
# Navigation steps
# --------------------------------------------------------------------------- #

def select_month(driver, year: str, month: str):
    """
    Confirmed via manual testing: the site accepts month/year as URL query
    params on this exact path (no zero-padding on month), e.g.:
        https://impds.nic.in/sale/stateUnautmated?month=3&year=2026
    Navigating straight there is far more reliable than clicking through
    the "Select Transaction Details" popup, so that's what we do instead.
    """
    month_num = int(month)  # site wants "3", not "03"
    url = f"{BASE_URL}stateUnautmated?month={month_num}&year={year}"
    log.info("Selecting period %s-%s via direct URL: %s", year, month, url)
    get_url(driver, url)


def go_to_state(driver, state: str):
    log.info("Opening state: %s", state)
    safe_click(driver, Selectors.STATES_CARD)
    state_locator = (Selectors.STATE_LINK_TEMPLATE[0], Selectors.STATE_LINK_TEMPLATE[1].format(state=state))
    safe_click(driver, state_locator)
    time.sleep(1.0)


def go_to_district(driver, district: str):
    log.info("Opening district: %s", district)
    safe_click(driver, Selectors.DISTRICTS_CARD)
    district_locator = (
        Selectors.DISTRICT_LINK_TEMPLATE[0],
        Selectors.DISTRICT_LINK_TEMPLATE[1].format(district=district.upper()),
    )
    safe_click(driver, district_locator)
    time.sleep(1.0)


def go_to_fps_list(driver):
    log.info("Opening FPS list")
    safe_click(driver, Selectors.FPS_CARD_LINK)
    time.sleep(1.0)


def get_fps_entries(driver):
    """
    Returns a list of (fps_id, fps_name) parsed from the left-panel links,
    which are expected to read like "158500100001 : Smt Sanna Sanjay Padte".
    """
    try:
        wait_for(driver, Selectors.FPS_LIST_ITEMS, timeout=PAGE_WAIT_TIMEOUT)
        elements = driver.find_elements(*Selectors.FPS_LIST_ITEMS)
        if not elements:
            elements = driver.find_elements(*Selectors.FPS_LIST_ITEMS_FALLBACK)
    except TimeoutException:
        elements = driver.find_elements(*Selectors.FPS_LIST_ITEMS_FALLBACK)

    entries = []
    seen = set()
    for el in elements:
        raw = el.text.strip()
        if not raw or ":" not in raw:
            continue
        fps_id, _, fps_name = raw.partition(":")
        fps_id = fps_id.strip()
        fps_name = fps_name.strip()
        if not fps_id or fps_id in seen:
            continue
        seen.add(fps_id)
        entries.append((fps_id, fps_name))
    return entries


def click_fps(driver, fps_id: str):
    """Click the FPS's entry in the left panel and wait for the right panel
    to actually update (diff innerHTML before/after instead of blind sleep)."""
    locator = (By.XPATH, f"//a[contains(.,'{fps_id}')]")
    el = wait_for(driver, locator, clickable=True)

    try:
        old_panel = driver.find_element(*Selectors.RIGHT_PANEL)
        old_html = old_panel.get_attribute("innerHTML")
    except NoSuchElementException:
        old_panel, old_html = None, None

    try:
        el.click()
    except ElementClickInterceptedException:
        driver.execute_script("arguments[0].click();", el)

    # some shops have identical (all-zero) data so this can legitimately
    # time out - don't treat that as fatal, just warn and move on
    if old_panel is not None:
        try:
            WebDriverWait(driver, PAGE_WAIT_TIMEOUT).until(
                lambda d: d.find_element(*Selectors.RIGHT_PANEL).get_attribute("innerHTML") != old_html
            )
        except TimeoutException:
            log.warning("  right panel content did not visibly change for FPS %s (continuing anyway)", fps_id)

    time.sleep(POST_CLICK_SETTLE)


def expand_coarse_grains(driver):
    """Click the '+' toggle next to Coarse Grains so sub-commodities render."""
    try:
        toggle = driver.find_element(*Selectors.COARSE_GRAINS_TOGGLE)
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", toggle)
        try:
            toggle.click()
        except ElementClickInterceptedException:
            driver.execute_script("arguments[0].click();", toggle)
        time.sleep(0.4)
        return True
    except NoSuchElementException:
        return False


# --------------------------------------------------------------------------- #
# Scraping the right panel
# --------------------------------------------------------------------------- #

SUMMARY_CARD_LABELS = {
    "total e-transaction": "total_e_transaction",
    "aadhaar authenticated": "aadhaar_authenticated",
    "other mode authenticated": "other_mode_authenticated",
    "non-authenticated": "non_authenticated",
}

TXN_ROW_LABELS = {"phh": "PHH", "priority household": "PHH", "aay": "AAY", "antyodaya": "AAY"}
TXN_COL_LABELS = ["regular", "intra state", "inter state", "total"]

COMMODITY_ROW_LABELS = [
    "wheat", "fortified rice", "rice", "coarse grains",
    "barley", "bajra", "maize", "jowar", "ragi", "kodo", "total",
]


def parse_summary_cards(soup: BeautifulSoup) -> dict:
    """
    Summary cards are small blocks each containing a label and a number.
    We search generically for the four known labels and grab the nearest
    following numeric text, rather than relying on a specific div class.
    """
    out = {}
    text_blob = soup.get_text("\n")
    lines = [ln.strip() for ln in text_blob.split("\n") if ln.strip()]

    for i, line in enumerate(lines):
        norm = line.lower().strip()
        for label, key in SUMMARY_CARD_LABELS.items():
            if norm == label or norm.startswith(label):
                # scan forward a few lines for the first numeric-looking value
                for j in range(i + 1, min(i + 4, len(lines))):
                    candidate = lines[j].replace(",", "").replace("%", "").strip()
                    if re.match(r"^-?\d+(\.\d+)?$", candidate):
                        out[key] = clean_number(lines[j])
                        break
                out.setdefault(key, None)
    return out


def _find_table_by_heading(soup: BeautifulSoup, heading_fragment: str):
    """
    Find a <table> that is preceded by (or contains, in some layouts) a
    heading/caption whose text includes heading_fragment (case-insensitive).
    """
    heading_fragment = heading_fragment.lower()

    # 1) heading tag followed later in the DOM by a table
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "strong", "div", "span", "caption"]):
        txt = tag.get_text(strip=True).lower()
        if heading_fragment in txt:
            table = tag.find_next("table")
            if table:
                return table

    # 2) table whose own caption/first row mentions the fragment
    for table in soup.find_all("table"):
        if heading_fragment in table.get_text(" ", strip=True).lower()[:200]:
            return table

    return None


def _table_to_rowdict(table) -> dict:
    """Generic '<table>' -> {row_label: {col_label: value}} using the header row."""
    rows = table.find_all("tr")
    if not rows:
        return {}

    header_cells = [c.get_text(strip=True) for c in rows[0].find_all(["th", "td"])]
    result = {}
    for row in rows[1:]:
        cells = row.find_all(["th", "td"])
        if not cells:
            continue
        row_label = cells[0].get_text(strip=True)
        if not row_label:
            continue
        row_data = {}
        for idx, cell in enumerate(cells[1:], start=1):
            col_label = header_cells[idx] if idx < len(header_cells) else f"col_{idx}"
            row_data[col_label] = clean_number(cell.get_text(strip=True))
        result[row_label] = row_data
    return result


def parse_number_of_transaction(soup) -> dict:
    table = _find_table_by_heading(soup, "Number of Transaction")
    return _table_to_rowdict(table) if table else {}


def parse_number_of_transacted_ration_card(soup) -> dict:
    table = _find_table_by_heading(soup, "Number of Transacted Ration Card")
    return _table_to_rowdict(table) if table else {}


def parse_distributed_quantity(soup) -> dict:
    """
    Distributed Quantity table, with Coarse Grains already expanded (the
    caller is responsible for clicking the '+' toggle beforehand so the
    sub-commodity rows - Barley, Bajra, Maize, Jowar, Ragi, Kodo - are
    present in the DOM when this runs).
    """
    table = _find_table_by_heading(soup, "Distributed Quantity")
    return _table_to_rowdict(table) if table else {}


def scrape_current_fps_panel(driver, expected_rows_hint=True) -> dict:
    """Grab and parse the right panel for whichever FPS is currently selected."""
    html = driver.page_source
    soup = BeautifulSoup(html, "html.parser")

    summary = parse_summary_cards(soup)
    txn = parse_number_of_transaction(soup)
    ration_card = parse_number_of_transacted_ration_card(soup)
    dist_qty = parse_distributed_quantity(soup)

    notes = []
    if not summary:
        notes.append("summary cards not found/parsed")
    if not txn:
        notes.append("number_of_transaction table not found/parsed")
    if not ration_card:
        notes.append("number_of_transacted_ration_card table not found/parsed")
    if not dist_qty:
        notes.append("distributed_quantity table not found/parsed")
    else:
        missing_sub_commodities = [
            c for c in ["Barley", "Bajra", "Maize", "Jowar", "Ragi", "Kodo"]
            if c not in dist_qty
        ]
        if missing_sub_commodities:
            notes.append(f"coarse grains not fully expanded, missing: {missing_sub_commodities}")

    return {
        "summary": summary,
        "number_of_transaction": txn,
        "number_of_transacted_ration_card": ration_card,
        "distributed_quantity_kg": dist_qty,
        "notes": notes,
    }


# --------------------------------------------------------------------------- #
# Per-FPS orchestration
# --------------------------------------------------------------------------- #

def output_path(year: str, month: str, district: str, fps_id: str, fps_name: str) -> Path:
    period = f"{year}-{month}"
    district_slug = slugify(district)
    fname = f"{fps_id}_{slugify(fps_name)}.json"
    return DATA_DIR / period / district_slug / fname


def scrape_one_fps(driver, year, month, district, fps_id, fps_name) -> FPSRecord:
    record = FPSRecord(
        year=year, month=month, state=STATE_NAME, district=district,
        fps_id=fps_id, fps_name=fps_name,
    )

    def _do_scrape():
        click_fps(driver, fps_id)
        expand_coarse_grains(driver)
        return scrape_current_fps_panel(driver)

    try:
        parsed = with_retries(_do_scrape, what=f"FPS {fps_id} ({fps_name})")
        record.summary = parsed["summary"]
        record.number_of_transaction = parsed["number_of_transaction"]
        record.number_of_transacted_ration_card = parsed["number_of_transacted_ration_card"]
        record.distributed_quantity_kg = parsed["distributed_quantity_kg"]
        record.scrape_notes = parsed["notes"]
        record.scrape_status = "ok" if not parsed["notes"] else "partial"
    except Exception as exc:  # noqa: BLE001 - an individual FPS failing must not kill the run
        if is_dead_session(exc):
            # Don't swallow this one - if the browser itself crashed, every
            # subsequent FPS would just fail the same way. Let it propagate
            # so main()'s recovery logic can rebuild the driver and resume.
            raise
        log.error("  FPS %s (%s) failed after retries: %s", fps_id, fps_name, exc)
        save_debug_snapshot(driver, f"fps_fail_{fps_id}")
        record.scrape_status = "failed"
        record.scrape_notes = [f"exception: {exc}", traceback.format_exc(limit=3)]

    return record


def save_record(record: FPSRecord):
    path = output_path(record.year, record.month, record.district, record.fps_id, record.fps_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Main driver loop
# --------------------------------------------------------------------------- #

def scrape_period(driver, year: str, month: str, districts: list, resume: bool):
    select_month(driver, year, month)
    go_to_state(driver, STATE_NAME)

    for district in districts:
        log.info("=== %s-%s | %s ===", year, month, district)
        try:
            go_to_district(driver, district)
            go_to_fps_list(driver)
        except Exception as exc:  # noqa: BLE001
            if is_dead_session(exc):
                raise  # let main() rebuild the driver instead of attempting recovery on a dead session
            log.error("Could not open FPS list for %s-%s / %s: %s", year, month, district, exc)
            save_debug_snapshot(driver, f"district_fail_{slugify(district)}")
            # Try to recover by going back to the base URL for the next district
            get_url(driver, BASE_URL)
            select_month(driver, year, month)
            go_to_state(driver, STATE_NAME)
            continue

        fps_entries = with_retries(get_fps_entries, driver, what=f"FPS list for {district}")
        total = len(fps_entries)
        log.info("Found %s FPS in %s", total, district)

        done = 0
        for fps_id, fps_name in fps_entries:
            target_path = output_path(year, month, district, fps_id, fps_name)
            if resume and target_path.exists():
                done += 1
                log.info("[%s/%s] %s (%s) already scraped, skipping (--resume)", done, total, fps_id, fps_name)
                continue

            record = scrape_one_fps(driver, year, month, district, fps_id, fps_name)
            save_record(record)
            done += 1
            log.info(
                "[%s/%s] %s (%s) -> %s",
                done, total, fps_id, fps_name, record.scrape_status,
            )

        log.info("Finished %s-%s | %s : %s/%s FPS processed", year, month, district, done, total)

        # Navigate back up to the state page for the next district
        get_url(driver, BASE_URL)
        select_month(driver, year, month)
        go_to_state(driver, STATE_NAME)


def parse_args():
    parser = argparse.ArgumentParser(description="Scrape IMPDS FPS sale data for Goa.")
    parser.add_argument("--headless", dest="headless", action="store_true", default=True)
    parser.add_argument("--no-headless", dest="headless", action="store_false")
    parser.add_argument(
        "--months", nargs="+", default=[f"{y}-{m}" for y, m in DEFAULT_MONTHS],
        help="Months to scrape, e.g. --months 2026-03 2026-04",
    )
    parser.add_argument("--districts", nargs="+", default=DEFAULT_DISTRICTS)
    parser.add_argument("--resume", action="store_true", default=False,
                         help="Skip FPS that already have a saved JSON file.")
    return parser.parse_args()


def is_dead_session(exc: BaseException) -> bool:
    """Detect the specific failure mode where Chrome itself crashed/closed
    mid-run, as opposed to a normal selector/timeout problem. Retrying
    against a dead session just fails forever - the driver has to be
    rebuilt from scratch."""
    from selenium.common.exceptions import InvalidSessionIdException, WebDriverException
    return isinstance(exc, (InvalidSessionIdException, WebDriverException)) and (
        isinstance(exc, InvalidSessionIdException)
        or "invalid session id" in str(exc).lower()
        or "session deleted" in str(exc).lower()
        or "chrome not reachable" in str(exc).lower()
    )


def main():
    args = parse_args()
    months = [tuple(m.split("-")) for m in args.months]  # [("2026","03"), ...]

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.info("Starting scrape | months=%s | districts=%s | headless=%s | resume=%s",
              months, args.districts, args.headless, args.resume)

    driver = build_driver(headless=args.headless)
    try:
        for year, month in months:
            month_attempts = 0
            max_month_attempts = 2  # 1 normal + 1 recovery-after-crash retry

            while month_attempts < max_month_attempts:
                month_attempts += 1
                try:
                    get_url(driver, BASE_URL)
                    # Force --resume on any recovery retry so a crash mid-district
                    # doesn't re-scrape everything already saved before it died.
                    resume_flag = args.resume or (month_attempts > 1)
                    scrape_period(driver, year, month, args.districts, resume_flag)
                    break  # month finished without a session crash
                except Exception as exc:  # noqa: BLE001 - one bad month shouldn't kill the whole run
                    if is_dead_session(exc) and month_attempts < max_month_attempts:
                        log.error(
                            "  Chrome session died mid-run (%s) - rebuilding browser and "
                            "retrying %s-%s with --resume", exc, year, month,
                        )
                        try:
                            driver.quit()
                        except Exception:  # noqa: BLE001 - old session is already dead, ignore quit errors
                            pass
                        driver = build_driver(headless=args.headless)
                        continue  # retry this month with a fresh driver
                    log.error("Month %s-%s failed entirely: %s", year, month, exc)
                    try:
                        save_debug_snapshot(driver, f"month_fail_{year}_{month}")
                    except Exception:  # noqa: BLE001 - driver may be dead, can't screenshot
                        pass
                    log.error(traceback.format_exc())
                    break
    finally:
        try:
            driver.quit()
        except Exception:  # noqa: BLE001
            pass

    log.info("Scrape run complete. See data/raw/ for output and logs/scrape.log for the full log.")


if __name__ == "__main__":
    main()
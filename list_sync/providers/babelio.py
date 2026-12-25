"""
Babelio provider for ListSync (fork addition).

Babelio (https://www.babelio.com) is a French books community site. This
provider scrapes the authenticated account's own library
("mabibliotheque.php", paginated) and returns book items for the
Shelfmark sync target (see list_sync/api/shelfmark.py).

Authentication is the hard part: every single page on babelio.com,
including the homepage, sits behind a WAF that serves a "drag the slider to
verify you're human" challenge to anything that isn't a real browser. There
is no way around it with plain HTTP requests. So this provider:

1. Tries to reuse a cached, previously-authenticated `requests` session
   (cookies persisted to data/babelio_session.json). Once logged in, plain
   requests work fine for scraping - the WAF only interactively challenges
   unauthenticated/unrecognised sessions.
2. Falls back to a one-off Selenium (SeleniumBase, undetected-chromedriver
   mode) login when the cached session is missing or stale: solves the
   slider captcha with a human-like drag (ActionChains), fills the login
   form with BABELIO_EMAIL/BABELIO_PASSWORD, and caches the resulting
   session cookies for next time.

This is inherently more fragile than the other providers (it depends on
Babelio's anti-bot challenge not changing shape). If login starts failing,
check the logs for the exact step that failed - the DOM selectors used here
(#slider-track, #slider-thumb, data-drag-distance) were verified against the
live site, but the post-captcha login form field names are best-effort
(matched generically by input type, not hardcoded names).
"""

import hashlib
import html as html_module
import json
import logging
import os
import random
import re
import time
from typing import Any, Dict, List, Optional

import requests

from . import register_provider, check_and_raise_if_cancelled, SyncCancelledException
from ..config import get_babelio_credentials
from ..utils.logger import DATA_DIR

BASE_URL = "https://www.babelio.com"

_LEGACY_SESSION_CACHE_PATH = os.path.join(DATA_DIR, "babelio_session.json")


def _session_cache_path(email: str) -> str:
    """One cookie jar per Babelio account.

    Several users can each add their own bookshelf, and a shared jar would
    make them fight over the same session file (and each other's library).
    """
    digest = hashlib.sha1((email or "").strip().lower().encode()).hexdigest()[:10]
    return os.path.join(DATA_DIR, f"babelio_session_{digest}.json")

_REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr,fr-FR;q=0.9,en-US;q=0.8,en;q=0.7",
}


def _get_proxy() -> Optional[str]:
    """Optional egress proxy for Babelio only (e.g. a gluetun HTTP proxy).

    Set BABELIO_PROXY=http://host:port (or socks5://...) to route all Babelio
    traffic - plain requests and the Selenium login - through a clean IP
    without moving the rest of list-sync. Unset means direct.
    """
    proxy = (os.getenv("BABELIO_PROXY") or "").strip()
    return proxy or None


def _requests_proxies() -> Optional[Dict[str, str]]:
    proxy = _get_proxy()
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


# Row extraction regexes, matched against the raw HTML of one mabibliotheque.php page.
# Babelio migrated to a new v3 layout where each book is a <li class="lib-book">
# inside <ul class="lib-books">:
#   <li class="lib-book" id="b123456789">
#     <a href="/livres/Author-Title/12345" class="lib-book-cover">...</a>
#     <div class="lib-book-main">
#       <h3 class="lib-book-title"><a href="/livres/Author-Title/12345">Title</a></h3>
#       <p class="lib-book-author"><a href="/auteur/Author/999">Author Name</a><span class="lib-book-year">2007</span></p>
#       ...
_ROW_SPLIT_RE = re.compile(r'<li class="lib-book"[^>]*>')
_TITLE_RE = re.compile(r'<h3 class="lib-book-title"><a[^>]*>(.*?)</a></h3>', re.DOTALL)
_YEAR_RE = re.compile(r'<span class="lib-book-year">(\d{4})</span>')
_AUTHOR_RE = re.compile(r'<a[^>]*href="/auteur/[^"]*"[^>]*>(.*?)</a>', re.DOTALL)
_EDITOR_RE = re.compile(r'<span class="titre_livre_editor">(.*?)</span>', re.DOTALL)
_BABELIO_BOOK_ID_RE = re.compile(r'/livres/[^/"]+/(\d+)')


# ---------------------------------------------------------------------------
# Session cache
# ---------------------------------------------------------------------------

def _load_cached_cookies(email: str = "") -> Optional[Dict[str, str]]:
    path = _session_cache_path(email) if email else _LEGACY_SESSION_CACHE_PATH
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        cookies = data.get("cookies")
        return cookies if cookies else None
    except Exception as exc:  # noqa: BLE001 - cache is best-effort
        logging.debug(f"Babelio: could not read cached session ({exc})")
        return None


def _save_cookies(cookies: Dict[str, str], email: str = "") -> None:
    path = _session_cache_path(email) if email else _LEGACY_SESSION_CACHE_PATH
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"cookies": cookies, "saved_at": time.time()}, fh)
        logging.debug("Babelio: session cookies cached to disk")
    except Exception as exc:  # noqa: BLE001
        logging.debug(f"Babelio: could not cache session cookies ({exc})")


def _build_session(cookies: Dict[str, str]) -> requests.Session:
    session = requests.Session()
    session.headers.update(_REQUEST_HEADERS)
    proxies = _requests_proxies()
    if proxies:
        session.proxies.update(proxies)
    for name, value in cookies.items():
        session.cookies.set(name, value, domain="www.babelio.com")
    return session


def _is_authenticated_page(html_text: str) -> bool:
    """True if `html_text` is a real, logged-in mabibliotheque.php page (not
    the WAF's "Vérification de sécurité" interstitial and not a logged-out
    redirect)."""
    if "Vérification de sécurité" in html_text:
        return False
    return "mes_livres_con" in html_text or 'id="hid_user"' in html_text


# ---------------------------------------------------------------------------
# Selenium login (only used when the cached session is missing/stale)
# ---------------------------------------------------------------------------



def _ease_out_quad(t: float) -> float:
    """Quadratic ease-out: slows down as it approaches the target."""
    return 1 - (1 - t) ** 2
def _solve_slider_captcha(sb, timeout: int = 12) -> bool:
    """
    Solve Babelio's "glisser pour vérifier" drag-slider WAF challenge, if
    present on the current page. Returns True if no challenge was present,
    or if it was solved successfully.

    A human-like drag trajectory (ease-out quad, jitter, pauses) is used.
    After the drag, we wait for the slider to disappear; if it persists
    (we land on /captcha.php), the attempt is marked as failed so the
    outer retry loop can reload the page and try again.
    """
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.action_chains import ActionChains

    try:
        sb.wait_for_element_present("#slider-track", timeout=timeout)
    except Exception:
        return True  # No challenge on this page.

    try:
        track = sb.driver.find_element(By.ID, "slider-track")
        thumb = sb.driver.find_element(By.ID, "slider-thumb")
        advertised = int(track.get_attribute("data-drag-distance") or "231")
        try:
            geometric = int(track.rect["width"] - thumb.rect["width"] + 2)
        except Exception:  # noqa: BLE001
            geometric = advertised
        distance = max(advertised, geometric)

        # Simulate a user reading the challenge before starting to drag.
        sb.sleep(random.uniform(0.5, 1.2))

        actions = ActionChains(sb.driver)
        actions.move_to_element(thumb)
        actions.click_and_hold()
        actions.pause(random.uniform(0.1, 0.25))

        steps = random.randint(24, 32)
        # ease-out quad: fast at start, slow at the end
        positions = [_ease_out_quad(i / steps) * distance for i in range(steps + 1)]
        deltas = [positions[i + 1] - positions[i] for i in range(steps)]
        # Keep only non-zero deltas
        deltas = [d for d in deltas if d != 0]
        # Drop some early deltas to simulate hesitation, then renormalize
        keep = []
        for d in deltas:
            if random.random() < 0.2 and len(keep) < 3:
                continue
            keep.append(d)
        # renormalize total distance to `distance`
        factor = distance / sum(keep) if sum(keep) > 0 else 1.0
        keep = [int(d * factor) for d in keep]
        # ensure at least one step has movement
        if not keep:
            keep = [distance // steps] * steps

        actions.move_to_element(thumb)
        actions.click_and_hold()
        actions.pause(random.uniform(0.1, 0.2))

        for i, dx in enumerate(keep):
            jitter_y = random.randint(-3, 3)
            # progressive pause: slower near the end
            pause = random.uniform(0.03, 0.08) * (1 + i / len(keep))
            actions.move_by_offset(dx, jitter_y).pause(pause)

        actions.pause(random.uniform(0.3, 0.6))
        actions.release()
        actions.perform()
        sb.sleep(2)
    except Exception as exc:  # noqa: BLE001
        logging.warning(f"Babelio: slider captcha drag attempt failed: {exc}")
        return False

    # Check whether the slider disappeared or if we landed on the challenge page.
    url = sb.get_current_url()
    title = sb.get_title()
    slider_gone = len(sb.find_elements("#slider-track")) == 0
    is_captcha = "captcha.php" in url or "Vérification de sécurité" in title

    if slider_gone and not is_captcha:
        # Success: slider removed and we're on the login page.
        return True
    else:
        # Failure: either the slider is still there, or we're on /captcha.php.
        # Log for diagnostics and return False so the outer retry loop can
        # reload the page and try again.
        logging.debug(
            f"slider_gone={slider_gone} url={url[:120]} title={title[:80]}"
        )
        return False

def _dismiss_consent_if_present(sb) -> None:
    """
    Close the appconsent cookie banner if it covers the page (it blocks the
    submit button with a full-screen iframe). Prefers declining non-essential
    cookies ("Continue without accepting"); falls back to "Accept all".
    """
    try:
        frames = sb.find_elements('iframe[title="Consent window"]')
        if not frames:
            return
        sb.switch_to_frame('iframe[title="Consent window"]')
        for text in (
            "Continue without accepting",
            "Continuer sans accepter",
            "Accept all",
            "Tout accepter",
        ):
            buttons = sb.find_elements("tag name", "button")
            for button in buttons:
                if text.lower() in (button.text or "").lower():
                    button.click()
                    try:
                        sb.switch_to_default_content()
                    except Exception:  # noqa: BLE001
                        pass
                    sb.sleep(1)
                    # Give the consent script a moment to remove its overlay;
                    # otherwise the next click can be intercepted by the iframe.
                    try:
                        sb.wait_for_element_not_present('iframe[title="Consent window"]', timeout=5)
                    except Exception:  # noqa: BLE001
                        pass
                    return
        try:
            sb.switch_to_default_content()
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001 - consent is best-effort
        logging.debug(f"Babelio: could not dismiss consent banner ({exc})")
        try:
            sb.switch_to_default_content()
        except Exception:  # noqa: BLE001
            pass


def _find_login_form(sb):
    """Return Babelio's login <form>, if present."""
    for selector in ("form[action*='connection.php']", "form[action*='connexion.php']"):
        forms = sb.find_elements(selector)
        if forms:
            return forms[0]
    return None


def _fill_login_form(sb, email: str, password: str) -> bool:
    """
    Fill and submit Babelio's login form (/connection.php).

    The form fields are name="Login" and name="Password". The submit control
    is a <button name="sub_btn">Se connecter</button>; it is *not* an
    <input name="sub_btn">. Searching globally for button[type=submit] picks
    the header's search button instead and silently never logs in, so every
    lookup here is scoped to the login form. Submission goes through the
    form element (JS) rather than the button, which also avoids the fading
    cookie-banner iframe intercepting the click.
    """
    from selenium.webdriver.common.by import By

    form = _find_login_form(sb)

    def find_fields():
        def find(selector):
            if form is not None:
                return form.find_elements(By.CSS_SELECTOR, selector)
            return sb.find_elements(selector)

        email_field = None
        for selector in (
            "input[name='Login']",
            "input[type='email']",
            "input[name*='mail' i]",
            "input[name*='login' i]",
            "input[type='text']",
        ):
            elements = find(selector)
            if elements:
                email_field = elements[0]
                break

        password_field = None
        for selector in ("input[name='Password']", "input[type='password']"):
            elements = find(selector)
            if elements:
                password_field = elements[0]
                break

        return email_field, password_field

    email_field, password_field = find_fields()
    if not email_field or not password_field:
        logging.error("Babelio: login form fields not found on the page")
        return False

    email_field.clear()
    email_field.send_keys(email)
    password_field.clear()
    password_field.send_keys(password)

    try:
        if form is not None:
            # form.submit() is deliberately used instead of clicking the
            # <button>: the click path sometimes navigates through
            # /captcha.php and makes ChromeDriver block for its full 120s
            # read timeout. The server accepts the POST without sub_btn.
            logging.info("Babelio: submitting login form with form.submit()")
            sb.driver.execute_script("arguments[0].submit();", form)
        else:
            submit = None
            for selector in ("*[name='sub_btn']", "button[type='submit']", "input[type='submit']"):
                elements = sb.find_elements(selector)
                if elements:
                    submit = elements[0]
                    break
            if submit is not None:
                logging.info("Babelio: submitting login form by clicking the submit button")
                sb.driver.execute_script("arguments[0].click();", submit)
            else:
                logging.info("Babelio: login form not found, using password field submit()")
                password_field.submit()
    except Exception as exc:  # noqa: BLE001
        # A page-load timeout can still leave the auth cookies in place, so do
        # not fail here - the caller checks for id_user and retries if needed.
        logging.warning(f"Babelio: login submit raised an error ({exc})")

    return True


def _login_with_selenium(email: str, password: str) -> Optional[Dict[str, str]]:
    from seleniumbase import SB

    logging.info("🔐 Babelio: starting Selenium login (solving security check)...")
    # The WAF challenge is flaky - the first page load is sometimes the
    # "drag to verify" captcha, sometimes the login form, sometimes a retry
    # of the whole flow is needed. Retry a few times before giving up.
    last_error = None
    for attempt in range(1, 4):
        try:
            with SB(uc=True, headless=True) as sb:
                # The WAF sometimes leaves a navigation hanging; bound it so one
                # attempt cannot occupy the sync for ChromeDriver's 120s default.
                try:
                    sb.driver.set_page_load_timeout(45)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    sb.uc_open_with_reconnect(f"{BASE_URL}/connection.php", 4)
                except Exception:
                    sb.open(f"{BASE_URL}/connection.php")
                sb.sleep(1)

                solved = _solve_slider_captcha(sb)
                if not solved:
                    # If we landed on /captcha.php, try reloading connection.php
                    # within the same session to get a fresh challenge without
                    # relaunching the whole browser.
                    if sb.get_current_url().endswith("/captcha.php") or "Vérification de sécurité" in sb.get_title():
                        try:
                            sb.open(f"{BASE_URL}/connection.php")
                            sb.sleep(1)
                            solved = _solve_slider_captcha(sb)
                        except Exception as exc:
                            logging.warning(f"Babelio: reload + slider exc: {exc}")
                    if not solved:
                        sb.sleep(1)
                        logging.warning(f"Babelio: slider captcha not solved (attempt {attempt})")
                        _log_page_state(sb, "after-slider-fail")
                        continue

                sb.sleep(1)
                # The slider can reappear after the first solve - clear it again.
                _solve_slider_captcha(sb)
                _dismiss_consent_if_present(sb)

                # The login form is injected after the challenge is accepted;
                # give it a moment instead of declaring "form missing" too early.
                for _ in range(20):
                    if sb.find_elements("input[name='Login']") or sb.find_elements("input[type='password']"):
                        break
                    sb.sleep(0.5)

                if not _fill_login_form(sb, email, password):
                    logging.warning(f"Babelio: login form not found (attempt {attempt})")
                    _log_page_state(sb, "form-missing")
                    continue

                # Wait for the POST /connection.php?r=1 response and the id_user
                # cookie it sets. A fixed 3s sleep was both too short on slow
                # responses and longer than needed on fast ones.
                cookies = {}
                for _ in range(20):
                    sb.sleep(0.5)
                    cookies = {c["name"]: c["value"] for c in sb.driver.get_cookies()}
                    if "id_user" in cookies:
                        break

                if "id_user" not in cookies:
                    # A slider challenge can appear right after submitting the form.
                    _solve_slider_captcha(sb)
                    logging.warning(
                        f"Babelio: login did not produce an authenticated session "
                        f"(no id_user cookie) - attempt {attempt} - check BABELIO_EMAIL/BABELIO_PASSWORD"
                    )
                    _log_page_state(sb, "no-id-user")
                    continue

                logging.info("✅ Babelio: login successful")
                return cookies
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            logging.warning(f"Babelio: Selenium login attempt {attempt} raised an error: {exc}")

    logging.error(f"Babelio: Selenium login failed after 3 attempts ({last_error})")
    return None

def _log_page_state(sb, label: str) -> None:
    """Log what is actually on the page, for debugging the flaky WAF/login."""
    try:
        logging.info(
            f"Babelio: page state [{label}] title={sb.get_title()!r} "
            f"url={sb.get_current_url()!r} slider={len(sb.find_elements('#slider-track')) > 0} "
            f"body={sb.get_text('body')[:160]!r}"
        )
    except Exception as exc:  # noqa: BLE001
        logging.debug(f"Babelio: could not capture page state [{label}]: {exc}")


def _get_authenticated_session(email: str, password: str) -> requests.Session:
    cached = _load_cached_cookies(email)
    if cached:
        session = _build_session(cached)
        try:
            resp = session.get(f"{BASE_URL}/mabibliotheque.php?pageN=1", timeout=20)
            resp.encoding = "iso-8859-1"
            if resp.status_code == 200 and _is_authenticated_page(resp.text):
                logging.info("Babelio: reusing cached session cookies")
                return session
        except Exception as exc:  # noqa: BLE001
            logging.debug(f"Babelio: cached session check failed ({exc})")
        logging.info("Babelio: cached session is stale or invalid, logging in again")

    # Cheap preflight before launching Chrome. When the WAF has rate-limited
    # this egress IP, TCP connects can hang until the browser/ChromeDriver
    # timeout (minutes); a 20s requests probe turns that into a fast, clear
    # "Babelio unreachable" error so the rest of the sync can continue.
    try:
        probe = requests.get(
            f"{BASE_URL}/connection.php",
            headers=_REQUEST_HEADERS,
            timeout=20,
            proxies=_requests_proxies(),
        )
        logging.debug(f"Babelio: preflight answered HTTP {probe.status_code}")
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Babelio is unreachable from this egress IP ({exc}); skipping Selenium login"
        ) from exc

    cookies = _login_with_selenium(email, password)
    if not cookies:
        raise RuntimeError(
            "Babelio login failed - could not pass the security check or authenticate. "
            "Check BABELIO_EMAIL/BABELIO_PASSWORD and the logs for details."
        )
    _save_cookies(cookies, email)
    return _build_session(cookies)


# ---------------------------------------------------------------------------
# HTML parsing
# ---------------------------------------------------------------------------

def _strip_tags(text: str) -> str:
    return html_module.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _parse_book_rows(html_text: str) -> List[Dict[str, Any]]:
    books = []
    rows = _ROW_SPLIT_RE.split(html_text)[1:]  # first chunk is page preamble, discard

    for row in rows:
        end = row.find("</tr>")
        if end != -1:
            row = row[:end]

        title_match = _TITLE_RE.search(row)
        if not title_match:
            continue
        raw_title = title_match.group(1)
        title = _strip_tags(raw_title)
        if not title:
            continue

        # Extract book id from the link inside the title h3
        link_match = re.search(r'<h3 class="lib-book-title"><a href="([^"]+)"', row)
        href = link_match.group(1) if link_match else None
        book_id_match = _BABELIO_BOOK_ID_RE.search(href) if href else None
        babelio_id = book_id_match.group(1) if book_id_match else None

        year_match = _YEAR_RE.search(row)
        year = int(year_match.group(1)) if year_match else None

        author_match = _AUTHOR_RE.search(row)
        author = _strip_tags(author_match.group(1)) if author_match else None

        editor_match = _EDITOR_RE.search(row)
        editor = _strip_tags(editor_match.group(1)) if editor_match else None

        books.append(
            {
                "title": title,
                "author": author,
                "year": year,
                "media_type": "book",
                "babelio_id": babelio_id,
                "babelio_url": f"{BASE_URL}{href}" if href.startswith("/") else href,
                "editor": editor,
            }
        )

    return books


# ---------------------------------------------------------------------------
# Provider entrypoint
# ---------------------------------------------------------------------------

@register_provider("babelio")
def fetch_babelio_list(list_id: str = "mabibliotheque",
                       settings: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """
    Fetch the authenticated Babelio account's library (mabibliotheque.php,
    paginated). `list_id` is accepted for interface consistency with other
    providers but ignored - Babelio has no concept of arbitrary shareable
    list URLs, only the logged-in account's own bookshelf.

    Args:
        list_id (str): Ignored; kept for provider interface consistency

    Returns:
        List[Dict[str, Any]]: Book items (title, author, year, media_type="book",
            babelio_id, babelio_url, editor)
    """
    if "@" in list_id and not list_id.startswith("mabibliotheque:"):
        list_id = f"mabibliotheque:{list_id.strip().lower()}"

    # A per-list Babelio list is tied to its own account. Never fall back to
    # the instance-wide BABELIO_EMAIL/PASSWORD for it: that is a different
    # person's bookshelf and would silently sync their books under this list.
    if list_id.startswith("mabibliotheque:") and not (
        settings and (settings.get("babelio_email") or "").strip() and settings.get("babelio_password")
    ):
        raise ValueError(
            f"Babelio list '{list_id}' has no account credentials; refusing to fall back "
            "to the instance-wide Babelio account"
        )

    email, password = get_babelio_credentials(settings)
    if not (email and password):
        raise ValueError(
            "Babelio needs an account: set the email/password on the list, "
            "or BABELIO_EMAIL/BABELIO_PASSWORD for the instance default"
        )

    logging.info("Fetching Babelio library (mabibliotheque.php)")
    session = _get_authenticated_session(email, password)

    books: List[Dict[str, Any]] = []
    seen_ids = set()
    max_pages = 200  # safety cap against an unexpected pagination loop

    # The default bookshelf view ("Tous") excludes Babelio's Wishlist tab
    # (s1=3), which is its own listing. We sync both: whether a book is on
    # the to-read shelf or the wishlist, it should be downloaded.
    sections = [
        ("library", f"{BASE_URL}/mabibliotheque.php?pageN={{page}}"),
        ("wishlist", f"{BASE_URL}/mabibliotheque.php?s1=3&pageN={{page}}"),
    ]

    try:
        for section_name, url_template in sections:
            page = 1
            while page <= max_pages:
                check_and_raise_if_cancelled()

                url = url_template.format(page=page)
                logging.info(f"Fetching Babelio {section_name} page {page}: {url}")
                try:
                    resp = session.get(url, timeout=20)
                    resp.encoding = "iso-8859-1"
                    resp.raise_for_status()
                except Exception as exc:  # noqa: BLE001
                    logging.error(f"Babelio: failed to fetch {section_name} page {page}: {exc}")
                    break

                if not _is_authenticated_page(resp.text):
                    logging.warning("Babelio: session appears to have expired mid-sync, stopping pagination")
                    break

                page_books = _parse_book_rows(resp.text)
                if not page_books:
                    logging.info(f"Babelio: no items on {section_name} page {page}, stopping pagination")
                    break

                new_count = 0
                for book in page_books:
                    key = book.get("babelio_id") or book["title"]
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)
                    books.append(book)
                    new_count += 1

                logging.info(
                    f"Babelio: {section_name} page {page} -> {len(page_books)} items ({new_count} new)"
                )

                if new_count == 0:
                    # Pagination looped back to already-seen items - stop.
                    break

                page += 1

        logging.info(f"Babelio library fetched successfully. Found {len(books)} books.")
        return books

    except SyncCancelledException:
        logging.warning(f"⚠️ Babelio list fetch cancelled by user - returning {len(books)} items fetched so far")
        raise

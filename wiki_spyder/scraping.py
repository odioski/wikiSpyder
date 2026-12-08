# Codename: Michelle
from collections import deque
from collections.abc import Callable
from time import monotonic, sleep
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from .app_state import USER_AGENT, global_state
from .results_view import count_search_terms

DEEP_PROBE_FOLLOWUP_LIMIT = 100

ResponseGetter = Callable[[str, int | tuple[int, int]], requests.Response | None]


def scrape_wikipedia_references(
    url: str,
    search_terms: list[str],
    get_response: ResponseGetter,
) -> list[str]:
    try:
        response = get_response(url, 30)
        if response is None:
            return ["Operation cancelled."]
        response.raise_for_status()
    except requests.RequestException as exc:
        return [f"Request error: {exc}"]

    try:
        soup = BeautifulSoup(response.content, "html.parser")
        references_section = soup.find("ol", class_="references") or soup.find(
            "div",
            class_="reflist reflist-columns references-column-width",
        )
        if references_section is None:
            global_state.found_links = []
            global_state.fixed_links = []
            global_state.matched_links = []
            global_state.link_term_counts.clear()
            return ["No references section found."]

        fixed_links: list[str] = []
        seen_links: set[str] = set()
        for tag in references_section.find_all("a", href=True):
            href = str(tag.get("href", "")).strip()
            if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
                continue
            if href.startswith("http://") or href.startswith("https://"):
                normalized = href
            elif href.startswith("//"):
                normalized = f"https:{href}"
            else:
                normalized = urljoin("https://en.wikipedia.org", href)
            normalized = urldefrag(normalized).url
            if normalized not in seen_links:
                seen_links.add(normalized)
                fixed_links.append(normalized)

        global_state.found_links = fixed_links
        global_state.fixed_links = fixed_links

        if not search_terms:
            global_state.matched_links = []
            global_state.link_term_counts.clear()
            return fixed_links

        link_counts = {
            link: count_search_terms(link, search_terms) for link in fixed_links
        }
        matched_links = [
            link for link, counts in link_counts.items() if any(counts.values())
        ]
        global_state.link_term_counts = {
            link: link_counts[link] for link in matched_links
        }
        global_state.matched_links = matched_links
        return matched_links if matched_links else ["No matching links found in references."]
    except Exception as exc:
        return [f"An error occurred: {exc}"]


def deep_probe_links(
    start_urls: list[str],
    get_response: ResponseGetter,
    should_stop: Callable[[], bool],
    progress_callback: Callable[[str], None] | None = None,
    request_delay: float = 1.0,
    page_callback: Callable[[str, str], bool | None] | None = None,
    *,
    ignore_robots: bool = False,
) -> list[str]:
    if not start_urls:
        return []

    starts_by_site: dict[str, list[str]] = {}
    queued: set[str] = set()
    for url in start_urls:
        normalized = _normalize_probe_url(url)
        if not normalized or normalized in queued:
            continue
        site = _site_key(normalized)
        starts_by_site.setdefault(site, []).append(normalized)
        queued.add(normalized)

    discovered: list[str] = []
    robots_cache: dict[str, RobotFileParser | None] = {}
    robots_allowed: dict[str, bool] = {}
    last_request_by_site: dict[str, float] = {}

    site_count = len(starts_by_site)
    for site_index, (root_site, site_starts) in enumerate(starts_by_site.items(), 1):
        if should_stop():
            break
        queue: deque[str] = deque(site_starts)
        site_targets = 0
        site_pages = 0
        followups_queued = 0
        followup_limit_reached = False
        if progress_callback:
            progress_callback(
                f"Deep Probe: starting site {site_index}/{site_count} — {root_site}"
            )

        while queue:
            if should_stop():
                break

            current_url = queue.popleft()
            normalized = _normalize_probe_url(current_url)
            if not normalized:
                continue
            if _site_key(normalized) != root_site:
                continue
            site_targets += 1
            if progress_callback and (
                site_targets == 1 or site_targets % 10 == 0
            ):
                progress_callback(
                    f"Deep Probe: site {site_index}/{site_count}, "
                    f"checking target {site_targets} — {normalized}"
                )
            if not ignore_robots and not _can_probe_url(
                normalized,
                get_response,
                should_stop,
                robots_cache,
                robots_allowed,
                last_request_by_site,
                request_delay,
            ):
                continue

            if not _wait_for_site_rate_limit(
                root_site, request_delay, last_request_by_site, should_stop
            ):
                break
            last_request_by_site[root_site] = monotonic()
            try:
                response = get_response(normalized, 20)
                if response is None:
                    break
                response.raise_for_status()
            except requests.RequestException:
                continue

            discovered.append(normalized)
            site_pages += 1

            content_type = response.headers.get("Content-Type", "")
            if content_type and "html" not in content_type.lower():
                continue

            try:
                soup = BeautifulSoup(response.content, "html.parser")
            except Exception:
                continue

            keyword_hit = True
            if page_callback is not None:
                page_text = soup.get_text(" ", strip=True)
                page_text += " " + " ".join(
                    str(tag.get(name, ""))
                    for tag in soup.find_all(True)
                    for name in ("alt", "title", "aria-label")
                    if tag.get(name)
                )
                keyword_hit = bool(page_callback(normalized, page_text))

            if not keyword_hit or followup_limit_reached:
                continue

            page_url = response.url or normalized
            for tag in soup.find_all("a", href=True):
                next_url = _normalize_probe_url(str(tag.get("href", "")), page_url)
                if not next_url or _site_key(next_url) != root_site:
                    continue
                if next_url in queued:
                    continue
                if followups_queued >= DEEP_PROBE_FOLLOWUP_LIMIT:
                    followup_limit_reached = True
                    if progress_callback:
                        progress_callback(
                            f"Deep Probe: reached the limit of "
                            f"{DEEP_PROBE_FOLLOWUP_LIMIT} additional targets for {root_site}."
                        )
                    break
                queue.append(next_url)
                queued.add(next_url)
                followups_queued += 1

        if progress_callback and not should_stop():
            progress_callback(
                f"Deep Probe: finished site {site_index}/{site_count} — "
                f"{site_pages} pages crawled"
            )

    if progress_callback:
        if should_stop():
            progress_callback(f"Deep Probe stopped after {len(discovered)} pages.")
        else:
            progress_callback(
                "Deep Probe crawl complete: "
                f"{len(discovered)} pages crawled across "
                f"{site_count} sites."
            )
    return discovered


def _normalize_probe_url(href: str, base_url: str | None = None) -> str | None:
    candidate = href.strip()
    if not candidate or candidate.startswith("#"):
        return None
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    elif base_url is not None:
        candidate = urljoin(base_url, candidate)

    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None

    return parsed._replace(fragment="").geturl()


def _site_key(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc.lower()


def _can_probe_url(
    url: str,
    get_response: ResponseGetter,
    should_stop: Callable[[], bool],
    robots_cache: dict[str, RobotFileParser | None],
    robots_allowed: dict[str, bool],
    last_request_by_site: dict[str, float],
    request_delay: float,
) -> bool:
    parsed = urlparse(url)
    site = _site_key(url)
    if site in robots_cache:
        parser = robots_cache[site]
        return robots_allowed.get(site, False) and (
            parser is None or parser.can_fetch(USER_AGENT, url)
        )

    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    parser: RobotFileParser | None = None
    allowed = False
    try:
        if not _wait_for_site_rate_limit(
            site, request_delay, last_request_by_site, should_stop
        ):
            robots_cache[site] = None
            robots_allowed[site] = False
            return False
        response = get_response(robots_url, (5, 10))
        if response is None:
            robots_cache[site] = None
            robots_allowed[site] = False
            return False
        last_request_by_site[site] = monotonic()
        if response.ok:
            parser = RobotFileParser()
            parser.set_url(robots_url)
            parser.parse(response.text.splitlines())
            allowed = True
        elif response.status_code == 404:
            # RFC 9309 treats a missing robots.txt as unavailable, so access is allowed.
            allowed = True
    except requests.RequestException:
        parser = None
        allowed = False

    robots_cache[site] = parser
    robots_allowed[site] = allowed
    if should_stop():
        return False
    return allowed and (parser is None or parser.can_fetch(USER_AGENT, url))


def _wait_for_site_rate_limit(
    site: str,
    request_delay: float,
    last_request_by_site: dict[str, float],
    should_stop: Callable[[], bool],
) -> bool:
    last_request = last_request_by_site.get(site)
    if last_request is None or request_delay <= 0:
        return not should_stop()

    remaining = request_delay - (monotonic() - last_request)
    while remaining > 0:
        if should_stop():
            return False
        sleep(min(remaining, 0.1))
        remaining = request_delay - (monotonic() - last_request)
    return not should_stop()

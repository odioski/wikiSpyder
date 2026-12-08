# Codename: Michelle
"""Formatting and counting helpers for links, tallies, and probe output."""

import html
import re
from collections.abc import Mapping, Sequence


def format_links(links: Sequence[str]) -> str:
    if not links:
        return "No links found."

    columns = [[], [], []]
    column_size = (len(links) + 2) // 3
    for index, link in enumerate(links):
        safe_url = html.escape(link, quote=True)
        content = (
            f'<a href="{safe_url}">{html.escape(link)}</a>'
            if link.startswith(("http://", "https://"))
            else html.escape(link)
        )
        column_index = min(index // column_size, 2)
        columns[column_index].append(f"{index + 1}. {content}")
    cells = "".join(
        "<td width='33%' valign='top'>" + "<br/><br/>".join(items) + "</td>"
        for items in columns
    )
    return (
        "<h2>Links Found</h2><h4>Click a link to visit it.</h4>"
        f"<table width='100%'><tr>{cells}</tr></table>"
    )


def count_search_terms(page_text: str, search_terms: Sequence[str]) -> dict[str, int]:
    return {
        term: len(re.findall(re.escape(term), page_text, flags=re.IGNORECASE))
        for term in search_terms
    }


def search_term_hits_count(term_totals: Mapping[str, int]) -> int:
    return sum(term_totals.values())


def format_tally_events(events: Sequence[str]) -> str:
    if not events:
        return ""
    rows = "".join(f"<li>{html.escape(event)}</li>" for event in events[-5:])
    return "<h3>Actions</h3><ul>" + rows + "</ul>"


def format_term_totals(
    search_terms: Sequence[str], term_totals: Mapping[str, int]
) -> str:
    if not search_terms:
        return "<p>Search terms = none</p>"
    rows = "".join(
        f"<li>{html.escape(term)} = {term_totals.get(term, 0)}</li>"
        for term in search_terms
    )
    return "<h3>Terms</h3><ul>" + rows + "</ul>"


def format_link_term_counts(
    search_terms: Sequence[str],
    link_term_counts: Mapping[str, Mapping[str, int]],
) -> str:
    if not search_terms or not link_term_counts:
        return ""

    rows = []
    for url, counts in link_term_counts.items():
        if not sum(counts.values()):
            continue
        terms = ", ".join(
            f"{html.escape(term)}: {count}"
            for term, count in counts.items()
            if count
        )
        safe_url = html.escape(url, quote=True)
        rows.append(
            f'<li><a href="{safe_url}">{html.escape(url)}</a><br/>{terms}</li>'
        )

    if not rows:
        return "<h3>Links</h3><p>No search terms found on probed pages.</p>"
    return "<h3>Links</h3><ol>" + "".join(rows) + "</ol>"


def format_operation_output(messages: Sequence[str]) -> str:
    if not messages:
        return ""
    rows = "".join(f"<li>{html.escape(message)}</li>" for message in messages)
    return "<h2>Operation Progress</h2><ul>" + rows + "</ul>"


def format_tally(
    *,
    session_id: str,
    saved_session_count: int,
    found_link_count: int,
    matched_count: int,
    search_term_hits: int,
    tally_filename: str,
    tally_events: str,
    term_totals: str,
    link_term_counts: str,
    image_url_count: int,
    saved_image_count: int,
) -> str:
    metrics = (
        ("Research Session", html.escape(session_id[:8])),
        ("Saved Sessions", str(saved_session_count)),
        ("Found Links", str(found_link_count)),
        ("Matched Links/Pages", str(matched_count)),
        ("Search Term Hits", str(search_term_hits)),
        ("Images Found", str(image_url_count)),
        ("Images Saved", str(saved_image_count)),
        ("Tally File", html.escape(tally_filename)),
    )
    cells = [
        "<td width='33%' valign='top'><b>"
        f"{label}</b><br/>{value}</td>"
        for label, value in metrics
    ]
    rows = "".join(
        "<tr>" + "".join(cells[index:index + 3]) + "</tr>"
        for index in range(0, len(cells), 3)
    )
    return (
        "<h2>Session Summary</h2>"
        f"<table width='100%'>{rows}</table>"
        f"{tally_events}{term_totals}{link_term_counts}"
    )

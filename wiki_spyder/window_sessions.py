"""Session menus, preferences, and persistence for the main window."""

import csv
import os
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QLabel,
    QMessageBox,
    QMenu,
    QDoubleSpinBox,
)

from . import app_state
from .app_state import global_state
from .scraping import DEEP_PROBE_FOLLOWUP_LIMIT
from .results_view import (
    count_search_terms,
    format_link_term_counts,
    format_links,
    format_tally,
    format_tally_events,
    format_term_totals,
    search_term_hits_count,
)


class MainWindowSessionMixin:
    # Create the File, Sessions, Options, and Help menus.
    def _build_menu_bar(self) -> None:
        """Create the File, Sessions, Options, and Help menus."""
        self.menu_bar = self.ui.menuBar
        self.menu_bar.setNativeMenuBar(False)
        self.file_menu = self.menu_bar.addMenu("&File")
        self._add_menu_action(
            self.file_menu, "New Session", self.start_new_session, "Ctrl+N"
        )
        self._add_menu_action(
            self.file_menu, "Save Session Now", self.save_session_now, "Ctrl+S"
        )
        self._add_menu_action(
            self.file_menu, "Export Current Session…", self.export_current_session
        )
        self.file_menu.addSeparator()
        self._add_menu_action(self.file_menu, "Exit", self.close, "Ctrl+Q")

        self.sessions_menu = self.menu_bar.addMenu("&Sessions")
        self._add_menu_action(
            self.sessions_menu, "Open Latest Session", self.open_latest_session
        )
        self.open_session_menu = self.sessions_menu.addMenu("Open Saved Session")
        self.open_session_menu.aboutToShow.connect(self._populate_saved_sessions_menu)

        self.options_menu = self.menu_bar.addMenu("&Options")
        self._add_menu_action(
            self.options_menu,
            "Deep Probe Settings…",
            self._show_deep_probe_settings,
        )
        self.options_menu.addSeparator()
        self.restore_session_action = QAction(
            "Restore Latest Session on Startup", self
        )
        self.restore_session_action.setCheckable(True)
        self.restore_session_action.setChecked(self._restore_latest_on_start)
        self.restore_session_action.toggled.connect(self._set_restore_latest_on_start)
        self.options_menu.addAction(self.restore_session_action)

        help_menu = self.menu_bar.addMenu("&Help")
        self._add_menu_action(help_menu, "About wikiSpyder", self.show_about)
        self.menu_bar.setGeometry(0, 0, self.width(), 28)

    # Create a menu action, connect its callback, and return it.
    def _add_menu_action(
        self,
        menu: QMenu,
        text: str,
        callback: Callable[..., Any],
        shortcut: str | None = None,
    ) -> QAction:
        """Create, connect, and add one action to a menu."""
        action = QAction(text, self)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(callback)
        menu.addAction(action)
        return action

    # Clear discovered data and optionally reset the current tally.
    def _clear_runtime_state(self) -> None:
        """Clear discovered data and reset session tally information."""
        global_state.found_links.clear()
        global_state.fixed_links.clear()
        global_state.matched_links.clear()
        global_state.image_urls.clear()
        global_state.images.clear()
        global_state.link_term_counts.clear()
        global_state.tally_events.clear()
        global_state.tally_wikipedia_url = ""
        global_state.tally_search_terms.clear()
        self._save_tally_file()

    # Copy the current form query into the fields persisted with the tally.
    def _sync_tally_query(self) -> None:
        """Update tally metadata from the currently selected subject and search terms."""
        global_state.tally_wikipedia_url = global_state.wikipedia_url
        global_state.tally_search_terms = list(global_state.search_terms)

    # Append a session event and persist the updated archive.
    def _record_tally_event(self, event: str) -> None:
        """Append a user-visible session event and save the updated archive."""
        with self._state_lock:
            global_state.tally_events.append(event)
            self._save_tally_file()

    # Persist a consistent snapshot of the active session.
    def _save_tally_file(self) -> bool:
        """Persist a consistent snapshot of the active session; report save failure."""
        with self._state_lock:
            snapshot = {
                "started_at": self._session_started_at,
                "subject": global_state.tally_wikipedia_url,
                "search_terms": list(global_state.tally_search_terms),
                "found_links": list(global_state.found_links),
                "fixed_links": list(global_state.fixed_links),
                "matched_links": list(global_state.matched_links),
                "image_urls": list(global_state.image_urls),
                "link_term_counts": {
                    url: dict(counts)
                    for url, counts in global_state.link_term_counts.items()
                },
                "events": list(global_state.tally_events),
                "links_output": self._links_output,
                "tally_output": self._tally_output,
            }

            try:
                self._session_store.save(self._session_id, snapshot)
            except (OSError, csv.Error) as exc:
                return False
        return True

    # Restore the latest saved session when startup restoration is enabled.
    def _load_tally_file(self) -> None:
        """Restore the latest saved session when the startup preference is enabled."""
        if not self._restore_latest_on_start:
            return
        latest = self._session_store.latest()
        if latest is None:
            return

        session_id, _session = latest
        self.open_saved_session(session_id, warn_if_busy=False)

    # Load a saved session into application state and refresh the results UI.
    def _restore_saved_session(self, session_id: str) -> None:
        """Load a session snapshot into global state and refresh the results UI."""
        session = self._session_store.sessions.get(session_id)
        if session is None:
            return
        self._session_id = session_id
        self.show_results()
        self._session_started_at = session.get("started_at") or self._session_started_at
        global_state.tally_wikipedia_url = session.get("subject", "")
        global_state.wikipedia_url = global_state.tally_wikipedia_url
        global_state.tally_search_terms = list(session.get("search_terms", []))
        global_state.search_terms = list(global_state.tally_search_terms)
        global_state.found_links = list(session.get("found_links", []))
        global_state.fixed_links = list(session.get("fixed_links", []))
        global_state.matched_links = list(session.get("matched_links", []))
        global_state.image_urls = list(session.get("image_urls", []))
        global_state.images.clear()
        self._operation_output.clear()
        global_state.link_term_counts = {
            url: dict(counts)
            for url, counts in session.get("link_term_counts", {}).items()
        }
        global_state.tally_events = list(session.get("events", []))
        self.ui.subject_url.setText(global_state.wikipedia_url)
        self.ui.lineEdit_2.setText(", ".join(global_state.search_terms))
        self._links_output = session.get("links_output", "") or format_links(
            global_state.fixed_links or global_state.found_links
        )
        self._tally_output = session.get("tally_output", "") or self.tally_links()
        self.ui.label_4.setText(self._links_output)
        self.ui.label_5.setText(self._tally_output)

    # Rebuild the saved-session submenu from the session archive.
    def _populate_saved_sessions_menu(self) -> None:
        """Rebuild the saved-session submenu from the session archive."""
        self.open_session_menu.clear()
        sessions = sorted(
            self._session_store.sessions.items(),
            key=lambda item: item[1].get("started_at", ""),
            reverse=True,
        )
        for session_id, session in sessions:
            timestamp = session.get("started_at", "")
            timestamp_label = timestamp.replace("T", " ")[:19] or "Unknown date"
            subject = session.get("subject") or "Untitled session"
            if len(subject) > 48:
                subject = subject[:45] + "…"
            label = f"{timestamp_label} · {subject} · {session_id[:8]}"
            self._add_menu_action(
                self.open_session_menu,
                label,
                lambda checked=False, saved_id=session_id: self.open_saved_session(
                    saved_id
                ),
            )
        if not sessions:
            action = QAction("No saved sessions", self)
            action.setEnabled(False)
            self.open_session_menu.addAction(action)

    # Open the most recent saved session, or report that none exist.
    def open_latest_session(self) -> None:
        """Open the most recently saved session, or explain that none exist."""
        latest = self._session_store.latest()
        if latest is None:
            QMessageBox.information(self, "Saved Sessions", "No saved sessions yet.")
            return
        self.open_saved_session(latest[0])

    # Save the current session when needed, then restore the selected session.
    def open_saved_session(
        self, session_id: str, warn_if_busy: bool = True
    ) -> None:
        """Save the current session if needed, then restore the selected session."""
        if self._operation_active:
            if warn_if_busy:
                QMessageBox.information(
                    self,
                    "Operation in Progress",
                    "Stop the current operation before opening another session.",
                )
            return
        if session_id not in self._session_store.sessions:
            return
        if self._session_id in self._session_store.sessions:
            self._sync_tally_query()
            self._save_tally_file()
        if session_id != self._session_id:
            self.cleanup_images()
        self._restore_saved_session(session_id)

    # Prepare a fresh session and clear previous outputs and cached images.
    def start_new_session(self) -> None:
        """Prepare a fresh session and clear previous outputs and downloaded images."""
        if self._operation_active:
            return
        self.show_results()
        self._clear_operation_output()
        self.cleanup_images()
        self._begin_new_session("New Session")

    # Initialize a new session and record its starting event.
    def _begin_new_session(self, event: str) -> None:
        """Initialize session identifiers, outputs, state, and its first event."""
        self._session_id = uuid4().hex
        self._session_started_at = datetime.now(timezone.utc).isoformat(
            timespec="microseconds"
        )
        self._links_output = ""
        self._tally_output = ""
        self._operation_output.clear()
        self._clear_runtime_state()
        self._sync_tally_query()
        self._links_output = "Search results will appear here."
        self._tally_output = "Session ready. Choose Launch to find references."
        self.ui.label_4.setText(self._links_output)
        self.ui.label_5.setText(self._tally_output)
        self._record_tally_event(event)

    # Save the active session and report whether saving succeeded.
    def save_session_now(self) -> None:
        """Save the current session and report the result to the user."""
        self._sync_tally_query()
        if self._save_tally_file():
            QMessageBox.information(self, "Session Saved", "Saved to the session archive.")
        else:
            QMessageBox.warning(self, "Save Failed", "The session could not be saved.")

    # Export the active session to a CSV file selected by the user.
    def export_current_session(self) -> None:
        """Export the active saved session to a user-selected CSV file."""
        self._sync_tally_query()
        if not self._save_tally_file():
            QMessageBox.warning(self, "Save Failed", "The session could not be saved.")
            return
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Current Session",
            "wikiSpyder-session.csv",
            "CSV Files (*.csv);;All Files (*)",
        )
        if not file_path:
            return
        if os.path.abspath(file_path) == os.path.abspath(app_state.TALLY_FILE):
            QMessageBox.warning(
                self,
                "Choose Another File",
                "Choose a separate file so the full session archive is preserved.",
            )
            return
        try:
            self._session_store.export_session(self._session_id, file_path)
        except (OSError, KeyError, csv.Error) as exc:
            QMessageBox.critical(self, "Export Failed", str(exc))
            return
        QMessageBox.information(self, "Session Exported", f"Saved to {file_path}")

    # Save the startup-restore preference and open the latest session if enabled.
    def _set_restore_latest_on_start(self, enabled: bool) -> None:
        """Persist the startup-restore preference and open the latest session if enabled."""
        self._restore_latest_on_start = enabled
        self._settings.setValue("restore_latest_session", enabled)
        if enabled:
            self.open_latest_session()

    # Display and save Deep Probe preferences.
    def _show_deep_probe_settings(self) -> None:
        """Show and persist Deep Probe preferences."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Deep Probe Settings")
        form = QFormLayout(dialog)

        request_delay = QDoubleSpinBox(dialog)
        request_delay.setRange(0.5, 30.0)
        request_delay.setSingleStep(0.5)
        request_delay.setDecimals(1)
        request_delay.setSuffix(" seconds between requests")
        request_delay.setValue(self._deep_probe_request_delay)
        request_delay.setToolTip(
            "Minimum time between requests to the same website, including robots.txt."
        )

        form.addRow("Request spacing", request_delay)
        ignore_robots = QCheckBox("Ignore robots.txt", dialog)
        ignore_robots.setChecked(self._deep_probe_ignore_robots)
        form.addRow(ignore_robots)

        scope_note = QLabel(dialog)
        scope_note.setWordWrap(True)

        def update_scope(ignore_enabled: bool) -> None:
            if ignore_enabled:
                scope_note.setText(
                    "If ignore robots.txt is checked, Deep Probe can visit pages "
                    "that the website disallows in robots.txt. It starts with "
                    "matching references when you enter search terms, or with "
                    "all references when you leave the field blank. It follows "
                    "links within each website, expanding only from pages with "
                    "keyword hits when search terms are present. The configured "
                    f"request spacing and the limit of {DEEP_PROBE_FOLLOWUP_LIMIT} "
                    "additional targets per website still apply."
                )
                return

            scope_note.setText(
                "With search terms, Deep Probe starts from matching references "
                "and follows same-site links from pages with keyword hits. "
                "With no search terms, it starts from all references and follows "
                "same-site links from each scanned page. "
                f"It checks up to {DEEP_PROBE_FOLLOWUP_LIMIT} additional targets per website. "
                "Pages disallowed by that host's robots.txt are skipped."
            )

        ignore_robots.toggled.connect(update_scope)
        update_scope(ignore_robots.isChecked())
        form.addRow("Scope", scope_note)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._deep_probe_request_delay = request_delay.value()
        self._settings.setValue(
            "deep_probe_request_delay", self._deep_probe_request_delay
        )
        self._deep_probe_ignore_robots = ignore_robots.isChecked()
        self._settings.setValue(
            "deep_probe_ignore_robots", self._deep_probe_ignore_robots
        )

    # Build the session summary from stored counts, events, and image totals.
    def tally_links(self) -> str:
        """Build the current session summary from stored counts and events."""
        term_totals = {
            term: sum(
                counts.get(term, 0)
                for counts in global_state.link_term_counts.values()
            )
            for term in global_state.search_terms
        }
        return format_tally(
            session_id=self._session_id,
            saved_session_count=len(self._session_store.sessions),
            found_link_count=len(global_state.found_links),
            matched_count=len(global_state.matched_links),
            search_term_hits=search_term_hits_count(term_totals),
            tally_filename=os.path.basename(app_state.TALLY_FILE),
            tally_events=format_tally_events(global_state.tally_events),
            term_totals=format_term_totals(
                global_state.search_terms, term_totals
            ),
            link_term_counts=format_link_term_counts(
                global_state.search_terms, global_state.link_term_counts
            ),
            image_url_count=len(global_state.image_urls),
            saved_image_count=len(global_state.images),
        )

    # Count search terms for a page and update the session tally and matches.
    def _record_link_term_counts(self, url: str, page_text: str) -> bool:
        """Count terms in a page and return whether it matched the crawl terms."""
        if not global_state.search_terms:
            return False

        with self._state_lock:
            counts = count_search_terms(page_text, global_state.search_terms)
            global_state.link_term_counts[url] = counts

            if sum(counts.values()) and url not in global_state.matched_links:
                global_state.matched_links.append(url)
            return sum(counts.values()) > 0

# Codename: Michelle
import asyncio
import html
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from threading import Event, RLock
from typing import Callable
from uuid import uuid4
import requests
from PyQt6.QtCore import QSettings, Qt, QTimer
from PyQt6.QtGui import QCloseEvent, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QMessageBox,
)
from wiki_spyder import app_state
from wiki_spyder.app_state import (
    APP_NAME,
    APP_DISPLAY_NAME,
    ICON_FILE,
    USER_AGENT,
    global_state,
    normalize_subject_url,
)
from wiki_spyder.image_probe import ImageProbe
from wiki_spyder.newwindow import Ui_Dialog
from wiki_spyder.scraping import deep_probe_links, scrape_wikipedia_references
from wiki_spyder.results_view import (
    count_search_terms,
    format_operation_output,
    format_links,
)
from wiki_spyder.session_store import TallyStore
from wiki_spyder.window_layout import MainWindowLayoutMixin
from wiki_spyder.window_sessions import MainWindowSessionMixin
from wiki_spyder.worker import OperationWorker


class MainWindow(MainWindowSessionMixin, MainWindowLayoutMixin, QDialog):

    # Initialize the window state, UI, menus, saved session, and signal wiring.
    def __init__(self) -> None:
        """Initialize the window, its runtime state, and saved-session UI."""
        super().__init__()
        app_state.configure_user_paths()
        # Generated Qt controls used by the window.
        self.ui = Ui_Dialog()
        self.ui.setupUi(self)
        self._initialize_layout_state()
        self._stop_event = Event()  # Thread-safe stop signal for the worker thread.
        self._state_lock = RLock()  # Protects shared session and output state.
        self._operation_active = False  # Guards against overlapping operations.
        self._kill_event: asyncio.Event | None = None  # Async stop signal for probes.
        self._async_loop: asyncio.AbstractEventLoop | None = None  # Active probe loop.
        self._worker: OperationWorker | None = None  # Current background operation.
        self._operation_output: list[str] = []  # Recent progress messages for display.
        self._links_output = ""  # Current rendered references output.
        self._tally_output = ""  # Current rendered session tally output.
        self._progress_value = 0  # Animated progress-bar position.
        self._progress_direction = 1  # Direction of progress-bar animation.
        self._progress_timer = QTimer(self)  # Drives the indeterminate progress bar.
        self._progress_timer.setInterval(18)
        self._progress_timer.timeout.connect(self._animate_progress_bar)
        self._network_executor = ThreadPoolExecutor(max_workers=12)  # Cancellable HTTP calls.
        self._session_store = TallyStore(app_state.TALLY_FILE)  # Persisted session archive.
        self._settings = QSettings("Omar Daniels", "wikiSpyder")  # User preferences.
        self._restore_latest_on_start = self._settings.value(  # Startup restore preference.
            "restore_latest_session", True, type=bool
        )
        self._deep_probe_request_delay = self._settings.value(  # Delay between host requests.
            "deep_probe_request_delay", 1.0, type=float
        )
        self._deep_probe_ignore_robots = self._settings.value(
            "deep_probe_ignore_robots", False, type=bool
        )
        self._session_id = uuid4().hex  # Identifier for the active saved session.
        self._session_started_at = datetime.now(timezone.utc).isoformat(  # Session timestamp.
            timespec="microseconds"
        )
        self._configure_ui()
        self._build_menu_bar()
        self._load_tally_file()
        self._connect_signals()

    # Connect UI controls to their corresponding event handlers.
    def _connect_signals(self) -> None:
        """Connect form and toolbar controls to their window handlers."""
        self.ui.subject_url.textChanged.connect(self.disco_subject)
        self.ui.subject_url.returnPressed.connect(self.spyder_1st_run)
        self.ui.lineEdit_2.textChanged.connect(self.disco_terms)
        self.ui.lineEdit_2.returnPressed.connect(self.spyder_1st_run)
        self.ui.pushButton.clicked.connect(self.spyder_1st_run)
        self.ui.pushButton_2.clicked.connect(self.deep_probe_view)
        self.ui.pushButton_3.clicked.connect(self.view_images)
        self.refresh_button.clicked.connect(self.refresh_codebase)  # Layout mixin's reload control.
        # The layout mixin provides the stop control.
        self.stop_button.clicked.connect(self.stop_current_operation)

    # Update operation controls and the progress indicator.
    def _set_operation_active(self, active: bool) -> None:
        """Update controls and progress animation for an operation's lifecycle."""
        self._operation_active = active
        self.stop_button.setEnabled(active)
        self.refresh_button.setEnabled(not active)
        self.progress_bar.setVisible(active)  # Progress widget provided by the layout mixin.
        if active:
            self._start_progress_bar()
        else:
            self._stop_progress_bar()

    # Start a background operation and connect its result signals.
    def _start_worker(
        self,
        operation: Callable[[], tuple[str | None, str | None, bool]],
        status: str,
    ) -> None:
        """Start an operation worker and connect its result signals."""
        if self._operation_active:
            return
        self._stop_event.clear()
        self._set_operation_active(True)
        self._set_tally_output(html.escape(status))
        worker = OperationWorker(operation, self)
        self._worker = worker
        worker.links_changed.connect(self._set_links_output)
        worker.output_changed.connect(self._set_tally_output)
        worker.progress_changed.connect(self._show_tally_progress)
        worker.failed.connect(self._worker_failed)
        worker.operation_finished.connect(self._worker_finished)
        worker.operation_finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        worker.start()

    # Display a worker error, clear its state, and save the session.
    def _worker_failed(self, message: str) -> None:
        """Display a worker error, clear its reference, and persist the session."""
        self._set_tally_output(f"An error occurred: {html.escape(message)}")
        self._worker = None
        self._set_operation_active(False)
        self._save_tally_file()

    # Finalize the worker and optionally display discovered images.
    def _worker_finished(self, stopped: bool, show_viewer: bool) -> None:
        """Finalize worker state and optionally show the discovered image gallery."""
        self._worker = None
        self._set_operation_active(False)
        self._save_tally_file()
        if show_viewer and not stopped:
            self.show_image_gallery(global_state.images)

    # Update and persist the rendered links panel.
    def _set_links_output(self, content: str) -> None:
        """Update and persist the rendered links panel."""
        self._links_output = content
        self.ui.label_4.setText(content)
        self._save_tally_file()

    # Update and persist the rendered tally panel.
    def _set_tally_output(self, content: str) -> None:
        """Update and persist the rendered tally panel."""
        self._show_tally_progress(content)
        self._save_tally_file()

    def _show_tally_progress(self, content: str) -> None:
        """Display progress without rewriting the session archive."""
        self._tally_output = content
        self.ui.label_5.setText(content)

    # Display the application name and a short description.
    def show_about(self) -> None:
        """Display the application name and purpose."""
        QMessageBox.about(
            self,
            "About wikiSpyder",
            f"<h3>{html.escape(APP_DISPLAY_NAME)}</h3>"
            "Research Wikipedia references, search linked pages, and discover images.",
        )

    # Restart the application using the currently running Python executable.
    def refresh_codebase(self) -> None:
        """Restart the application using the currently running Python executable."""
        if self._operation_active:
            return
        self.cleanup_images()
        self._set_tally_output("Reloading wikiSpyder from the current codebase...")
        QApplication.processEvents()
        os.execv(sys.executable, [sys.executable, *sys.argv])

    # Request cancellation of the current background operation.
    def stop_current_operation(self) -> None:
        """Request cancellation of the current background operation."""
        self.kill_current_operation()

    # Signal active synchronous and asynchronous work to stop.
    def kill_current_operation(self, record_event: bool = True) -> None:
        """Signal synchronous and asynchronous work to stop and update the UI."""
        self._stop_event.set()
        if self._kill_event is not None:
            if self._async_loop is not None:
                self._async_loop.call_soon_threadsafe(self._kill_event.set)
            else:
                self._kill_event.set()
        self.stop_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        if record_event:
            self._record_tally_event("Stop")
        self._set_tally_output("Killing current operation...")
        QApplication.processEvents()

    # Store the cancellation event used by the active asynchronous probe.
    def _set_kill_event(self, kill_event: asyncio.Event | None) -> None:
        """Provide the active async probe's cancellation event."""
        self._kill_event = kill_event

    # Fetch a URL in a worker thread while remaining responsive to stop requests.
    def _get_with_responsive_stop(
        self, url: str, timeout: int | tuple[int, int]
    ) -> requests.Response | None:
        """Fetch a URL in the executor while checking for a stop request."""
        future = self._network_executor.submit(
            requests.get,
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
        while True:
            try:
                return future.result(timeout=0.05)
            except FutureTimeoutError:
                if self._stop_event.is_set():
                    future.cancel()
                    return None

    # Run a coroutine while forwarding cancellation and cleaning up its event loop.
    def _run_async_with_responsive_stop(self, coro) -> None:
        """Run a coroutine while forwarding stop requests and cleaning up its loop."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._async_loop = loop
        task = loop.create_task(coro)
        try:
            while not task.done():
                loop.run_until_complete(asyncio.sleep(0.05))
                if (
                    self._stop_event.is_set() and self._kill_event is not None
                ):
                    self._kill_event.set()
            loop.run_until_complete(task)
        finally:
            pending = [
                pending_task
                for pending_task in asyncio.all_tasks(loop)
                if not pending_task.done()
            ]
            for pending_task in pending:
                pending_task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.run_until_complete(loop.shutdown_asyncgens())
            if self._async_loop is loop:
                self._async_loop = None
            asyncio.set_event_loop(None)
            loop.close()

    # Normalize the subject URL entered in the form.
    def disco_subject(self, text: str) -> None:
        """Normalize the entered subject URL and prompt when it is empty."""
        global_state.wikipedia_url = normalize_subject_url(text)
        if not global_state.wikipedia_url:
            self._set_links_output("Please fill in the form...")

    # Split the search field into whitespace- or comma-separated terms.
    def disco_terms(self, text: str) -> None:
        """Split the search field into normalized whitespace- or comma-separated terms."""
        terms = [term for term in re.split(r"[\s,]+", text.strip()) if term]
        global_state.search_terms = []
        seen_terms: set[str] = set()
        for term in terms:
            key = term.casefold()
            if key not in seen_terms:
                seen_terms.add(key)
                global_state.search_terms.append(term)

    # Start a new reference-scraping session for the entered subject.
    def spyder_1st_run(self) -> None:
        """Start a new reference-scraping session for the entered subject."""
        if self._operation_active:
            return
        self._begin_new_session("Launch")
        if not global_state.wikipedia_url:
            self._set_links_output("No subject URL found...")
            return
        self._set_links_output("Launching spider...")
        self._start_worker(
            lambda: self._run_reference_operation(
                global_state.wikipedia_url,
                global_state.search_terms,
                cancelled_links_text="Spider stopped by user.",
            ),
            "Finding reference links...",
        )

    # Scrape and format the subject's references unless the operation is cancelled.
    def _run_reference_operation(
        self,
        subject_url: str,
        search_terms: list[str],
        cancelled_links_text: str,
    ) -> tuple[str | None, str | None, bool]:
        """Scrape references and format results unless the operation was cancelled."""
        result = scrape_wikipedia_references(
            subject_url,
            search_terms,
            self._get_with_responsive_stop,
        )
        if self._stop_event.is_set():
            return (
                cancelled_links_text,
                "Operation cancelled.",
                False,
            )
        return format_links(result), self.tally_links(), False

    # Probe URLs for images and return the collected image records.
    def _find_images_core(self, urls: list[str]) -> list[tuple[str, str]]:
        """Run image discovery for URLs and return the collected image records."""
        self._kill_event = None
        global_state.image_urls.clear()
        if not urls:
            return []
        probe = ImageProbe(
            self._state_lock,
            self._stop_event,
            self._set_kill_event,
            self._append_operation_output,
        )
        self._run_async_with_responsive_stop(probe.find_images_async(urls))
        return global_state.images

    # Run image discovery and return the formatted progress and tally output.
    def _run_image_operation(
        self, urls: list[str]
    ) -> tuple[str | None, str | None, bool]:
        """Probe URLs for images and format progress and tally output."""
        self._find_images_core(urls)
        if self._stop_event.is_set():
            return (
                None,
                self._format_operation_output() + "Image search stopped by user.",
                False,
            )
        return None, self._format_operation_output() + self.tally_links(), True

    # Keep recent download messages and send their formatted output to the worker.
    def _append_operation_output(self, message: str) -> None:
        """Append a bounded progress message and send updated output to the worker."""
        with self._state_lock:
            self._operation_output.append(message)
            self._operation_output = self._operation_output[-24:]
            output_html = format_operation_output(self._operation_output)
        worker = self._worker
        if worker is not None:
            worker.progress_changed.emit(output_html)

    # Format the current operation's progress messages.
    def _format_operation_output(self) -> str:
        """Format the current operation's progress messages."""
        with self._state_lock:
            return format_operation_output(self._operation_output)

    # Probe the selected links and show the image gallery when complete.
    def view_images(self) -> None:
        """Probe the selected links for images and show the gallery when complete."""
        if self._operation_active:
            return
        self.show_results()
        self._record_tally_event("View Images")
        self._clear_operation_output()
        links = self._focused_probe_links()
        self.cleanup_images()
        if not links:
            self._set_tally_output("No links available for image probing.")
            return
        self._start_worker(
            lambda: self._run_image_operation(links),
            "Finding images in selected links...",
        )

    # Start same-site crawling from the currently selected reference links.
    def deep_probe_view(self) -> None:
        """Start same-site crawling from the currently selected reference links."""
        if self._operation_active:
            return
        self._record_tally_event("Deep Probe")
        self._clear_operation_output()
        base_links = list(global_state.found_links or global_state.fixed_links)
        search_terms = global_state.search_terms
        if search_terms:
            base_links = [
                url for url in base_links
                if any(count_search_terms(url, search_terms).values())
            ]
        if not base_links:
            self._set_tally_output("No matching reference links available for Deep Probe.")
            return
        with self._state_lock:
            global_state.link_term_counts.clear()
            global_state.matched_links.clear()
        self._start_worker(
            lambda: self._run_deep_probe_operation(base_links),
            "Deep probing selected links...",
        )

    # Select matched links when available, otherwise use all discovered links.
    @staticmethod
    def _focused_probe_links() -> list[str]:
        """Return matched links when available, otherwise all discovered links."""
        if global_state.matched_links:
            return list(global_state.matched_links)
        return list(global_state.fixed_links or global_state.found_links)

    # Clear accumulated image-probe progress messages.
    def _clear_operation_output(self) -> None:
        """Clear accumulated image-probe progress messages."""
        with self._state_lock:
            self._operation_output.clear()

    # Crawl selected sites, tally keyword hits, and format the final results.
    def _run_deep_probe_operation(
        self, base_links: list[str]
    ) -> tuple[str | None, str | None, bool]:
        """Crawl selected sites, tally keyword hits, and format the final results."""
        deep_links = deep_probe_links(
            base_links,
            self._get_with_responsive_stop,
            self._stop_event.is_set,
            progress_callback=self._append_operation_output,
            request_delay=self._deep_probe_request_delay,
            page_callback=(
                self._record_link_term_counts if global_state.search_terms else None
            ),
            ignore_robots=self._deep_probe_ignore_robots,
        )
        if self._stop_event.is_set():
            return None, self._format_operation_output() + "Operation cancelled.", False
        global_state.fixed_links = deep_links
        return (
            format_links(deep_links),
            self._format_operation_output() + self.tally_links(),
            False,
        )

    # Clear in-memory image results and remove cached image files.
    def cleanup_images(self) -> None:
        """Clear the in-memory image list and remove cached image files."""
        global_state.images.clear()
        for filename in os.listdir(app_state.IMG_DIR):
            file_path = os.path.join(app_state.IMG_DIR, filename)
            if os.path.isfile(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    continue

    # Stop background work, save session data, and release local resources.
    def closeEvent(self, event: QCloseEvent) -> None:
        """Stop background work, save session data, and release local resources."""
        self.kill_current_operation(record_event=False)
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(1500)
        self._sync_tally_query()
        has_session_data = (
            self._session_id in self._session_store.sessions
            or bool(global_state.wikipedia_url)
            or bool(global_state.tally_events)
        )
        if has_session_data:
            self._save_tally_file()
        self._network_executor.shutdown(wait=False, cancel_futures=True)
        self.cleanup_images()
        event.accept()


# Create the Qt application, display the main window, and run its event loop.
def main() -> int:
    """Create the Qt application, show the main window, and run its event loop."""
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("Omar Daniels")
    if os.path.isfile(ICON_FILE):
        app.setWindowIcon(QIcon(ICON_FILE))
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

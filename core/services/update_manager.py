import logging
import time
from datetime import datetime, timedelta

from PyQt5.QtCore import QCoreApplication, QObject, QThread, QTimer, pyqtSignal
from PyQt5.QtWidgets import QMessageBox

from core.services.update_worker import UpdateCheckWorker
from locales.localization import _
from ui.dialogs.dialog_utils import create_styled_msgbox
from core.utils import is_internet_available, update_all_ini_files, write_trace_log

logger = logging.getLogger(__name__)


class UpdateCheckPreparationWorker(QThread):
    prepared = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(
        self, root_folder, db, app_name=None, diagnostics_enabled=False
    ):
        super().__init__()
        self.root_folder = root_folder
        self.db = db
        self.app_name = app_name
        self.diagnostics_enabled = diagnostics_enabled

    def run(self):
        preparation_started = time.perf_counter()
        scan_duration = 0.0
        database_duration = 0.0
        connectivity_duration = 0.0
        try:
            if self.app_name:
                database_started = time.perf_counter()
                app = self.db.get_app_by_name(self.app_name)
                apps_list = [app] if app else []
                refreshed_apps = []
                database_duration = time.perf_counter() - database_started
            else:
                scan_started = time.perf_counter()
                refreshed_apps = update_all_ini_files(
                    self.root_folder, self.db
                )
                scan_duration = time.perf_counter() - scan_started
                database_started = time.perf_counter()
                apps_list = self.db.get_all_apps()
                database_duration = time.perf_counter() - database_started
            internet_available = False
            if apps_list:
                connectivity_started = time.perf_counter()
                internet_available = is_internet_available()
                connectivity_duration = (
                    time.perf_counter() - connectivity_started
                )
        except Exception as error:
            logger.exception("Update check preparation failed")
            self.failed.emit(str(error))
            return

        if self.diagnostics_enabled:
            write_trace_log(
                "[UPDATER][TIMING] preparation "
                f"scan_ms={scan_duration * 1000:.1f} "
                f"database_ms={database_duration * 1000:.1f} "
                f"connectivity_ms={connectivity_duration * 1000:.1f} "
                f"total_ms={(time.perf_counter() - preparation_started) * 1000:.1f}"
            )

        self.prepared.emit({
            "apps": apps_list,
            "refreshed_paf_apps": refreshed_apps,
            "force_refresh": bool(self.app_name),
            "internet_available": internet_available,
        })


class UpdateManager(QObject):
    """Coordinates background and manual update checks with clear separation of concerns.

    Responsibilities:
    1. Fetch application metadata from the database
    2. Validate network connectivity before performing update checks
    3. Start the worker that retrieves online version metadata
    4. Notify UI / refresh application views after completion
    5. Track background vs manual check behavior separately
    """

    def __init__(self, main_window, db):
        super().__init__()
        self.main_window = main_window
        self.db = db
        self.is_manual_check = False
        self.update_worker = None
        self.preparation_worker = None
        self._preparation_failed = False
        self._total_apps = 0
        self.updates_found = 0
        self.check_errors = 0
        self._checked_app_name = None
        self.last_check_time = None
        self.status = "idle"
        self._timing_diagnostics_enabled = False
        self._ui_heartbeat_last_tick = None
        self._ui_heartbeat_timer = QTimer(self)
        self._ui_heartbeat_timer.setInterval(250)
        self._ui_heartbeat_timer.timeout.connect(self._record_ui_heartbeat)

    @property
    def portable_root(self):
        if hasattr(self.main_window, "settings_controller"):
            return self.main_window.settings_controller.config.get("install_path")
        return None

    def automatic_check_on_startup(self, config, settings_controller):
        """Executes automatic checks based on configured frequency."""
        frequency = config.get("update_freq", "On Startup")

        if frequency in ("Manual Only", "Χειροκίνητα"):
            logger.info(
                "Update frequency set to Manual. Skipping startup check.")
            return

        if frequency in ("On Startup", "Κάθε εκκίνηση"):
            logger.info("Update frequency set to Each Boot. Starting check...")
            self.check_for_updates(manual=False)
            return

        if frequency in ("Every 24 Hours", "Κάθε 24 ώρες"):
            if self._should_run_24h_check(config):
                logger.info(
                    "24 hours have passed since last check. Starting check...")
                self.check_for_updates(manual=False)
            else:
                logger.info(
                    "24 hours have not passed yet. Skipping update check.")

    def _should_run_24h_check(self, config):
        last_check_str = config.get("last_update_check", "")
        if not last_check_str:
            logger.info(
                "No previous check timestamp found. Starting first check...")
            return True

        try:
            last_check_time = datetime.fromisoformat(last_check_str)
            return datetime.now() >= last_check_time + timedelta(hours=24)
        except Exception as e:
            logger.error(f"Error parsing last_update_check timestamp: {e}")
            return True

    def _save_last_check_time(self, settings_controller):
        """Persist the last update check timestamp in config.json."""
        try:
            settings_controller.config["last_update_check"] = datetime.now(
            ).isoformat()
            settings_controller.config.save()
            if hasattr(settings_controller, "refresh_last_check_label"):
                settings_controller.refresh_last_check_label()
        except Exception as e:
            logger.error(f"Failed to save last update check timestamp: {e}")

    def check_for_updates(self, manual=False, app_name=None):
        """Starts the update check process, manual or background."""
        if self.status == "checking":
            logger.info("Ignoring update check request; a check is already running.")
            return

        self.is_manual_check = manual
        self._preparation_failed = False
        self._timing_diagnostics_enabled = bool(manual and app_name is None)
        if self._timing_diagnostics_enabled:
            self._start_ui_heartbeat()
        self.updates_found = 0
        self.check_errors = 0
        self._checked_app_name = app_name
        self._total_apps = 0
        self.status = "checking"
        self.last_check_time = datetime.now()

        write_trace_log(f"[UPDATER] start update check (manual={manual})")

        self.preparation_worker = UpdateCheckPreparationWorker(
            self.portable_root,
            self.db,
            app_name,
            diagnostics_enabled=self._timing_diagnostics_enabled,
        )
        self.preparation_worker.prepared.connect(
            self._on_update_check_prepared
        )
        self.preparation_worker.failed.connect(
            self._on_update_check_preparation_failed
        )
        self.preparation_worker.finished.connect(
            self._on_update_check_preparation_finished
        )
        self.preparation_worker.start()

    def _on_update_check_prepared(self, preparation_result):
        self._continue_update_check(
            preparation_result["apps"],
            preparation_result["refreshed_paf_apps"],
            force_refresh=preparation_result["force_refresh"],
            internet_available=preparation_result["internet_available"],
        )

    def _on_update_check_preparation_failed(self, error):
        was_manual_check = self.is_manual_check
        self._preparation_failed = True
        self.is_manual_check = False
        self._stop_ui_heartbeat()
        self._timing_diagnostics_enabled = False
        write_trace_log(f"[UPDATER] update check preparation failed: {error}")
        logger.error(f"Could not prepare update check: {error}")
        if was_manual_check:
            self._notify_update_check_preparation_failed(error)

    def _on_update_check_preparation_finished(self):
        worker = self.preparation_worker
        self.preparation_worker = None
        if self._preparation_failed:
            self.status = "idle"
            self._preparation_failed = False
        if worker is not None:
            worker.deleteLater()

    def _start_ui_heartbeat(self):
        if QCoreApplication.instance() is None:
            return
        self._ui_heartbeat_last_tick = time.perf_counter()
        self._ui_heartbeat_timer.start()

    def _record_ui_heartbeat(self):
        if not self._timing_diagnostics_enabled:
            return

        now = time.perf_counter()
        previous = self._ui_heartbeat_last_tick
        self._ui_heartbeat_last_tick = now
        if previous is None:
            return

        gap_ms = (now - previous) * 1000
        if gap_ms >= 1000:
            write_trace_log(
                f"[UPDATER][TIMING] UI heartbeat gap_ms={gap_ms:.1f}"
            )

    def _stop_ui_heartbeat(self):
        self._ui_heartbeat_timer.stop()
        self._ui_heartbeat_last_tick = None

    def _continue_update_check(
        self,
        apps_list,
        refreshed_paf_apps,
        force_refresh,
        internet_available,
    ):
        self._log_update_check()
        if not apps_list:
            write_trace_log(
                "[UPDATER] check aborted: 0 apps found in database")
            self._notify_no_apps_found()
            self.status = "idle"
            self.is_manual_check = False
            self._stop_ui_heartbeat()
            self._timing_diagnostics_enabled = False
            return

        self._total_apps = len(apps_list)
        write_trace_log(f"[UPDATER] found {self._total_apps} apps to check")

        if not internet_available:
            write_trace_log("[UPDATER] check aborted: no internet connection")
            logger.warning(
                "No internet connection. Update check aborted to protect local database.")
            self._notify_network_missing()
            self.status = "idle"
            self.is_manual_check = False
            self._stop_ui_heartbeat()
            self._timing_diagnostics_enabled = False
            return

        logger.info(
            "Internet connection detected. Proceeding with update check.")

        self._start_worker(
            apps_list,
            refreshed_paf_apps,
            force_refresh=force_refresh,
            diagnostics_enabled=self._timing_diagnostics_enabled,
        )

    def _log_update_check(self):
        if hasattr(self.main_window, 'activity_manager'):
            self.main_window.activity_manager.log(
                "log_update_check", event_type="update")

    def _notify_no_apps_found(self):
        if not self.is_manual_check:
            return

        msg = create_styled_msgbox(
            self.main_window,
            _("upd_title_warning", "Warning"),
            _("upd_no_apps", "No installed applications found in database."),
            is_warning=True
        )
        ok_button = msg.button(QMessageBox.Ok)
        if ok_button:
            ok_button.setObjectName("primaryButton")
        msg.exec_()

    def _notify_network_missing(self):
        if not self.is_manual_check:
            return

        msg = create_styled_msgbox(
            self.main_window,
            _("upd_title_error", "Network Error"),
            _(
                "upd_no_internet_text",
                "No internet connection detected.\nPlease check your connection and try again."
            ),
            is_warning=True
        )
        msg.setStandardButtons(QMessageBox.Ok)
        ok_button = msg.button(QMessageBox.Ok)
        if ok_button:
            ok_button.setObjectName("primaryButton")
        msg.exec_()

    def _notify_update_check_preparation_failed(self, error):
        msg = create_styled_msgbox(
            self.main_window,
            _("upd_title_warning", "Warning"),
            _("upd_prepare_check_error", "Could not prepare update check: {error}").format(
                error=error
            ),
            is_warning=True,
        )
        msg.exec_()

    def _start_worker(
        self,
        apps_list,
        refreshed_paf_apps=None,
        force_refresh=False,
        diagnostics_enabled=False,
    ):
        worker_setup_started = time.perf_counter()
        self.update_worker = UpdateCheckWorker(
            apps_list,
            self.db,
            refreshed_paf_apps,
            use_cache=True,
            force_refresh=force_refresh,
            diagnostics_enabled=diagnostics_enabled,
        )
        self.update_worker.app_checked.connect(self.track_updates)
        self.update_worker.progress.connect(self._on_check_progress)
        self.update_worker.finished.connect(self.on_check_finished)
        if diagnostics_enabled:
            write_trace_log(
                "[UPDATER][TIMING] worker_setup "
                f"duration_ms={(time.perf_counter() - worker_setup_started) * 1000:.1f}"
            )
        self.update_worker.start()

    def _on_check_progress(self, current, total, app_name, cache_hit=False):
        """Updates the main window status bar with current check progress."""
        if cache_hit:
            cache_message = _(
                "upd_skipped_cache_progress",
                'Skipped due to cache... ({current}/{total}) "{app_name}"',
            ).format(current=current, total=total, app_name=app_name)
            logger.info(cache_message)

        if hasattr(self.main_window, 'ui') and hasattr(self.main_window.ui, 'statusbar'):
            msg = _(
                "upd_checking_progress",
                'Checking versions... ({current}/{total}) "{app_name}"'
            ).format(current=current, total=total, app_name=app_name)
            self.main_window.ui.statusbar.showMessage(msg)

    def track_updates(self, update_result):
        """Monitors worker results and increments update counter."""
        if update_result.get("has_update", False):
            name = update_result.get("name", "")
            self.updates_found += 1
            logger.info(f"UPDATE FOUND for {name}!")
        if update_result.get("error"):
            self.check_errors += 1

    def on_check_finished(self):
        """Cleanup and UI notification upon thread completion."""
        self.status = "completed"
        write_trace_log(
            f"[UPDATER] check finished - updates found: {self.updates_found}/{self._total_apps}"
        )

        if hasattr(self.main_window, 'ui') and hasattr(self.main_window.ui, 'statusbar'):
            self.main_window.ui.statusbar.clearMessage()

        if hasattr(self.main_window, 'my_apps_controller'):
            refresh_started = time.perf_counter()
            self.main_window.my_apps_controller.refresh_data()
            if self._timing_diagnostics_enabled:
                write_trace_log(
                    "[UPDATER][TIMING] final_ui_refresh "
                    f"duration_ms={(time.perf_counter() - refresh_started) * 1000:.1f}"
                )

        if hasattr(self.main_window, 'settings_controller'):
            self._save_last_check_time(
                self.main_window.settings_controller
            )

        self._stop_ui_heartbeat()
        self._timing_diagnostics_enabled = False
        self._show_completion_dialog()
        self.is_manual_check = False

    def _show_completion_dialog(self):
        is_silent = True
        if hasattr(self.main_window, 'settings_controller'):
            is_silent = self.main_window.settings_controller.config.get(
                "silent_updater", True)

        if not self.is_manual_check and is_silent:
            return

        title = _("upd_title_success", "Update Check")
        if self.updates_found and self.check_errors:
            text = _(
                "upd_found_with_errors_text",
                "Found {updates} updates, but could not check {errors} applications."
            ).format(
                updates=self.updates_found,
                errors=self.check_errors,
            )
        elif self.updates_found > 0:
            if self._checked_app_name:
                text = _(
                    "upd_app_found_text",
                    "An update is available for {app_name}."
                ).format(app_name=self._checked_app_name)
            else:
                text = _(
                    "upd_found_text",
                    "Update check complete! Found {count} updates."
                ).format(count=self.updates_found)
        elif self.check_errors and self._checked_app_name:
            text = _(
                "upd_app_check_error_text",
                "Could not check {app_name}. Check your connection and try again."
            ).format(app_name=self._checked_app_name)
        elif self.check_errors:
            text = _(
                "upd_check_errors_text",
                "Could not check {count} applications. Check your connection and try again."
            ).format(count=self.check_errors)
        elif self._checked_app_name:
            text = _(
                "upd_app_not_found_text",
                "{app_name} is up to date."
            ).format(app_name=self._checked_app_name)
        else:
            text = _(
                "upd_not_found_text",
                "Update check complete! All applications are up to date."
            )

        msg = create_styled_msgbox(
            self.main_window, title, text, is_warning=False)

        ok_button = msg.button(QMessageBox.Ok)
        if ok_button:
            ok_button.setObjectName("primaryButton")
        msg.exec_()

    @property
    def has_pending_updates(self):
        return self.updates_found > 0

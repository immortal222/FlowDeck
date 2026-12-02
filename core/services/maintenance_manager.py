# Standard Library Imports
import logging
import os
import shutil
import stat
from pathlib import Path

# Local Module Imports
from core.api.scoop_api import ScoopAPI
from core.services.app_repository import AppRepository
from core.services.folder_renamer import FolderRenamer
from core.services.path_manager import PathManager
from core.services.portable_scanner import PortableScanner
from core.services.shortcut_manager import ShortcutManager
from core.utils import find_casefold_app, is_app_running, run_timed_step

logger = logging.getLogger(__name__)


class MaintenanceManager:
    """Maintains portable application records by scanning folders and syncing the database.

    Accepts optional helper instances to allow dependency injection from callers
    (useful for testing or when UI wants to reuse helpers directly).
    """

    def __init__(self, db_manager, config_dict, scanner=None, renamer=None, repository=None, scoop=None):
        self.db = db_manager
        self.config = config_dict
        # allow injection of helpers or create defaults
        self.scanner = scanner if scanner is not None else PortableScanner()
        self.renamer = renamer if renamer is not None else FolderRenamer()
        self.repository = repository if repository is not None else AppRepository(
            db_manager)
        self.scoop = scoop if scoop is not None else ScoopAPI()
        self.shortcut_manager = ShortcutManager()

    def _delete_duplicate_folder(self, folder_path):
        """Safely deletes an unregistered duplicate application folder from disk."""
        if not folder_path or not os.path.isdir(folder_path):
            return False

        if is_app_running(folder_path):
            logger.warning(
                f"Cannot delete duplicate folder '{folder_path}' because an executable inside it is running."
            )
            return False

        def _remove_readonly(func, path, _exc_info):
            os.chmod(path, stat.S_IWRITE)
            func(path)

        try:
            shutil.rmtree(folder_path, onerror=_remove_readonly)
            logger.info(
                f"Deleted duplicate unregistered folder: {folder_path}")
            return True
        except Exception as exc:
            logger.error(
                f"Failed to delete duplicate folder '{folder_path}': {exc}")
            return False

    def execute_scan_and_repair(self, dialog_callback=None, duplicate_callback=None):
        """Scans the install directory, repairs orphaned records and registers discovered apps."""
        run_timed_step("create database backup", self.repository.create_backup)

        install_path = self.config.get("install_path", "")
        removed_count = run_timed_step(
            "clean orphaned database records",
            lambda: self.repository.cleanup_orphaned_records(install_path),
        )
        added_count = 0

        if not install_path or not os.path.isdir(install_path):
            shortcut_removed = run_timed_step(
                "clean orphaned shortcuts",
                lambda: self.repository.cleanup_orphaned_shortcuts(
                    install_path),
            )
            return True, removed_count + shortcut_removed, added_count, None

        registered_dirs = run_timed_step(
            "load registered application directories",
            self.repository.get_registered_directories,
        )

        for entry in os.scandir(install_path):
            if not entry.is_dir():
                continue

            entry_path = Path(entry.path).resolve()
            entry_path_str = str(entry_path).replace("\\", "/")

            if entry_path_str.lower() in registered_dirs:
                continue

            metadata = run_timed_step(
                f"scan folder {entry_path.name}",
                lambda: self.scanner.scan_folder_metadata(entry_path),
            )
            if not metadata:
                continue

            final_name = metadata["name"]
            final_version = metadata["version"]
            # Ensure name and version are clean strings without list brackets
            if isinstance(final_name, (list, tuple)):
                final_name = final_name[0] if final_name else ""
            final_name = str(final_name or "").strip().strip("[]'\"")

            if isinstance(final_version, (list, tuple)):
                final_version = final_version[0] if final_version else ""
            final_version = str(final_version or "").strip().strip("[]'\"")
            actual_dir_path = entry_path_str
            actual_exe_path = metadata["exe_path"]
            is_paf = metadata.get("is_paf", False)

            # Check if an application with the same name is already registered in another folder
            existing_app = find_casefold_app(
                self.repository.get_all_apps(), final_name)
            if existing_app:
                existing_folder_name = os.path.basename(
                    existing_app.get("local_path", ""))
                if duplicate_callback:
                    should_delete = run_timed_step(
                        f"duplicate folder dialog: {entry_path.name}",
                        lambda: duplicate_callback(
                            entry_path.name, existing_app.get("name", final_name), existing_folder_name),
                    )
                    if should_delete and self._delete_duplicate_folder(actual_dir_path):
                        removed_count += 1
                else:
                    logger.info(
                        f"Skipping duplicate unregistered folder '{entry_path.name}' for already registered app '{final_name}'."
                    )
                continue

            if dialog_callback:
                decision = run_timed_step(
                    f"application confirmation dialog: {entry_path.name}",
                    lambda: dialog_callback(
                        entry_path.name, final_name, final_version),
                )
                if decision is None:
                    break
                approved, user_name, user_version = decision
                if not approved:
                    continue
                final_name = user_name
                final_version = user_version

            scoop_data = run_timed_step(
                f"Scoop lookup: {final_name}",
                lambda: self.scoop.search_app(final_name),
            )
            is_scoop = isinstance(scoop_data, dict)
            latest_version = scoop_data.get("version") if is_scoop else None
            source = "scoop" if is_scoop else metadata.get(
                "source_hint", "manual")
            homepage = scoop_data.get("homepage") if is_scoop else ""

            if not is_paf:
                # Decide whether to physically rename the folder.
                base_directory = str(entry_path.parent).replace("\\", "/")
                # Ask renamer for a safe path without performing changes yet
                new_dir_path = run_timed_step(
                    f"calculate folder rename: {final_name}",
                    lambda: self.renamer.get_safe_folder_path(
                        base_directory, final_name, actual_dir_path),
                )

                # If the safe path differs from current and the target already exists
                # on disk but is NOT registered in the DB, skip renaming to avoid
                # creating "name 2" duplicates when the DB isn't in sync.
                if new_dir_path.lower() != actual_dir_path.lower():
                    if os.path.exists(new_dir_path) and new_dir_path.lower() not in registered_dirs:
                        logger.info(
                            f"Target folder '{new_dir_path}' exists on disk but is not registered; skipping physical rename.")
                        # keep actual_dir_path as-is
                    else:
                        renamed_dir, renamed_exe = run_timed_step(
                            f"rename folder: {final_name}",
                            lambda: self.renamer.rename_folder(
                                actual_dir_path, final_name, actual_exe_path),
                        )
                        actual_dir_path = renamed_dir
                        if renamed_exe:
                            actual_exe_path = renamed_exe

            success = run_timed_step(
                f"register application: {final_name}",
                lambda: self.repository.register_app(
                    name=final_name,
                    local_path=actual_dir_path,
                    exe_path=actual_exe_path,
                    source=source,
                    current_version=final_version,
                    latest_version=latest_version,
                    homepage=homepage,
                ),
            )

            if success:
                added_count += 1
                registered_dirs.add(actual_dir_path.lower())
                if actual_exe_path:
                    run_timed_step(
                        f"create shortcut: {final_name}",
                        lambda: self.shortcut_manager.ensure_shortcut(
                            final_name, actual_exe_path, install_path),
                    )
            else:
                logger.warning(
                    f"Failed to register app '{final_name}' from {actual_dir_path}")

        shortcut_removed = run_timed_step(
            "clean orphaned shortcuts",
            lambda: self.repository.cleanup_orphaned_shortcuts(install_path),
        )
        run_timed_step(
            "ensure shortcuts for registered applications",
            lambda: self._ensure_shortcuts_for_registered_apps(install_path),
        )
        return True, removed_count + shortcut_removed, added_count, None

    def _ensure_shortcuts_for_registered_apps(self, install_path):
        apps = run_timed_step(
            "load applications for shortcut verification",
            self.db.get_all_apps,
        )
        for app in apps:
            app_name = app.get("name")
            exe_path = app.get("exe_path")
            if not app_name or not exe_path:
                continue

            # Ensure path is absolute before checking existence on disk
            abs_exe_path = PathManager.to_absolute_path(exe_path)
            if not run_timed_step(
                    f"check executable: {app_name}",
                    lambda: os.path.exists(abs_exe_path)):
                continue

            run_timed_step(
                f"ensure shortcut: {app_name}",
                lambda: self.shortcut_manager.ensure_shortcut(
                    app_name, abs_exe_path, install_path),
            )

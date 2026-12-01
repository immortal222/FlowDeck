# Standard Library Imports
import logging
import os
import re
import uuid
from pathlib import Path

# Local Module Imports
from core.services.path_manager import PathManager

logger = logging.getLogger(__name__)


class ShortcutManager:
    """Creates and verifies Windows shortcut files for portable applications."""

    def _sanitize_name(self, name):
        if not name:
            return ""
        safe_name = re.sub(r'[\\/*?:"<>|]', "", name).strip()
        return safe_name or "app"

    def get_apps_dir(self, portable_root):
        return Path(portable_root) / "__Apps__"

    def get_shortcut_path(self, name, portable_root):
        safe_name = self._sanitize_name(name)
        return self.get_apps_dir(portable_root) / f"{safe_name}.lnk"

    def shortcut_exists(self, name, portable_root):
        shortcut_path = self.get_shortcut_path(name, portable_root)
        return shortcut_path.exists()

    def create_shortcut(self, name, target_path, portable_root):
        if not portable_root or not target_path:
            return False

        # Ensure target_path is resolved to an absolute path in memory
        abs_target_path = PathManager.to_absolute_path(target_path)

        target = Path(abs_target_path)
        if not target.exists():
            logger.warning(
                f"Shortcut target does not exist, skipping creation: {target}")
            return False

        apps_dir = self.get_apps_dir(portable_root)
        apps_dir.mkdir(parents=True, exist_ok=True)

        shortcut_path = self.get_shortcut_path(name, portable_root)
        if shortcut_path.exists():
            return True

        return self._save_shortcut(shortcut_path, target)

    def sync_shortcut_name(self, old_name, new_name, target_path, portable_root):
        """Writes the new shortcut before removing the old-name shortcut."""
        if not portable_root or not target_path:
            return False

        target = Path(PathManager.to_absolute_path(target_path))
        if not target.exists():
            logger.warning(
                f"Shortcut target does not exist, skipping synchronization: {target}")
            return False

        apps_dir = self.get_apps_dir(portable_root)
        apps_dir.mkdir(parents=True, exist_ok=True)

        new_shortcut_path = self.get_shortcut_path(new_name, portable_root)
        if not self._save_shortcut(new_shortcut_path, target):
            return False

        if not old_name:
            return True

        old_shortcut_path = self.get_shortcut_path(old_name, portable_root)
        if not old_shortcut_path.exists():
            return True

        if new_shortcut_path.exists():
            try:
                same_shortcut = os.path.samefile(
                    old_shortcut_path, new_shortcut_path)
            except OSError as exc:
                logger.warning(
                    f"Could not compare renamed shortcuts: {exc}")
                return False
        else:
            same_shortcut = False

        if same_shortcut:
            if old_shortcut_path.name != new_shortcut_path.name:
                temporary_path = old_shortcut_path.with_name(
                    f".shortcut-rename-{uuid.uuid4().hex}.tmp")
                try:
                    old_shortcut_path.rename(temporary_path)
                    temporary_path.rename(new_shortcut_path)
                except OSError as exc:
                    if temporary_path.exists() and not old_shortcut_path.exists():
                        try:
                            temporary_path.rename(old_shortcut_path)
                        except OSError as restore_error:
                            logger.error(
                                f"Could not restore shortcut after a case-only rename failed: {restore_error}")
                    logger.warning(
                        f"Could not update shortcut filename casing: {exc}")
                    return False
            return True

        try:
            old_shortcut_path.unlink()
            logger.info(f"Removed old-name shortcut: {old_shortcut_path}")
        except OSError as exc:
            logger.warning(
                f"Could not remove old-name shortcut {old_shortcut_path}: {exc}")
            return False

        return True

    def _save_shortcut(self, shortcut_path, target):
        try:
            import win32com.client
            shell = win32com.client.Dispatch("WScript.Shell")
            shortcut = shell.CreateShortCut(str(shortcut_path))
            shortcut.TargetPath = str(target)
            shortcut.WorkingDirectory = str(target.parent)
            shortcut.save()
            logger.info(f"Saved shortcut: {shortcut_path}")
            return True
        except Exception as exc:
            logger.warning(f"Failed to save shortcut {shortcut_path}: {exc}")
            return False

    def ensure_shortcut(self, name, target_path, portable_root):
        if self.shortcut_exists(name, portable_root):
            return True
        return self.create_shortcut(name, target_path, portable_root)

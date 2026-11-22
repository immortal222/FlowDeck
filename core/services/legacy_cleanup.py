import logging
import sys

from core.services.database import DatabaseManager

logger = logging.getLogger(__name__)


def remove_legacy_startup_entry():
    """Removes the 'FlowDeck' autostart value left by older versions (one-time cleanup)."""
    if sys.platform != "win32":
        return

    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path,
                            0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, "FlowDeck")
            logger.info("Removed legacy FlowDeck startup entry.")
    except FileNotFoundError:
        # No entry present: nothing to clean up.
        pass
    except Exception as e:
        logger.warning(f"Could not remove legacy startup entry: {e}")


def remove_legacy_downloads_db_entry(db=None):
    """Removes erroneous 'Downloads' entries from the database (one-time cleanup)."""

    try:
        db = db or DatabaseManager()
        for app in db.get_all_apps():
            app_name = app.get("name", "")
            if app_name.strip().lower() == "downloads":
                if db.delete_app(app_name):
                    logger.info(
                        f"Removed legacy '{app_name}' entry from database."
                    )
    except Exception as e:
        logger.warning(f"Could not remove legacy downloads DB entry: {e}")

import logging
import os
import sqlite3
import time

from core.services.database_backup import DatabaseBackupService
from core.services.database_recovery import DatabaseRecoveryService
from core.services.path_manager import PathManager

logger = logging.getLogger(__name__)


class DatabaseManager:
    """Thin facade around SQLite persistence, schema initialization, and recovery."""

    def __init__(self, db_name="flowdeck.db", backup_service=None, recovery_service=None):
        self.db_path = PathManager.get_database_path(db_name)
        self.backup_service = backup_service or DatabaseBackupService(
            self.db_path)
        self.recovery_service = recovery_service or DatabaseRecoveryService(
            self.db_path)
        self._ensure_database_health()
        self.create_tables()
        self.backfill_install_methods()

    def _ensure_database_health(self):
        if not os.path.exists(self.db_path):
            if self.backup_service.has_backups():
                logger.info(
                    "Database file missing. Attempting recovery from backup.")
                self.recovery_service.restore_from_latest_backup()
        elif self.is_corrupted():
            logger.error(
                "Database file is corrupted. Starting automatic restoration...")
            self.recovery_service.restore_from_latest_backup()

    def get_connection(self):
        """Returns a new sqlite3 connection."""
        return sqlite3.connect(self.db_path)

    def is_corrupted(self):
        """Checks if the database file is valid and passes integrity checks."""
        if not os.path.exists(self.db_path):
            return False

        if os.path.getsize(self.db_path) == 0:
            return True

        conn = None
        try:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("PRAGMA integrity_check")
            result = cursor.fetchone()
            return not (result and result[0] == "ok")
        except Exception as e:
            logger.error(f"Critical error during integrity check: {e}")
            return True
        finally:
            if conn:
                conn.close()

    def has_backups(self):
        """Checks for existing backup files in the backup directory."""
        return self.backup_service.has_backups()

    def create_backup(self):
        """Creates a timestamped backup and triggers old backup cleanup."""
        return self.backup_service.create_backup()

    def restore_from_latest_backup(self):
        """Restores the database from the most recent backup file."""
        return self.recovery_service.restore_from_latest_backup()

    def create_tables(self):
        """Initializes the database schema."""
        query = """
        CREATE TABLE IF NOT EXISTS apps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            local_path TEXT NOT NULL,
            exe_path TEXT NOT NULL,
            source TEXT DEFAULT 'manual',
            install_method TEXT DEFAULT 'unknown',
            update_url TEXT,
            current_version TEXT DEFAULT '1.0',
            latest_version TEXT DEFAULT NULL,
            homepage TEXT DEFAULT '',
            category TEXT NOT NULL DEFAULT 'Uncategorized',
            is_favorite INTEGER DEFAULT 0,
            usage_count INTEGER DEFAULT 0,
            added_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS version_cache (
                        cache_key TEXT PRIMARY KEY,
                        latest_version TEXT NOT NULL,
                        homepage TEXT NOT NULL DEFAULT '',
                        checked_at REAL NOT NULL
                    )
                """)
                cursor.execute("PRAGMA table_info(apps)")
                columns = [row[1] for row in cursor.fetchall()]
                if "install_method" not in columns:
                    cursor.execute(
                        "ALTER TABLE apps ADD COLUMN install_method TEXT DEFAULT 'unknown'")
                if "is_favorite" not in columns:
                    cursor.execute(
                        "ALTER TABLE apps ADD COLUMN is_favorite INTEGER DEFAULT 0")
                if "category" not in columns:
                    cursor.execute(
                        "ALTER TABLE apps ADD COLUMN category TEXT NOT NULL DEFAULT 'Uncategorized'")
                cursor.execute(
                    "UPDATE apps SET category = 'Uncategorized' WHERE category = 'Other'")
                conn.commit()
                logger.info("Database initialized successfully.")
        except Exception as e:
            logger.error(f"Error creating tables: {e}")

    def add_or_update_app(self, name, local_path, exe_path, source="manual", update_url="", current_version="1.0", latest_version=None, homepage="", install_method="unknown", category=None):
        """Inserts or updates an application entry with relative paths if inside app root."""
        # Convert absolute paths to relative before writing to database
        rel_local_path = PathManager.to_relative_path(local_path)
        rel_exe_path = PathManager.to_relative_path(exe_path)

        query = """
        INSERT INTO apps (name, local_path, exe_path, source, install_method, update_url, current_version, latest_version, homepage, category)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            local_path=excluded.local_path,
            exe_path=excluded.exe_path,
            source=excluded.source,
            install_method=CASE WHEN excluded.install_method != 'unknown' THEN excluded.install_method ELSE apps.install_method END,
            update_url=excluded.update_url,
            current_version=excluded.current_version,
            latest_version=excluded.latest_version,
            homepage=excluded.homepage,
            category=CASE WHEN ? IS NULL THEN apps.category ELSE excluded.category END
        """
        values = (name, rel_local_path, rel_exe_path, source, install_method,
                  update_url, current_version, latest_version, homepage,
                  category if category is not None else "Uncategorized",
                  category)
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, values)
                conn.commit()
                return True
        except Exception as e:
            error_msg = str(e).lower()
            if "no such column: install_method" in error_msg or "has no column named install_method" in error_msg:
                logger.warning(
                    "Column 'install_method' missing. Adding it automatically...")
                try:
                    with self.get_connection() as conn:
                        cursor = conn.cursor()
                        cursor.execute(
                            "ALTER TABLE apps ADD COLUMN install_method TEXT DEFAULT 'unknown'")
                        cursor.execute(query, values)
                        conn.commit()
                        logger.info(
                            f"Success after schema update: added/updated {name}")
                        return True
                except Exception as ex:
                    logger.error(
                        f"Failed to update schema or entry for {name}: {ex}", exc_info=True)
            else:
                logger.error(
                    f"Failed to write {name} to the database.", exc_info=True)
            return False

    def get_all_apps(self):
        """Retrieves all applications and resolves paths to absolute in memory."""
        query = "SELECT * FROM apps ORDER BY name COLLATE NOCASE ASC"
        try:
            with self.get_connection() as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(query)
                results = []
                for row in cursor.fetchall():
                    app_dict = dict(row)
                    # Convert relative paths stored in DB to absolute paths in memory
                    app_dict['local_path'] = PathManager.to_absolute_path(
                        app_dict.get('local_path', ''))
                    app_dict['exe_path'] = PathManager.to_absolute_path(
                        app_dict.get('exe_path', ''))
                    results.append(app_dict)
                return results
        except Exception as e:
            logger.error(f"Error retrieving applications: {e}")
            return []

    def get_app_by_name(self, name):
        """Retrieves metadata for a specific application and resolves paths to absolute in memory."""
        query = "SELECT * FROM apps WHERE name = ?"
        try:
            with self.get_connection() as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(query, (name,))
                row = cursor.fetchone()
                if row:
                    app_dict = dict(row)
                    app_dict['local_path'] = PathManager.to_absolute_path(
                        app_dict.get('local_path', ''))
                    app_dict['exe_path'] = PathManager.to_absolute_path(
                        app_dict.get('exe_path', ''))
                    return app_dict
                return None
        except Exception as e:
            logger.error(f"Error retrieving application {name}: {e}")
            return None

    def rename_app(self, old_name, new_name):
        """Renames an existing database record in place."""
        if not old_name or not new_name or old_name == new_name:
            return True

        query = "UPDATE apps SET name = ? WHERE name = ?"
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (new_name, old_name))
                conn.commit()
                return cursor.rowcount == 1
        except Exception as e:
            logger.error(
                f"Failed to rename application '{old_name}' to '{new_name}': {e}",
                exc_info=True)
            return False

    def delete_app(self, name):
        """Removes an application from the database."""
        query = "DELETE FROM apps WHERE name = ?"
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (name,))
                conn.commit()
                return True
        except Exception as e:
            logger.error(f"Error deleting application {name}: {e}")
            return False

    def increment_usage(self, name):
        """Increments the usage counter for an application."""
        query = "UPDATE apps SET usage_count = usage_count + 1 WHERE name = ?"
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (name,))
                conn.commit()
        except Exception as e:
            logger.error(f"Error incrementing usage count for {name}: {e}")

    def update_latest_version(self, name, latest_version, homepage=""):
        """Updates the latest available version and homepage URL for an application."""
        query = "UPDATE apps SET latest_version = ?, homepage = ? WHERE name = ?"
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (latest_version, homepage, name))
                conn.commit()
                return True
        except Exception as e:
            logger.error(
                f"Error updating latest version for {name}: {e}")
            return False

    def get_cached_versions(self, cache_keys, ttl_seconds):
        """Returns fresh cached version metadata for the requested keys."""
        keys = sorted({key for key in cache_keys if key})
        if not keys:
            return {}

        cutoff = time.time() - ttl_seconds
        cached_versions = {}
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                for start in range(0, len(keys), 900):
                    key_batch = keys[start:start + 900]
                    placeholders = ", ".join("?" for _ in key_batch)
                    cursor.execute(
                        f"""
                        SELECT cache_key, latest_version, homepage
                        FROM version_cache
                        WHERE cache_key IN ({placeholders}) AND checked_at >= ?
                        """,
                        [*key_batch, cutoff],
                    )
                    cached_versions.update({
                        row[0]: {
                            "latest_version": row[1],
                            "homepage": row[2],
                        }
                        for row in cursor.fetchall()
                    })
                return cached_versions
        except Exception as error:
            logger.error(f"Failed to read version cache: {error}")
            return {}

    def save_cached_version(self, cache_key, latest_version, homepage=""):
        """Stores a version or an empty no-result marker with its check time."""
        if not cache_key or latest_version is None:
            logger.warning("Skipped saving incomplete version cache data.")
            return False

        query = """
            INSERT INTO version_cache
                (cache_key, latest_version, homepage, checked_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                latest_version = excluded.latest_version,
                homepage = excluded.homepage,
                checked_at = excluded.checked_at
        """
        try:
            with self.get_connection() as conn:
                conn.execute(
                    query,
                    (cache_key, latest_version, homepage or "", time.time()),
                )
                conn.commit()
                return True
        except Exception as error:
            logger.error(
                f"Failed to save cached version for {cache_key}: {error}"
            )
            return False

    def clear_version_cache(self):
        """Deletes cached remote version results and returns the row count."""
        with self.get_connection() as conn:
            cursor = conn.execute("DELETE FROM version_cache")
            conn.commit()
            return cursor.rowcount

    def update_current_version(self, name, current_version):
        """Updates the local installed version for an application."""
        query = "UPDATE apps SET current_version = ? WHERE name = ?"
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (current_version, name))
                conn.commit()
                return True
        except Exception as e:
            logger.error(
                f"Error updating current version for {name}: {e}")
            return False

    def toggle_favorite(self, app_id, status):
        """Toggles the favorite status of an application. Adds the column if it doesn't exist."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE apps SET is_favorite = ? WHERE id = ?", (status, app_id))
                conn.commit()
                logger.info(
                    f"is_favorite for ID {app_id} changed to {status}")

        except Exception as e:
            error_msg = str(e).lower()
            if "no such column: is_favorite" in error_msg or "has no column" in error_msg:
                logger.warning(
                    "Column 'is_favorite' missing. Adding it automatically...")
                try:
                    with self.get_connection() as conn:
                        cursor = conn.cursor()
                        cursor.execute(
                            "ALTER TABLE apps ADD COLUMN is_favorite INTEGER DEFAULT 0")
                        cursor.execute(
                            "UPDATE apps SET is_favorite = ? WHERE id = ?", (status, app_id))
                        conn.commit()
                        logger.info(
                            f"Success after schema update: is_favorite changed to {status}")
                except Exception as ex:
                    logger.error(
                        f"Failed to update schema or entry: {ex}", exc_info=True)
            else:
                logger.error(
                    f"Error toggling favorite status: {e}", exc_info=True)

    def update_app_details(self, app_id, name, version, exe_path, category=None):
        """Updates basic application details and converts exe_path to relative."""
        rel_exe_path = PathManager.to_relative_path(exe_path)
        query = """
        UPDATE apps
        SET name = ?, current_version = ?, exe_path = ?,
            category = COALESCE(?, category)
        WHERE id = ?
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    query, (name, version, rel_exe_path, category, app_id))
                conn.commit()
                logger.info(
                    f"App {app_id} updated: {name}, v{version}, "
                    f"{rel_exe_path}, category={category}")
                return True
        except Exception as e:
            logger.error(f"Error updating app details for ID {app_id}: {e}")
            return False

    def update_install_method(self, name, install_method):
        """Updates the install method for an application."""
        query = "UPDATE apps SET install_method = ? WHERE name = ?"
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (install_method, name))
                conn.commit()
                return True
        except Exception as e:
            error_msg = str(e).lower()
            if "no such column: install_method" in error_msg or "has no column named install_method" in error_msg:
                logger.warning(
                    "Column 'install_method' missing. Adding it automatically...")
                try:
                    with self.get_connection() as conn:
                        cursor = conn.cursor()
                        cursor.execute(
                            "ALTER TABLE apps ADD COLUMN install_method TEXT DEFAULT 'unknown'")
                        cursor.execute(query, (install_method, name))
                        conn.commit()
                        return True
                except Exception as ex:
                    logger.error(
                        f"Failed to add column or update install_method: {ex}", exc_info=True)
            else:
                logger.error(f"Error updating install_method for {name}: {e}")
            return False

    def backfill_install_methods(self):
        """Backfills unknown install_method columns based on local files and metadata."""
        try:
            from core.utils import get_portable_apps_metadata
            apps = self.get_all_apps()
            for app in apps:
                current_method = app.get("install_method")
                if not current_method or current_method == "unknown":
                    local_path = app.get("local_path", "")
                    if local_path and os.path.exists(local_path):
                        if get_portable_apps_metadata(local_path):
                            inferred = "paf"
                        elif app.get("source") in ("scoop", "chocolatey"):
                            inferred = app.get("source")
                        else:
                            inferred = "zip"
                    else:
                        inferred = app.get("source", "unknown") if app.get(
                            "source") in ("scoop", "chocolatey") else "unknown"

                    if inferred != "unknown":
                        self.update_install_method(app["name"], inferred)
        except Exception as e:
            logger.error(
                f"Error during install_method backfill: {e}", exc_info=True)

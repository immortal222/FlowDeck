# Standard Library Imports
import logging
import os
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import urlsplit

# Third-Party Library Imports
from PyQt5.QtCore import QThread, pyqtSignal

# Local Module Imports
from core.services.version_fetcher import VersionMetadataFetcher
from core.utils import (
    get_pe_version,
    is_update_available,
    normalize_version_string,
    resolve_paf_metadata,
    write_trace_log,
)

logger = logging.getLogger(__name__)


class UpdateCheckWorker(QThread):
    """Checks installed application versions with bounded API concurrency."""

    MAX_WORKERS = 4
    CACHE_TTL_SECONDS = 12 * 60 * 60
    SOURCE_CONCURRENCY = {
        "github": 1,
        "chocolatey": 2,
        "scoop": 2,
    }

    app_checked = pyqtSignal(object)
    progress = pyqtSignal(int, int, str, bool)
    finished = pyqtSignal()

    def __init__(
        self,
        apps_list,
        db,
        refreshed_paf_apps=None,
        use_cache=False,
        force_refresh=False,
        diagnostics_enabled=False,
    ):
        super().__init__()
        self.apps_list = apps_list
        self.db = db
        self.fetcher = VersionMetadataFetcher()
        self.use_cache = use_cache
        self.force_refresh = force_refresh
        self.diagnostics_enabled = diagnostics_enabled
        self.refreshed_paf_apps = {
            self._normalize_app_path(app["folder"]): app
            for app in (refreshed_paf_apps or [])
            if app.get("folder")
        }

    @staticmethod
    def _normalize_app_path(path):
        return os.path.normcase(os.path.abspath(os.path.normpath(path)))

    @staticmethod
    def _request_source(app):
        source = app.get("source", "manual")
        if source == "github" and app.get("update_url", ""):
            return "github"
        if source == "chocolatey":
            return "chocolatey"
        return "scoop"

    @classmethod
    def _cache_key(cls, app):
        source = cls._request_source(app)
        if source == "github":
            repository = urlsplit(
                str(app.get("update_url", "") or "")
            ).path.strip("/")
            if repository.endswith(".git"):
                repository = repository[:-4]
            repository = repository.casefold()
            return f"github:{repository}" if repository else None

        name = str(app.get("name", "")).strip().casefold()
        if source == "chocolatey":
            name = name.replace(" ", "").replace("++", "plusplus")
        return f"{source}:{name}" if name else None

    def _fetch_app(self, app, cache_key=None, cached_result=None):
        """Resolve local metadata and fetch remote metadata without DB access."""
        name = app.get("name", "")
        source = app.get("source", "manual")
        url = app.get("update_url", "")
        install_method = app.get("install_method", "unknown")
        local_path = app.get("local_path", "")
        exe_path = app.get("exe_path", "")
        raw_db_ver = str(
            app.get("current_version") or app.get("ver") or ""
        ).strip()
        current_ver = normalize_version_string(raw_db_ver)
        homepage = app.get("homepage", "")
        resolved_local_ver = None

        logger.debug(
            f"Checking {name} (Source: {source}, "
            f"Current: {current_ver or 'unknown'})"
        )

        local_version_started = time.perf_counter()
        try:
            if install_method == "paf" and local_path and os.path.isdir(local_path):
                paf_metadata = self.refreshed_paf_apps.get(
                    self._normalize_app_path(local_path)
                )
                if paf_metadata is None:
                    paf_metadata = resolve_paf_metadata(local_path)
                if paf_metadata:
                    resolved_local_ver = normalize_version_string(
                        paf_metadata.get("version")
                    )
            elif exe_path and os.path.isfile(exe_path):
                resolved_local_ver = normalize_version_string(
                    get_pe_version(exe_path)
                )
        except Exception as error:
            logger.warning(f"Failed to resolve local version for {name}: {error}")
        local_version_duration = time.perf_counter() - local_version_started

        cache_hit = cached_result is not None
        remote_fetch_duration = 0.0
        if cache_hit:
            fetch_result = dict(cached_result)
            fetch_error = fetch_result.get("error")
        else:
            remote_fetch_started = time.perf_counter()
            try:
                fetch_result = self.fetcher.fetch(name, source, url)
                if not isinstance(fetch_result, dict):
                    raise TypeError("Version fetcher returned an invalid result")
                fetch_error = fetch_result.get("error")
            except Exception as error:
                fetch_result = {"latest_version": current_ver}
                fetch_error = str(error)
                logger.warning(
                    f"Online update check failed for {name} ({source}): {error}"
                )
            finally:
                remote_fetch_duration = (
                    time.perf_counter() - remote_fetch_started
                )

        if self.diagnostics_enabled:
            write_trace_log(
                "[UPDATER][TIMING] app check "
                f"name={name!r} source={source} cache_hit={cache_hit} "
                f"local_version_ms={local_version_duration * 1000:.1f} "
                f"remote_fetch_ms={remote_fetch_duration * 1000:.1f}"
            )

        return {
            "name": name,
            "source": source,
            "raw_db_version": raw_db_ver,
            "current_version": current_ver,
            "resolved_local_version": resolved_local_ver,
            "homepage": homepage,
            "fetch_result": fetch_result,
            "error": fetch_error,
            "cache_key": cache_key,
            "cache_hit": cache_hit,
        }

    def _persist_result(self, check_result):
        name = check_result["name"]
        current_ver = check_result["current_version"]
        raw_db_ver = check_result["raw_db_version"]
        resolved_local_ver = check_result["resolved_local_version"]
        homepage = check_result["homepage"]

        if resolved_local_ver and resolved_local_ver != raw_db_ver:
            logger.info(
                f"Detected updated local version for {name}: "
                f"{raw_db_ver} -> {resolved_local_ver}"
            )
            current_ver = resolved_local_ver
            try:
                self.db.update_current_version(name, current_ver)
            except Exception as error:
                logger.error(
                    f"Failed to update current version in DB for {name}: {error}"
                )

        fetch_result = check_result["fetch_result"]
        if fetch_result.get("server_error"):
            logger.warning(
                f"Skipping {name} database update due to remote server error: "
                f"{fetch_result.get('error', 'unknown server error')}"
            )
            self.app_checked.emit({
                "name": name,
                "source": check_result["source"],
                "current_version": current_ver,
                "latest_version": None,
                "homepage": homepage,
                "has_update": False,
                "error": (
                    check_result["error"]
                    or fetch_result.get("error")
                    or "Remote server error"
                ),
            })
            return

        latest_ver = fetch_result.get("latest_version")
        is_manual_not_found = (
            check_result["source"] == "manual"
            and "latest_version" in fetch_result
            and latest_ver is None
        )
        if fetch_result.get("homepage"):
            homepage = fetch_result.get("homepage")

        has_update = False
        latest_norm = normalize_version_string(latest_ver)
        if latest_norm is None or current_ver is None:
            latest_ver = latest_norm
        else:
            if is_update_available(current_ver, latest_norm):
                has_update = True
            latest_ver = latest_norm

        try:
            self.db.update_latest_version(name, latest_ver, homepage)
        except Exception as error:
            logger.error(f"Failed to write latest version to DB for {name}: {error}")

        if (
            self.use_cache
            and not check_result["cache_hit"]
            and check_result["cache_key"]
            and (latest_ver or is_manual_not_found)
            and not check_result["error"]
            and not fetch_result.get("error")
        ):
            try:
                if not self.db.save_cached_version(
                    check_result["cache_key"], latest_ver or "", homepage
                ):
                    logger.warning(
                        f"Version cache write failed for {name}; "
                        "the update result is still available."
                    )
            except Exception as error:
                logger.error(
                    f"Failed to cache version metadata for {name}: {error}"
                )

        self.app_checked.emit({
            "name": name,
            "source": check_result["source"],
            "current_version": current_ver,
            "latest_version": latest_ver,
            "homepage": homepage,
            "has_update": has_update,
            "error": check_result["error"],
        })

    def run(self):
        """Checks apps concurrently while serializing database writes."""
        total_apps = len(self.apps_list)
        logger.debug(f"Thread started. Processing {total_apps} apps.")
        pending_apps = deque(self.apps_list)
        active_by_source = {
            source: 0 for source in self.SOURCE_CONCURRENCY
        }
        active_cache_keys = set()
        futures = {}
        completed_count = 0
        cached_versions = {}
        cache_keys = {
            key for key in (self._cache_key(app) for app in self.apps_list) if key
        }
        if self.use_cache and not self.force_refresh and cache_keys:
            try:
                cached_versions = self.db.get_cached_versions(
                    cache_keys, self.CACHE_TTL_SECONDS
                )
            except Exception as error:
                logger.error(f"Version cache lookup failed: {error}")

        try:
            with ThreadPoolExecutor(max_workers=self.MAX_WORKERS) as executor:
                while pending_apps or futures:
                    while pending_apps and len(futures) < self.MAX_WORKERS:
                        scheduled = False
                        for _ in range(len(pending_apps)):
                            app = pending_apps.popleft()
                            source = self._request_source(app)
                            cache_key = self._cache_key(app)
                            cached_result = cached_versions.get(cache_key)
                            cache_hit = cached_result is not None
                            if cache_key and cache_key in active_cache_keys:
                                pending_apps.append(app)
                                continue
                            if (
                                cache_hit
                                or active_by_source[source]
                                < self.SOURCE_CONCURRENCY[source]
                            ):
                                future = executor.submit(
                                    self._fetch_app,
                                    app,
                                    cache_key,
                                    cached_result,
                                )
                                futures[future] = (
                                    app,
                                    source,
                                    cache_key,
                                    cache_hit,
                                )
                                if not cache_hit:
                                    active_by_source[source] += 1
                                if cache_key:
                                    active_cache_keys.add(cache_key)
                                scheduled = True
                                break
                            pending_apps.append(app)
                        if not scheduled:
                            break

                    if not futures:
                        logger.error(
                            "Update check could not schedule remaining apps."
                        )
                        break

                    completed, _ = wait(
                        futures, return_when=FIRST_COMPLETED
                    )
                    for future in completed:
                        app, source, cache_key, cache_hit = futures.pop(future)
                        if not cache_hit:
                            active_by_source[source] -= 1
                        if cache_key:
                            active_cache_keys.discard(cache_key)
                        try:
                            check_result = future.result()
                        except Exception as error:
                            logger.exception(
                                "Unexpected update task failure for %s",
                                app.get("name", ""),
                            )
                            check_result = {
                                "name": app.get("name", ""),
                                "source": app.get("source", "manual"),
                                "raw_db_version": str(
                                    app.get("current_version")
                                    or app.get("ver")
                                    or ""
                                ).strip(),
                                "current_version": normalize_version_string(
                                    app.get("current_version") or app.get("ver")
                                ),
                                "resolved_local_version": None,
                                "homepage": app.get("homepage", ""),
                                "fetch_result": {},
                                "error": str(error),
                                "cache_key": self._cache_key(app),
                                "cache_hit": False,
                            }

                        fetch_result = check_result["fetch_result"]
                        if cache_key:
                            result_for_scan = dict(fetch_result)
                            if check_result["error"]:
                                result_for_scan.setdefault(
                                    "error", check_result["error"]
                                )
                            cached_versions[cache_key] = result_for_scan

                        self._persist_result(check_result)
                        completed_count += 1
                        self.progress.emit(
                            completed_count,
                            total_apps,
                            app.get("name", ""),
                            check_result["cache_hit"],
                        )
        finally:
            self.finished.emit()

# Standard Library Imports
import logging
import os
import sqlite3
from urllib.parse import quote_plus

# Third-Party Library Imports


# Local Module Imports
from core.services.path_manager import PathManager

logger = logging.getLogger(__name__)


class ScoopAPI:
    """Handles communication with Scoop repositories via GitHub raw content and local catalog DB."""

    def __init__(self):
        # Base URLs for Scoop bucket JSON manifests
        self.buckets = {
            "main": "https://raw.githubusercontent.com/ScoopInstaller/Main/master/bucket/{}.json",
            "extras": "https://raw.githubusercontent.com/ScoopInstaller/Extras/master/bucket/{}.json"
        }
        self.catalog_db = PathManager.get_resource_path("scoop_catalog.db")
        print(
            f"[ScoopAPI] Initialized with catalog database at: {self.catalog_db}")

    @staticmethod
    def _manifest_result(data, primary_name, bucket_name):
        homepage = data.get("homepage", "")
        if isinstance(homepage, list) and homepage:
            homepage = homepage[0]
        if not homepage:
            homepage = f"https://www.google.com/search?q={quote_plus(primary_name)}"

        return {
            "name": data.get("name", primary_name),
            "version": data.get("version", "1.0"),
            "description": data.get("description", ""),
            "url": data.get("url"),
            "source": "scoop",
            "bucket": bucket_name,
            "homepage": homepage,
            "architecture": data.get("architecture"),
            "bin": data.get("bin"),
        }

    def _find_catalog_entry(self, search_terms, prefix_term=None):
        if not os.path.exists(self.catalog_db):
            return None

        try:
            conn = sqlite3.connect(self.catalog_db)
            try:
                cursor = conn.cursor()
                for search_term in search_terms:
                    term = search_term.strip()
                    cursor.execute(
                        """
                        SELECT scoop_id, bucket FROM apps
                        WHERE user_friendly_name LIKE ? OR scoop_id LIKE ?
                        LIMIT 1
                        """,
                        (term, term),
                    )
                    result = cursor.fetchone()
                    if result:
                        return result

                if prefix_term:
                    cursor.execute(
                        """
                        SELECT scoop_id, bucket FROM apps
                        WHERE user_friendly_name LIKE ? OR scoop_id LIKE ?
                        ORDER BY LENGTH(user_friendly_name) ASC
                        LIMIT 1
                        """,
                        (prefix_term, prefix_term),
                    )
                    return cursor.fetchone()
            finally:
                conn.close()
        except sqlite3.Error as error:
            logger.error(f"Error querying scoop_catalog.db: {error}")
        return None

    def _fetch_manifest(self, requests, scoop_id, bucket_name, primary_name):
        bucket_url = self.buckets.get(bucket_name)
        if not bucket_url:
            logger.warning(
                f"Unknown Scoop bucket '{bucket_name}' for {primary_name}."
            )
            return None

        url = bucket_url.format(scoop_id)
        try:
            response = requests.get(url, timeout=5)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as error:
            logger.error(
                f"Server is down or unreachable for Scoop "
                f"({primary_name} / {scoop_id}): {error}"
            )
            return "SERVER_ERROR"
        except requests.RequestException as error:
            logger.error(
                f"Network error while searching for {primary_name} "
                f"({scoop_id}): {error}"
            )
            return None

        if response.status_code != 200:
            return None

        try:
            data = response.json()
        except (requests.RequestException, ValueError) as error:
            logger.error(
                f"Invalid Scoop manifest for {primary_name} "
                f"({scoop_id}): {error}"
            )
            return None
        if not isinstance(data, dict):
            return None

        return self._manifest_result(data, primary_name, bucket_name)

    def search_app(self, app_name):
        """
        Searches for an application in Scoop buckets.
        Accepts either a string or a list of candidate names.
        Returns metadata dictionary or None.
        """
        import requests  # Staying here for fast startup, as requests is only used in this method

        # Normalize input parameter into a candidates list at the very beginning
        if isinstance(app_name, list):
            candidates = [c for c in app_name if c]
        elif isinstance(app_name, str) and app_name.strip():
            candidates = [app_name.strip()]
        else:
            candidates = []

        if not candidates:
            return None

        primary_name = candidates[0]
        slugs = []
        base_name = candidates[0].lower().strip().replace("+", "plus")

        slugs.append(base_name.replace(" ", "-").replace("_", "-"))
        slugs.append(base_name.replace(
            "-", "").replace("_", "").replace(" ", ""))
        noise_words = [
            "portable", "community", "edition", "desktop",
            "free", "installer", "setup", "win32", "win64", "x64", "x86"
        ]
        clean_words_str = base_name
        for word in noise_words:
            clean_words_str = clean_words_str.replace(word, "")

        clean_words_str = clean_words_str.strip("-_ ")
        if clean_words_str:
            slugs.append(clean_words_str.replace(" ", "-").replace("_", "-"))
            slugs.append(clean_words_str.replace(
                "-", "").replace("_", "").replace(" ", ""))

        unique_slugs = []
        for s in slugs:
            if s and s not in unique_slugs:
                unique_slugs.append(s)

        db_search_terms = []
        for candidate in candidates:
            if candidate and candidate not in db_search_terms:
                db_search_terms.append(candidate)
        for slug in unique_slugs:
            if slug and slug not in db_search_terms:
                db_search_terms.append(slug)

        # Exact local catalog matches avoid guessing and probing remote slugs.
        exact_match = self._find_catalog_entry(db_search_terms)
        if exact_match:
            db_scoop_id, db_bucket = exact_match
            logger.info(
                f"[CATALOG] Successful mapping for '{primary_name}' -> "
                f"ID: '{db_scoop_id}' in bucket '{db_bucket}'."
            )
            mapped_result = self._fetch_manifest(
                requests, db_scoop_id, db_bucket, primary_name
            )
            if mapped_result == "SERVER_ERROR":
                return mapped_result
            if mapped_result:
                return mapped_result

        # Fall back to the existing online slug guesses when no exact catalog
        # match exists or its mapped manifest is unavailable.
        for slug in unique_slugs:
            for bucket_name, url_template in self.buckets.items():
                result = self._fetch_manifest(
                    requests, slug, bucket_name, primary_name
                )
                if result == "SERVER_ERROR":
                    return result
                if result:
                    logger.info(
                        f"Found {primary_name} (slug: '{slug}') "
                        f"in bucket '{bucket_name}'."
                    )
                    return result

        # Keep the existing fuzzy prefix mapping as the final fallback so an
        # approximate local match cannot override a direct online match.
        print(f"\n--- [SCOOP DEBUG] ---")
        print(f"--> Incoming DB Candidates: {db_search_terms}")
        root_term = candidates[0].strip() + "%"
        print(f"--> Attempting Stage 2 prefix search with: '{root_term}'")
        prefix_match = self._find_catalog_entry([], root_term)
        if prefix_match:
            print(
                f"--> DB Match found at Stage 2 for prefix "
                f"'{root_term}': {prefix_match}"
            )
        print(f"---------------------\n")

        if prefix_match:
            db_scoop_id, db_bucket = prefix_match
            logger.info(
                f"[CATALOG] Successful mapping for '{primary_name}' -> "
                f"ID: '{db_scoop_id}' in bucket '{db_bucket}'."
            )
            mapped_result = self._fetch_manifest(
                requests, db_scoop_id, db_bucket, primary_name
            )
            if mapped_result == "SERVER_ERROR":
                return mapped_result
            if mapped_result:
                return mapped_result

        logger.warning(f"Application '{primary_name}' not found in Scoop.")
        return None

"""Kaartdijin Boodja Publisher Stale Scratch Directory Cleanup."""


# Standard
import logging
import os
import pathlib
import shutil
import time

# Third-Party
from django import conf
import decouple

# Local
from govapp.apps.publisher.models.geoserver_queues import GeoServerQueue


# Logging
log = logging.getLogger(__name__)


class StaleTmpDirCleaner:
    """Removes old scratch directories that conversions left in GIS_TMP_DIR."""

    def cleanup(self) -> None:
        """Deletes top-level tmp* directories in GIS_TMP_DIR that are old and no longer used.

        Only gis.conversions writes to GIS_TMP_DIR, always into a tempfile.mkdtemp()
        directory, and no conversion runs for days. A directory still used by a GeoServer
        queue item (converted_file_path) is kept: kb_geoserver_manager may still download it.
        """
        gis_tmp_dir = pathlib.Path(decouple.config("GIS_TMP_DIR", default="/app/tmp"))
        threshold_days = conf.settings.STALE_TMP_DIR_AGE_DAYS
        threshold_seconds = threshold_days * 86400
        now = time.time()

        if not gis_tmp_dir.is_dir():
            log.warning(f"GIS_TMP_DIR [{gis_tmp_dir}] does not exist; nothing to clean up")
            return

        in_use = {
            os.path.normpath(os.path.dirname(path))
            for path in GeoServerQueue.objects.exclude(converted_file_path__isnull=True)
            .exclude(converted_file_path="")
            .values_list("converted_file_path", flat=True)
        }

        log.info(
            f"Scanning [{gis_tmp_dir}] for stale scratch directories "
            f"(threshold: {threshold_days} day(s), {len(in_use)} directory(ies) used by the GeoServer queue)"
        )

        removed = failed = 0
        for entry in os.scandir(gis_tmp_dir):
            if not entry.name.startswith("tmp") or not entry.is_dir(follow_symlinks=False):
                continue
            if os.path.normpath(entry.path) in in_use:
                continue
            try:
                age_seconds = now - entry.stat(follow_symlinks=False).st_mtime
            except OSError as e:
                log.warning(f"Could not stat [{entry.path}]: {e}")
                continue
            if age_seconds < threshold_seconds:
                continue
            shutil.rmtree(entry.path, ignore_errors=True)
            if os.path.exists(entry.path):
                failed += 1
                log.warning(f"Could not fully remove the stale scratch directory: [{entry.path}]")
            else:
                removed += 1

        log.info(f"Stale scratch directory cleanup finished: {removed} removed, {failed} failed")

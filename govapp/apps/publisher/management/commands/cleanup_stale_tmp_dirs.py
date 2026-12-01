"""Kaartdijin Boodja Publisher Cleanup Stale Scratch Directories Management Command."""


# Third-Party
from django.core.management import base

# Local
from govapp.apps.publisher import stale_tmp_cleanup

# Typing
from typing import Any


class Command(base.BaseCommand):
    """Cleanup Stale Scratch Directories Management Command."""
    # Help string
    help = "Deletes old scratch directories in GIS_TMP_DIR that no GeoServer queue item uses"  # noqa: A003

    def handle(self, *args: Any, **kwargs: Any) -> None:
        """Handles the management command functionality."""
        # Display information
        self.stdout.write("Cleaning up stale scratch directories")

        # Go!
        stale_tmp_cleanup.StaleTmpDirCleaner().cleanup()

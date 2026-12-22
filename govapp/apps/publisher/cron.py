"""Kaartdijin Boodja Publisher Django Application Cron Jobs."""


# Standard
import logging

# Third-Party
from django import conf
from django.core import management
import django_cron

from govapp.apps.publisher.models.publish_channels import GeoServerPublishChannel


# Logging
log = logging.getLogger(__name__)

class PublishGeoServerQueueCronJob(django_cron.CronJobBase):
    """Cron Job for publishing Geoserver queue."""
    schedule = django_cron.Schedule(run_every_mins=conf.settings.PUBLISH_GEOSERVER_QUEUE_PERIOD_MINS)
    code = "govapp.publisher.geoserver_execute_queue"

    def do(self) -> None:
        """Excute items in the geoserver queue."""
        log.info("Publish GeoServerQueue cron job triggered, running...")

        # Run Management Command
        management.call_command("geoserver_execute_queue")


class GeoServerLayerHealthcheckCriticalCronJob(django_cron.CronJobBase):
    schedule = django_cron.Schedule(run_every_mins=conf.settings.GEOSERVER_LAYER_HEALTH_CHECK_CRITICAL_PERIOD_MINS)
    # django-cron stores the code in a 64-character column, so a code must not be longer than 64 characters
    code = 'geoserver.publisher.layer_health_check_critical'

    def do(self):
        log.info("Geoserver layer healthcheck (critical) cron job triggered, running...")

        # Run Management Command
        management.call_command("geoserver_layer_health_check", level="critical")


class GeoServerLayerHealthcheckBusinessHoursCronJob(django_cron.CronJobBase):
    schedule = django_cron.Schedule(run_every_mins=conf.settings.GEOSERVER_LAYER_HEALTH_CHECK_BUSINESS_HOURS_PERIOD_MINS)
    code = 'geoserver.publisher.layer_health_check_business_hours'

    def do(self):
        log.info("Geoserver layer healthcheck (business hours) cron job triggered, running...")

        # Run Management Command
        management.call_command("geoserver_layer_health_check", level="business_hours")


class GeoServerLayerHealthcheckNonCriticalCronJob(django_cron.CronJobBase):
    schedule = django_cron.Schedule(run_at_times=conf.settings.GEOSERVER_LAYER_HEALTH_CHECK_NON_CRITICAL_TIMES)
    code = 'geoserver.publisher.layer_health_check_non_critical'

    def do(self):
        log.info("Geoserver layer healthcheck (non critical) cron job triggered, running...")

        # Run Management Command
        management.call_command("geoserver_layer_health_check", level="non_critical")


class GeoServerLayerHealthcheckRequestedCronJob(django_cron.CronJobBase):
    """Checks the layers queued with the "Check again soon" button on the Layer Health page."""
    schedule = django_cron.Schedule(run_every_mins=conf.settings.GEOSERVER_LAYER_HEALTH_CHECK_REQUESTED_PERIOD_MINS)
    code = 'geoserver.publisher.layer_health_check_requested'

    def do(self):
        log.info("Geoserver layer healthcheck (requested) cron job triggered, running...")

        # Run Management Command
        management.call_command("geoserver_layer_health_check", requested=True)


class GeoServerSyncLayersCronJob(django_cron.CronJobBase):  # layers
    schedule = django_cron.Schedule(run_every_mins=conf.settings.GEOSERVER_SYNC_LAYERS_PERIOD_MINS)
    code = 'geoserver.publisher.geoserver_sync_layers_cron_job'

    def do(self):
        log.info("Sync geoserver layers cron job triggered, running...")

        # Run Management Command
        management.call_command("geoserver_sync_layers")


class GeoServerSyncRulesCronJob(django_cron.CronJobBase):  # rules
    schedule = django_cron.Schedule(run_every_mins=conf.settings.GEOSERVER_SYNC_RULES_PERIOD_MINS)
    code = 'geoserver.publisher.geoserver_sync_rules_cron_job'

    def do(self):
        log.info("Sync geoserver rules cron job triggered, running...")

        # Run Management Command
        management.call_command("geoserver_sync_rules")


class PublishGeoServerReadyToPublishCronJob(django_cron.CronJobBase):
    """Cron Job for Phase 2 of GeoServer publishing.

    Picks up READY_TO_PUBLISH items (i.e. files that kb_geoserver_manager has
    placed on the shared Docker volume) and configures the GeoServer
    datastore/layer using the file path on the volume.
    """

    schedule = django_cron.Schedule(
        run_every_mins=conf.settings.PUBLISH_GEOSERVER_QUEUE_PERIOD_MINS
    )
    code = "govapp.publisher.geoserver_execute_ready_to_publish"

    def do(self) -> None:
        log.info("PublishGeoServerReadyToPublishCronJob triggered, running...")
        management.call_command("geoserver_execute_ready_to_publish")


class StaleTmpDirsCleanupCronJob(django_cron.CronJobBase):
    """Cron Job to remove old scratch directories that conversions left in GIS_TMP_DIR."""
    schedule = django_cron.Schedule(run_every_mins=conf.settings.STALE_TMP_CLEANUP_PERIOD_MINS)
    code = "govapp.publisher.cleanup_stale_tmp_dirs"

    def do(self) -> None:
        """Perform the Cleanup Stale Scratch Directories Cron Job."""
        log.info("Cleanup Stale Scratch Directories cron job triggered, running...")
        management.call_command("cleanup_stale_tmp_dirs")

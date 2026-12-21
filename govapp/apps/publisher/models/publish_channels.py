"""Kaartdijin Boodja Publisher Django Application Publish Channel Models."""


# Standard
import logging
import pathlib
import shutil
import os
import ftplib
import time
from typing import Optional

# Third-Party
from django import conf
from django.db import models
from django.core import exceptions
from django.utils import timezone
import httpx
import reversion
from django.template import Template, Context
from django.core.validators import MinValueValidator
from datetime import datetime

# Local
from govapp import gis
from govapp.apps.publisher.models.geoserver_pools import GeoServerPool
from govapp.common import azure
from govapp.common import mixins
from govapp.common import sharepoint
from govapp.apps.publisher.models import publish_entries
from govapp.apps.publisher.models import workspaces
from govapp.gis.geoserver import geoserverWithCustomCreds


# Logging
log = logging.getLogger(__name__)


def remove_publish_scratch_dirs(publish_directory: dict) -> None:
    """Removes the scratch directories that one gis.conversions.to_*() call created.

    uncompressed_filepath is a scratch directory (tempfile.mkdtemp). Shapefile and
    GeoDatabase conversions also return compressed_filepath: a zip inside its own
    scratch directory. Both are safe to remove once the publish attempt is done.

    Args:
        publish_directory (dict): Dictionary returned by the conversion function.
    """
    scratch_dirs = [publish_directory.get('uncompressed_filepath')]
    compressed_filepath = publish_directory.get('compressed_filepath')
    if compressed_filepath:
        scratch_dirs.append(pathlib.Path(compressed_filepath).parent)
    for scratch_dir in scratch_dirs:
        if scratch_dir and os.path.isdir(scratch_dir):
            shutil.rmtree(scratch_dir, ignore_errors=True)


class PublishChannelFrequency(models.IntegerChoices):
    """Enumeration for a Publish Channel Frequency."""
    ON_CHANGE = 1


class CDDPPublishChannelMode(models.IntegerChoices):
    """Enumeration for a CDDP Publish Channel Mode."""
    AZURE = 1
    AZURE_AND_SHAREPOINT = 2


class CDDPPublishChannelFormat(models.IntegerChoices):
    """Enumeration for a Publish Channel Format."""
    GEOPACKAGE = 1
    SHAPEFILE = 2
    GEODATABASE = 3
    GEOJSON = 4

class FTPPublishChannelFormat(models.IntegerChoices):
    """Enumeration for a Publish Channel Format."""
    GEOPACKAGE = 1
    SHAPEFILE = 2
    GEODATABASE = 3
    GEOJSON = 4


@reversion.register()
class CDDPPublishChannel(mixins.RevisionedMixin):
    """Model for a CDDP Publish Channel."""
    
    name = models.TextField(blank=True, null=True, default='')
    #description = models.TextField(blank=True)    
    published_at = models.DateTimeField(blank=True, null=True)
    format = models.IntegerField(choices=CDDPPublishChannelFormat.choices)  # noqa: A003
    mode = models.IntegerField(choices=CDDPPublishChannelMode.choices)
    frequency = models.IntegerField(choices=PublishChannelFrequency.choices)
    path = models.TextField()
    xml_path = models.TextField(blank=True, null=True)
    publish_entry = models.ForeignKey(
        # publish_entries.PublishEntry,
        'PublishEntry',
        related_name="cddp_channels",
        on_delete=models.CASCADE,
    )

    class Meta:
        """CDDP Publish Channel Model Metadata."""
        verbose_name = "CDDP Publish Channel"
        verbose_name_plural = "CDDP Publish Channels"

    def __str__(self) -> str:
        """Provides a string representation of the object.

        Returns:
            str: Human readable string representation of the object.
        """
        # Generate String and Return
        return f"{self.name}"

    def publish(self, symbology_only: bool = False) -> None:
        """Publishes the Catalogue Entry to this channel if applicable.

        Args:
            symbology_only (bool): Whether to publish symbology only.
        """
        # Log
        log.info(f"Attempting to publish '{self.publish_entry}' to channel '{self}'")

        # Check Symbology Only Flag
        if symbology_only:
            # Log
            log.info(f"Skipping due to {symbology_only=}")

            # Exit Early
            return

        # Check Mode
        match self.mode:
            case CDDPPublishChannelMode.AZURE:
                # Publish only to Azure
                self.publish_azure()

            case CDDPPublishChannelMode.AZURE_AND_SHAREPOINT:
                # Publish to Azure and Sharepoint
                self.publish_azure()
                self.publish_sharepoint()

        # Update Published At
        publish_time = timezone.now()
        self.publish_entry.published_at = publish_time
        self.publish_entry.save()
        self.published_at = publish_time
        self.save()

    def publish_azure(self) -> None:
        """Publishes the Catalogue Entry to Azure if applicable."""
        log.info(f"Publishing CDDPPublishChannel obj: [{self}] to Azure...")
       
        filepath = pathlib.Path(self.publish_entry.catalogue_entry.active_layer.file)
        log.info(f'active_layer filepath: [{filepath}]')

        # Select Conversion Function
        match self.format:
            case CDDPPublishChannelFormat.GEOPACKAGE:
                function = gis.conversions.to_geopackage
            case CDDPPublishChannelFormat.SHAPEFILE:
                function = gis.conversions.to_shapefile
            case CDDPPublishChannelFormat.GEODATABASE:
                function = gis.conversions.to_geodatabase
            case CDDPPublishChannelFormat.GEOJSON:
                function = gis.conversions.to_geojson

        publish_directory = function(
            filepath=filepath,
            layer=self.publish_entry.name,
            catalogue_name=self.publish_entry.catalogue_entry.name,
            export_method='cddp'
        )

        try:
            # # Construct Path
            output_path = pathlib.Path(conf.settings.AZURE_OUTPUT_SYNC_DIRECTORY + os.path.sep + self.path)
            if not os.path.exists(output_path):
                os.makedirs(output_path)

            geodb_dir = ""
            if self.format == CDDPPublishChannelFormat.GEODATABASE:
                file_names_geodb = os.listdir(publish_directory['uncompressed_filepath'])
                if len(file_names_geodb) == 1:
                    geodb_dir = file_names_geodb[0]

            file_names = os.listdir(pathlib.Path(str(publish_directory['uncompressed_filepath']) + os.path.sep + str(geodb_dir)))
            for file_name in file_names:            
                new_output_path = os.path.join(output_path,file_name)
                if self.format == CDDPPublishChannelFormat.GEODATABASE:
                    if len(new_output_path) > 0:
                        if os.path.isdir(new_output_path):
                            shutil.rmtree(pathlib.Path(new_output_path))
                        if os.path.isfile(new_output_path):
                            os.remove(new_output_path)   

                else:
                    if os.path.isfile(new_output_path):
                        os.remove(new_output_path)
                source_path = os.path.join(pathlib.Path(str(publish_directory['uncompressed_filepath']) + os.path.sep + str(geodb_dir)), file_name)
                destination_path = os.path.join(output_path, file_name)
                shutil.copyfile(source_path, destination_path)
                os.unlink(source_path)

            if self.format == CDDPPublishChannelFormat.GEODATABASE:
                # Copy XML from orignal spatial archive.
                xml_file = pathlib.Path(str(publish_directory['filepath_before_flatten']) + os.path.sep + self.name + ".xml")
                if os.path.isfile(xml_file):
                    xml_output_path = pathlib.Path(conf.settings.AZURE_OUTPUT_SYNC_DIRECTORY)
                    if self.xml_path:
                        xml_output_path = xml_output_path.joinpath(self.xml_path)
                    log.info(f'Copy xml_file: [{xml_file}] to xml_output_path: [{xml_output_path}].')
                    shutil.copy(xml_file, xml_output_path)
        finally:
            remove_publish_scratch_dirs(publish_directory)

    def publish_sharepoint(self) -> None:
        """Publishes the Catalogue Entry to SharePoint if applicable."""
        # Log
        log.info(f"Publishing '{self}' to SharePoint")

        # Retrieve the Layer File from Storage
        filepath = pathlib.Path(self.publish_entry.catalogue_entry.active_layer.file)  

        # Select Conversion Function
        match self.format:
            case CDDPPublishChannelFormat.GEOPACKAGE:
                function = gis.conversions.to_geopackage
            case CDDPPublishChannelFormat.SHAPEFILE:
                function = gis.conversions.to_shapefile
            case CDDPPublishChannelFormat.GEODATABASE:
                function = gis.conversions.to_geodatabase
            case CDDPPublishChannelFormat.GEOJSON:
                function = gis.conversions.to_geojson

        # Convert Layer to Chosen Format
        publish_directory = function(
            filepath=filepath,
            layer=self.publish_entry.catalogue_entry.metadata.name,
            catalogue_name=self.publish_entry.catalogue_entry.name,
            export_method='cddp'
        )    

        try:
            geodb_dir = ""
            if self.format == CDDPPublishChannelFormat.GEODATABASE:
                file_names_geodb = os.listdir(publish_directory['uncompressed_filepath'])
                if len(file_names_geodb) == 1:
                    geodb_dir = file_names_geodb[0]

            # Push to Sharepoint
            file_names = os.listdir(os.path.join(publish_directory['uncompressed_filepath'],geodb_dir))        
            for file_name in file_names:            
                new_output_path = os.path.join(conf.settings.SHAREPOINT_OUTPUT_PUBLISH_AREA,self.path,file_name)            
                sharepoint.sharepoint_output().put(
                    path=new_output_path,
                    contents=pathlib.Path(os.path.join(publish_directory['uncompressed_filepath'],geodb_dir,file_name)).read_bytes(),
                )

            if self.format == CDDPPublishChannelFormat.GEODATABASE:
                # Copy XML from orignal spatial archive.
                if len(self.xml_path) > 1:
                    xml_file = pathlib.Path(str(publish_directory['filepath_before_flatten']) + os.path.sep + self.name + ".xml")
                    print (xml_file)
                    if os.path.isfile(xml_file):
                        new_output_path = os.path.join(conf.settings.SHAREPOINT_OUTPUT_PUBLISH_AREA,self.xml_path,self.name + ".xml")            
                        sharepoint.sharepoint_output().put(
                            path=new_output_path,
                            contents=pathlib.Path(os.path.join(xml_file)).read_bytes(),
                        )
        finally:
            remove_publish_scratch_dirs(publish_directory)


class GeoServerPublishChannelMode(models.IntegerChoices):
    """Enumeration for a GeoServer Publish Channel Mode."""
    WMS = 1
    WMS_AND_WFS = 2


class StoreType(models.IntegerChoices):
    GEOPACKAGE = 1, 'GeoPackage'
    GEOTIFF = 2, 'GeoTiff'


class HealthCheckLevel(models.IntegerChoices):
    """How often the layer health check checks a channel (see the GEOSERVER_LAYER_HEALTH_CHECK_* settings)."""
    CRITICAL = 1, 'Critical'
    BUSINESS_HOURS = 2, 'Business Hours'
    NON_CRITICAL = 3, 'Non Critical'


class GeoServerPublishChannelManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().select_related('workspace', 'publish_entry', 'geoserver_pool')


@reversion.register()
class GeoServerPublishChannel(mixins.RevisionedMixin):
    """Model for a GeoServer Publish Channel."""
    #name = models.TextField()
    #description = models.TextField(blank=True)
    description = models.TextField(blank=True)
    published_at = models.DateTimeField(blank=True, null=True)
    mode = models.IntegerField(choices=GeoServerPublishChannelMode.choices)
    frequency = models.IntegerField(choices=PublishChannelFrequency.choices)
    workspace = models.ForeignKey(
        workspaces.Workspace,
        related_name="publish_channels",
        on_delete=models.PROTECT,
    )
    # publish_entry = models.OneToOneField(
    publish_entry = models.ForeignKey(  # We want 1toM relation between publish_entry and geoserver_pool.  That's why changing this relation from 1to1 to 1toM.
        # publish_entries.PublishEntry,
        'PublishEntry',
        # related_name="geoserver_channel",
        related_name="geoserver_channels",
        on_delete=models.CASCADE,
    )
    srs = models.CharField(null=True, blank=True, max_length=500)
    active = models.BooleanField(null=True, blank=True, default=True)  # When active=False, the layer on the geoserver will be deleted
    override_bbox = models.BooleanField(default=False)
    native_crs = models.CharField(null=True, blank=True, max_length=500)    # will become required, if overried_box is True
    nbb_minx = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    nbb_maxx = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    nbb_miny = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    nbb_maxy = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    nbb_crs = models.CharField(null=True, blank=True, max_length=500)   # will become required, if overried_box is True
    llb_minx = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    llb_maxx = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    llb_miny = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    llb_maxy = models.CharField(null=True, blank=True, max_length=500)  # will become required, if overried_box is True
    llb_crs = models.CharField(null=True, blank=True, max_length=500)   # will become required, if overried_box is True
    geoserver_pool = models.ForeignKey(  # We want to select the destination geoserver_pools rather than sending the layers to all the geoserver_pools.
        GeoServerPool,
        null=True, 
        blank=True,
        on_delete=models.SET_NULL,
    )
    store_type = models.IntegerField(choices=StoreType.choices, default=StoreType.GEOPACKAGE)
    # Cached layer
    create_cached_layer = models.BooleanField(default=True, blank=True)
    expire_server_cache_after_n_seconds = models.IntegerField(default=300, null=False, blank=False)  # meaningfull only if create_cached_layer is True
    expire_client_cache_after_n_seconds = models.IntegerField(default=60, null=False, blank=False)  # meaningfull only if create_cached_layer is True
    # GeoPackage Memory Map Size (MB)
    gpkg_memory_map_size = models.IntegerField(
        verbose_name="GeoPackage Memory Map Size (MB)",
        null=True,
        blank=True,
        help_text=(
            "Optional. The memory map size in Megabytes (MB) for this GeoPackage data store. "
            "Leave blank to use the GeoServer default."
        ),
        validators=[
            MinValueValidator(0)
        ]
    )
    health_check_level = models.IntegerField(
        choices=HealthCheckLevel.choices,
        default=HealthCheckLevel.NON_CRITICAL,
        help_text="How often the layer health check checks this layer.",
    )

    objects = GeoServerPublishChannelManager()

    class Meta:
        """GeoServer Publish Channel Model Metadata."""
        verbose_name = "GeoServer Publish Channel"
        verbose_name_plural = "GeoServer Publish Channels"
        # unique_together = ('publish_entry', 'geoserver_pool',)

    def clean(self):
        if not self.override_bbox:
            return
        if self._has_null(self.native_crs, 
                           self.nbb_minx, self.nbb_maxx, self.nbb_miny, self.nbb_maxy, self.nbb_crs,
                           self.llb_minx, self.llb_maxx, self.llb_miny, self.llb_maxy, self.llb_crs):
            raise exceptions.ValidationError("If override_bbox is True, every related fields must be filled.")
        
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def _has_null(*args):
        for arg in args:
            if arg is None:
                return True
        return False
        
    def __str__(self) -> str:
        """Provides a string representation of the object.

        Returns:
            str: Human readable string representation of the object.
        """
        # Generate String and Return
        return f"{self.id}: {self.publish_entry.name}"

    @property
    def name(self) -> str:
        return self.publish_entry.name

    @property
    def layer_name_with_workspace(self) -> str:
        if self.workspace:
            return f"{self.workspace.name}:{self.name}"
        return self.name

    def publish(self, symbology_only: bool = False) -> None:
        """Publishes the Catalogue Entry to this channel if applicable.

        Args:
            symbology_only (bool): Whether to publish symbology only.
        """
        # Log
        log.info(f"Attempting to publish [{self.publish_entry}] to the geoserver: [{self.geoserver_pool.url}]...")

        geoserver_obj = geoserverWithCustomCreds(self.geoserver_pool.url, self.geoserver_pool.username, self.geoserver_pool.password)

        # Publish Symbology
        self.publish_geoserver_symbology(geoserver=geoserver_obj)

        # Check Symbology Only Flag
        if symbology_only:
            log.info(f"Skipping publishing layer due to {symbology_only=}")
            return

        self.publish_geoserver_layer(geoserver=geoserver_obj)

        # Update Published At
        publish_time = timezone.now()
        self.publish_entry.published_at = publish_time
        self.publish_entry.save()
        self.published_at = publish_time
        self.save()

    def convert_layer(self) -> pathlib.Path:
        """Converts the source layer file and returns the path to the file ready for transfer.

        For GEOPACKAGE: performs the conversion and returns the converted .gpkg file path.
        For GEOTIFF: returns the original source file path (no conversion needed).

        Returns:
            pathlib.Path: Path to the file to be transferred to the shared volume.

        Raises:
            FileNotFoundError: If the catalogue entry has no active layer, or the GeoTIFF file is missing.
            ValueError: If the store_type is unknown.
        """
        if not self.publish_entry.catalogue_entry.active_layer:
            msg = f'CatalogueEntry: [{self.publish_entry.catalogue_entry}] does not have an active_layer.'
            log.error(msg)
            raise FileNotFoundError(msg)

        filepath = pathlib.Path(self.publish_entry.catalogue_entry.active_layer.file)

        if self.store_type == StoreType.GEOPACKAGE:
            log.info(f"Converting [{filepath}] to GeoPackage...")
            geopackage = gis.conversions.to_geopackage(
                filepath=filepath,
                layer=self.publish_entry.catalogue_entry.metadata.name,
                catalogue_name=self.publish_entry.catalogue_entry.name,
                export_method='geoserver'
            )
            return pathlib.Path(geopackage['full_filepath'])
        elif self.store_type == StoreType.GEOTIFF:
            if not filepath.is_file():
                raise FileNotFoundError(f'GeoTIFF file not found: [{filepath}]')
            log.info(f"Store type is GEOTIFF; using original file: [{filepath}]")
            return filepath
        else:
            raise ValueError(f'Unknown store_type: [{self.store_type}]')

    def publish_geoserver_symbology(self, geoserver: gis.geoserver.GeoServer) -> None:
        """Publishes the Symbology to GeoServer if applicable."""
        # Log
        log.info(f"Attempting to publish the style of the CatalogueEntry: [{self.publish_entry.catalogue_entry}] to GeoServer: [{geoserver.service_url}]...")

        if hasattr(self.publish_entry.catalogue_entry, 'symbology'):
            # Publish Style to GeoServer
            symbology = self.publish_entry.catalogue_entry.symbology
            log.info(f'Symbology: [{symbology}] found in the CatalogueEntry: [{self.publish_entry.catalogue_entry}]')

            style_uploaded = geoserver.upload_style(
                workspace=self.workspace.name,
                style_name=symbology.name,
                new_sld=symbology.sld,
                use_raw=symbology.use_raw
            )
        else:
            log.info(f'CatalogueEntry: [{self.publish_entry.catalogue_entry}] does not have Symbology.')

    def publish_geoserver_layer(self, geoserver: gis.geoserver.GeoServer) -> None:
        """Publishes the Catalogue Entry to GeoServer if applicable.

        Args:
            wms (bool): Whether to enable WMS capabilities.
            wfs (bool): Whether to enable WFS capabilities.
        """
        # Log
        log.info(f"Publishing '[{self.publish_entry.catalogue_entry}]' (Layer) to the GeoServer: [{geoserver.service_url}]...")
        
        if not self.publish_entry.catalogue_entry.active_layer:
            msg = f'CatalogueEntry: [{self.publish_entry.catalogue_entry}] does not have an active_layer.  Nothing to publish.'
            log.error(msg)
            raise FileNotFoundError(msg)

        filepath = pathlib.Path(self.publish_entry.catalogue_entry.active_layer.file) 
 
        if self.store_type == StoreType.GEOPACKAGE:
            # Convert Layer to GeoPackage
            geopackage = gis.conversions.to_geopackage(
                filepath=filepath,
                layer=self.publish_entry.catalogue_entry.metadata.name,
                catalogue_name=self.publish_entry.catalogue_entry.name,
                export_method='geoserver'
            )
                
            # Push Layer to GeoServer
            geoserver.upload_geopackage(
                workspace=self.workspace.name,
                layer=self.publish_entry.catalogue_entry.metadata.name,
                filepath=geopackage['full_filepath'],
                memory_map_size=self.gpkg_memory_map_size
            )
        elif self.store_type == StoreType.GEOTIFF:
            workspace_name = self.workspace.name
            layer_name = self.publish_entry.catalogue_entry.metadata.name
            geoserver.upload_tif(
                workspace=workspace_name,
                layer=layer_name,
                filepath=filepath,
            )
            # Once uploaded, create a layer for the coverage store
            geoserver.create_layer_from_coveragestore(workspace_name, layer_name)
        else:
            log.warning(f'Unknown store_type: [{self.store_type}].')

        # Set Style to the layer
        style_name = self.publish_entry.catalogue_entry.symbology.name if hasattr(self.publish_entry.catalogue_entry, 'symbology') and self.publish_entry.catalogue_entry.symbology.name and self.publish_entry.catalogue_entry.symbology.sld else 'generic'
        geoserver.set_default_style_to_layer(
            style_name=style_name,
            workspace_name=self.workspace.name,
            layer_name=self.publish_entry.catalogue_entry.metadata.name,
        )


@reversion.register()
class FTPServer(mixins.RevisionedMixin):
    """Model for a GeoServer Publish Channel."""
    name = models.CharField(null=True, blank=True, max_length=1024)
    host = models.CharField(null=True, blank=True, max_length=1024)
    username = models.CharField(null=True, blank=True, max_length=500)
    password = models.CharField(null=True, blank=True, max_length=500)
    enabled = models.BooleanField(default=True)
    created = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.name


@reversion.register()
class FTPPublishChannel(mixins.RevisionedMixin):
    """Model for a GeoServer Publish Channel."""
    name = models.CharField(null=True, blank=True, max_length=1024)
    ftp_server = models.ForeignKey(
        FTPServer,
        related_name="publish_channels_ftp_server",
        on_delete=models.CASCADE,
        null=True, 
        blank=True,
    )  
    publish_entry = models.ForeignKey(
        # publish_entries.PublishEntry,
        'PublishEntry',
        related_name="ftp_channels",
        on_delete=models.CASCADE,
        null=True, 
        blank=True,        
    )
    format = models.IntegerField(choices=FTPPublishChannelFormat.choices) 
    frequency = models.IntegerField(choices=PublishChannelFrequency.choices)
    path = models.CharField(null=True, blank=True, max_length=2048)
    published_at = models.DateTimeField(blank=True, null=True)
    created = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.name
    

    def publish(self, symbology_only: bool = False) -> None:
        """Publishes the Catalogue Entry to this channel if applicable.

        Args:
            symbology_only (bool): Whether to publish symbology only.
        """
        # Log
        log.info(f"Attempting to ftp publish '{self.publish_entry}' to channel '{self}'")

        # Check Symbology Only Flag
        if symbology_only:
            # Log
            log.info(f"Skipping due to {symbology_only=}")

            # Exit Early
            return

        self.publish_ftp()
        
        # Update Published At
        publish_time = timezone.now()
        self.publish_entry.published_at = publish_time
        self.publish_entry.save()
        self.published_at = publish_time
        self.save()

    def publish_ftp(self) -> None:
        """Publishes the Catalogue Entry to FTP. """
        # Log
        log.info(f"Publishing '{self}' to FTP - Preparing")
        
        # Retrieve the Layer File from Storage
        # filepath = sharepoint.sharepoint_input().get_from_url(
        #     url=self.publish_entry.catalogue_entry.active_layer.file,
        # )
        filepath = pathlib.Path(self.publish_entry.catalogue_entry.active_layer.file)        

        # Select Conversion Function
        match self.format:
            case CDDPPublishChannelFormat.GEOPACKAGE:
                function = gis.conversions.to_geopackage
            case CDDPPublishChannelFormat.SHAPEFILE:
                function = gis.conversions.to_shapefile
            case CDDPPublishChannelFormat.GEODATABASE:
                function = gis.conversions.to_geodatabase
            case CDDPPublishChannelFormat.GEOJSON:
                function = gis.conversions.to_geojson

        t = Template(self.name)
        c = Context({"date_time": datetime.now()})
        generated_template = t.render(c)     
        log.info(f"Publishing '{self}' to FTP - Converting")
        publish_directory = function(
            filepath=filepath,
            layer=generated_template,
            catalogue_name=self.publish_entry.catalogue_entry.name,
            export_method='ftp'
        )
        
        try:
            log.info(f"Publishing '{self}' to FTP - Uploading to FTP "+(self.path + os.path.sep + generated_template) + '.zip' )
            session = ftplib.FTP(self.ftp_server.host,self.ftp_server.username,self.ftp_server.password)
            file = open(publish_directory['compressed_filepath'],'rb')     
            session.storbinary('STOR '+str(self.path + os.path.sep + generated_template) + '.zip', file)
            file.close()  
            session.quit()
        finally:
            remove_publish_scratch_dirs(publish_directory)


class GeoServerLayerHealthcheck(mixins.RevisionedMixin):
    HEALTHY = 'healthy'
    UNHEALTHY = 'unhealthy'
    UNKNOWN = 'unknown'

    HEALTH_CHOICES = [
        (HEALTHY, 'Healthy'),
        (UNHEALTHY, 'Unhealthy'),
        (UNKNOWN, 'Unknown'),
    ]

    geoserver_publish_channel = models.ForeignKey(
        GeoServerPublishChannel,
        on_delete=models.CASCADE,
        related_name='health_checks'
    )
    layer_name = models.CharField(max_length=255)  # layer_name could be retrieved from the geoserver_publish_channel
    health_status = models.CharField(max_length=20, choices=HEALTH_CHOICES, default=UNKNOWN)
    last_check_time = models.DateTimeField()
    error_message = models.TextField(blank=True, null=True)
    # Name of the cluster node checked (GeoServerPool.targets()); blank for a pool without named nodes.
    cluster_name = models.CharField(max_length=100, blank=True, default="")
    # URL of the last request of the last check, to see what was checked (no credentials in it)
    checked_url = models.TextField(blank=True, default="")
    # Set by the "Check again soon" button on the Layer Health page. The next check of the channel
    # sets it back to False when it saves the result.
    recheck_requested = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["geoserver_publish_channel", "cluster_name"],
                name="unique_layer_healthcheck_per_cluster",
            ),
        ]


def perform_geoserver_layer_health_checks(level: Optional[int] = None, requested_only: bool = False) -> None:
    """Checks that a user can get each layer of the active channels with an enabled pool.

    Each channel is checked once through the pool's health check URL (or its URL when blank)
    with GeoServer.check_layer_map(). Clusters are not checked one by one.

    Args:
        level (Optional[int]): HealthCheckLevel of the channels to check. None checks all.
        requested_only (bool): Check only the channels queued with the "Check again soon" button
            (recheck_requested), of any level.
    """
    # httpx logs one INFO line per request, 3 per layer. Hide them during the check to keep the
    # log short (this function logs the unhealthy layers itself). The level of the "httpx" logger
    # is set back afterwards. Cron jobs and the management commands page run this in a
    # single-threaded process, so no other request's httpx line is hidden.
    httpx_logger = logging.getLogger("httpx")
    previous_level = httpx_logger.level
    httpx_logger.setLevel(logging.WARNING)
    try:
        _perform_geoserver_layer_health_checks(level, requested_only)
    finally:
        httpx_logger.setLevel(previous_level)


def _perform_geoserver_layer_health_checks(level: Optional[int], requested_only: bool) -> None:
    """Checks the channels of the given level (all if None); see perform_geoserver_layer_health_checks()."""
    for pool in GeoServerPool.objects.filter(enabled=True):
        channels = GeoServerPublishChannel.objects.filter(active=True, geoserver_pool=pool)
        if level is not None:
            channels = channels.filter(health_check_level=level)
        if requested_only:
            channels = channels.filter(health_checks__recheck_requested=True).distinct()
        channels = list(channels)
        if not channels:
            continue

        started_at = time.monotonic()
        geoserver_obj = geoserverWithCustomCreds(pool.health_check_url or pool.url, pool.username, pool.password)
        unhealthy_count = 0
        failures_in_a_row = 0
        for channel in channels:
            layer_name = channel.layer_name_with_workspace
            checked_url = ""
            if failures_in_a_row >= _HEALTH_CHECK_MAX_FAILURES_IN_A_ROW:
                # Do not wait for the timeout again for every remaining layer
                error_message = "GeoServer stopped answering, so the layer was not checked"
            else:
                try:
                    error_message, checked_url = geoserver_obj.check_layer_map(layer_name)
                    failures_in_a_row = 0
                except httpx.TransportError as e:
                    failures_in_a_row += 1
                    error_message = f"Could not reach GeoServer: {type(e).__name__}: {e}"
                    try:
                        checked_url = str(e.request.url)
                    except RuntimeError:
                        # The exception has no request
                        pass
                except Exception as e:
                    failures_in_a_row = 0
                    error_message = f"{type(e).__name__}: {e}"

            if error_message:
                unhealthy_count += 1
                log.warning(f"Layer health check: [{layer_name}] is unhealthy: {error_message}")
            _save_layer_health_check(channel, layer_name, error_message, checked_url)

        if requested_only:
            level_text = 'requested'
        else:
            level_text = HealthCheckLevel(level).label if level is not None else 'all levels'
        log.info(
            f"Layer health check of pool [{pool}] ({level_text}) via [{geoserver_obj.service_url}]: {len(channels)} checked, "
            f"{unhealthy_count} unhealthy, {time.monotonic() - started_at:.1f} s"
        )


# After this many connection errors or timeouts in a row, the remaining layers of the pool are not checked.
_HEALTH_CHECK_MAX_FAILURES_IN_A_ROW = 3


def _save_layer_health_check(
    channel: GeoServerPublishChannel, layer_name: str, error_message: Optional[str], checked_url: str
) -> None:
    """Saves the health check result of a channel, but only when the result has changed.

    A save writes a django-reversion version. When the result is the same as last time,
    only the check time and the checked URL are updated with update(), which does not write
    a version (the URL changes every time because the small map area is random).

    A requested recheck (recheck_requested) is answered by any check, so it is cleared here.
    """
    health_status = GeoServerLayerHealthcheck.UNHEALTHY if error_message else GeoServerLayerHealthcheck.HEALTHY
    now = timezone.now()

    # Delete stale records: a different layer name (e.g. before a workspace was configured on the
    # channel) or a record per cluster from the earlier per-cluster check
    GeoServerLayerHealthcheck.objects.filter(geoserver_publish_channel=channel).exclude(
        layer_name=layer_name,
        cluster_name="",
    ).delete()

    record = GeoServerLayerHealthcheck.objects.filter(geoserver_publish_channel=channel).first()
    if record and record.health_status == health_status and record.error_message == error_message:
        GeoServerLayerHealthcheck.objects.filter(pk=record.pk).update(
            last_check_time=now, checked_url=checked_url, recheck_requested=False
        )
        return

    GeoServerLayerHealthcheck.objects.update_or_create(
        geoserver_publish_channel=channel,
        cluster_name="",
        defaults={
            'layer_name': layer_name,
            'health_status': health_status,
            'error_message': error_message,
            'last_check_time': now,
            'checked_url': checked_url,
            'recheck_requested': False,
        }
    )


def get_unhealthy_channels(levels: Optional[list[int]] = None) -> models.QuerySet:
    """Returns the active channels with an enabled pool whose last health check failed.

    Used by the Layer Health menu badge and the layer health API, so both count the same way.

    Args:
        levels (Optional[list[int]]): HealthCheckLevel values to include. None or empty includes all.
    """
    channels = GeoServerPublishChannel.objects.filter(
        active=True,
        geoserver_pool__enabled=True,
        health_checks__health_status=GeoServerLayerHealthcheck.UNHEALTHY,
    )
    if levels:
        channels = channels.filter(health_check_level__in=levels)
    return channels.distinct()

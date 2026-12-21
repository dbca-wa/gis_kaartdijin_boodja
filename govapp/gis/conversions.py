"""GIS Conversion Functionality."""


# Standard
import logging
import os
import pathlib
import shutil
import subprocess  # noqa: S404
import tempfile
from osgeo import gdal, ogr

# Third-Party
import decouple
from django.utils.text import get_valid_filename

# Local
from govapp.gis import compression


# Final storage directory for converted files (may be a network/Azure share)
_TMP_BASE = pathlib.Path(decouple.config("GIS_TMP_DIR", default="/app/tmp"))
_TMP_BASE.mkdir(parents=True, exist_ok=True)

# Local working directory for GDAL conversion (must be on local container storage,
# NOT a network share — SQLite/GeoPackage requires local filesystem locking)
_WORK_DIR = pathlib.Path(decouple.config("GIS_WORK_DIR", default="/tmp"))
_WORK_DIR.mkdir(parents=True, exist_ok=True)

# Logging
log = logging.getLogger(__name__)


def to_geopackage(filepath: pathlib.Path, layer: str, catalogue_name: str, export_method: str) -> dict:
    """Converts a GIS file to the GeoPackage format.

    Args:
        filepath (pathlib.Path): Path to the file to be converted.
        layer (str): Layer to be converted.

    Returns:
        pathlib.Path: Path to the converted GeoPackage file.
    """
    log.info(f"Converting file '{filepath}' layer: '{layer}' to GeoPackage...")

    work_dir: pathlib.Path | None = None
    decompressed_dir: pathlib.Path | None = None
    try:
        # Decompress and Flatten if Required
        original_filepath = filepath
        filepath = compression.decompress(filepath)
        if filepath != original_filepath:
            decompressed_dir = filepath
        filepath = compression.flatten(filepath)

        # Construct Output Filepath
        # Use local container storage (_WORK_DIR) for the GDAL conversion.
        # SQLite/GeoPackage requires local filesystem locking and does not
        # work reliably on network shares (e.g. Azure File Share).
        work_dir = pathlib.Path(tempfile.mkdtemp(dir=_WORK_DIR))
        output_filepath = work_dir / f"{layer}.gpkg"

        # --- START: NEW LOGIC TO DETECT RASTER/VECTOR ---
        is_raster = filepath.suffix.lower() in ['.tif', '.tiff']
        command = []

        if is_raster:
            # --- RASTER CONVERSION PATH (using gdal_translate) ---
            log.info(f"Detected raster file ({filepath.suffix}), using gdal_translate.")
            command = [
                "gdal_translate",
                "-of", "GPKG",                   # Set output format to GeoPackage
                "-co", "RASTER_TABLE=" + layer,  # Set the name of the raster table inside the GPKG
                "-co", "TILING_SCHEME=GoogleMapsCompatible", # Recommended for performance
                "-co", "COMPRESS=DEFLATE",       # Use lossless compression
                str(filepath),                   # Input file
                str(output_filepath),            # Output file
            ]
        else:
            # --- VECTOR CONVERSION PATH (using ogr2ogr) ---
            log.info(f"Detected vector file ({filepath.suffix}), using ogr2ogr.")
            if export_method =='geoserver':
                command = [
                    "ogr2ogr",
                    "--config", "OGR_SQLITE_SYNCHRONOUS", "OFF",
                    str(output_filepath),
                    str(filepath),
                    str(layer),
                    "-nln",
                    str(layer),
                ]
            else:
                command = [
                    "ogr2ogr",
                    "-update",
                    "-overwrite",
                    "-nln", 
                    str(layer),                 #'Name' box in new CDDP dialogue
                    str(output_filepath),
                    str(filepath),
                    str(catalogue_name)         # Catalogue name
                ]

        if not command:
            raise NotImplementedError(f"File type '{filepath.suffix}' is not supported for GeoPackage conversion.")

        # Run the command
        result = subprocess.run(command, check=True, capture_output=True, text=True)
        log.info(f"GDAL/OGR Output:\n{result.stdout}\n{result.stderr}")
        log.info(f"Success: Converted file [{filepath}] to GeoPackage successfully.")
        
        # Optional but recommended for rasters: Add overviews (pyramids) for better performance
        if is_raster:
            log.info("Adding overviews to the raster GeoPackage...")
            gdaladdo_command = ["gdaladdo", "-r", "average", str(output_filepath), "2", "4", "8", "16"]
            subprocess.run(gdaladdo_command, check=True, capture_output=True, text=True)
            log.info("Overviews added successfully.")

        # raise RuntimeError(
        #     f"DEBUG: Process halted intentionally. "
        #     f"Please inspect the generated GeoPackage file at: {output_filepath}"
        # )

        # Move the converted file from local working storage to the final
        # destination (_TMP_BASE, which may be an Azure/network share).
        # The move happens only after conversion is fully complete, so
        # SQLite never operates on a network path.
        final_dir = tempfile.mkdtemp(dir=_TMP_BASE)
        final_filepath = pathlib.Path(final_dir) / output_filepath.name
        # Use shutil.copyfile (not copy2 or copy) as the fallback copy function.
        # Azure File Share rejects both utime (timestamps) and chmod (permissions),
        # so we must use copyfile which copies file content only.
        shutil.move(str(output_filepath), str(final_filepath), copy_function=shutil.copyfile)
        log.info(f"Moved converted file to final storage: [{final_filepath}]")

        converted = {"uncompressed_filepath": final_filepath.parent, "full_filepath": final_filepath, "orignal_filepath": filepath}
        log.info(f'converted: [{converted}]')

        return converted

    except subprocess.TimeoutExpired as e:
        log.error(f"The command has reached a timeout. Error converting file '{filepath}' layer: '{layer}' to GeoPackage: {e}")
        raise RuntimeError(f"Timeout error converting file '{filepath}' layer: '{layer}' to GeoPackage: {e}")
    except subprocess.CalledProcessError as e:
        # Provide more detailed error info from the failed command
        error_message = f"GDAL/OGR command failed with exit code {e.returncode}.\n"
        error_message += f"Command: {' '.join(e.cmd)}\n"
        error_message += f"Stderr: {e.stderr}"
        log.error(error_message)
        raise RuntimeError(error_message) # Re-raise with the detailed message
    except FileNotFoundError as e:
        log.error(f"FileNotFoundError: Error converting file '{filepath}' layer: '{layer}' to GeoPackage: {e}")
        raise RuntimeError(f"FileNotFoundError converting file '{filepath}' layer: '{layer}' to GeoPackage: {e}")
    except Exception as e:
        log.error(f"Unexpected error converting file '{filepath}' layer: '{layer}' to GeoPackage: {e}", exc_info=True)
        raise
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        if decompressed_dir is not None:
            shutil.rmtree(decompressed_dir, ignore_errors=True)


def to_geojson(filepath: pathlib.Path, layer: str, catalogue_name: str = '', export_method: str = '') -> dict:
    """Converts a GIS file to the GeoJSON format.

    Args:
        filepath (pathlib.Path): Path to the file to be converted.
        layer (str): Layer to be converted.

    Returns:
        pathlib.Path: Path to the converted GeoJSON file.
    """
    log.info(f"Converting file '{filepath}' layer: '{layer}' to GeoJSON...")

    work_dir: pathlib.Path | None = None
    decompressed_dir: pathlib.Path | None = None
    try:
        # Decompress and Flatten if Required
        original_filepath = filepath
        filepath = compression.decompress(filepath)
        if filepath != original_filepath:
            decompressed_dir = filepath
        filepath = compression.flatten(filepath)

        # Construct Output Filepath
        # Use local container storage (_WORK_DIR) to avoid Azure File Share
        # rejecting utime/chmod calls made by ogr2ogr on the output file.
        work_dir = pathlib.Path(tempfile.mkdtemp(dir=_WORK_DIR))
        output_filepath = work_dir / f"{layer}.geojson"

        command = [
            "ogr2ogr",
            "-unsetFid",
            str(output_filepath),
            str(filepath),
            str(layer),
        ]
        log.info(f"Running command: [{' '.join(command)}]")

        # Run the command
        subprocess.check_call(  # noqa: S603,S607
            command,
            timeout=1800,  # 30min
        )
        log.info(f"Success: Converted file: [{filepath}], layer: [{layer}] to GeoJSON successfully.")

        # Move converted file from local storage to final destination (Azure).
        final_dir = tempfile.mkdtemp(dir=_TMP_BASE)
        final_filepath = pathlib.Path(final_dir) / output_filepath.name
        shutil.move(str(output_filepath), str(final_filepath), copy_function=shutil.copyfile)
        log.info(f"Moved converted file to final storage: [{final_filepath}]")

        converted = {"uncompressed_filepath": final_filepath.parent, "full_filepath": final_filepath, "orignal_filepath": filepath}
        log.info(f'converted: [{converted}]')

        return converted

    except subprocess.TimeoutExpired as e:
        log.error(f"The command has reached a timeout.  Error converting file '{filepath}' layer: '{layer}' to GeoJSON: {e}")
        raise RuntimeError(f"Error converting file '{filepath}' layer: '{layer}' to GeoJSON")
    except subprocess.CalledProcessError as e:
        log.error(f"Error converting file '{filepath}' layer: '{layer}' to GeoJSON: {e}")
        raise RuntimeError(f"Error converting file '{filepath}' layer: '{layer}' to GeoJSON")
    except FileNotFoundError as e:
        log.error(f"FileNotFoundError: Error converting file '{filepath}' layer: '{layer}' to GeoJSON: {e}")
        raise RuntimeError(f"FileNotFoundError converting file '{filepath}' layer: '{layer}' to GeoJSON: {e}")
    except Exception as e:
        log.error(f"Unexpected error converting file '{filepath}' layer: '{layer}' to GeoJSON: {e}")
        raise
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        if decompressed_dir is not None:
            shutil.rmtree(decompressed_dir, ignore_errors=True)


# Map preview limits (see to_geojson_preview)
PREVIEW_FEATURE_LIMIT = decouple.config("MAP_PREVIEW_FEATURE_LIMIT", default=5000, cast=int)
PREVIEW_FULL_MAX_BYTES = decouple.config("MAP_PREVIEW_FULL_MAX_MB", default=10, cast=int) * 1024 * 1024
# Larger divisor = finer shapes (tolerance = layer extent / divisor)
PREVIEW_SIMPLIFY_DIVISOR = decouple.config("MAP_PREVIEW_SIMPLIFY_DIVISOR", default=2000, cast=int)
PREVIEW_TIMEOUT_SECONDS = 120
PREVIEW_MAX_RESPONSE_BYTES = 50 * 1024 * 1024  # Larger previews are refused (very wide attribute tables)


def to_geojson_preview(filepath: pathlib.Path, layer: str) -> dict:
    """Converts a GIS file to a small GeoJSON (EPSG:4326) for the map preview.

    Nothing is written to the shared storage: the decompressed input and the output live
    in GIS_WORK_DIR (local). A layer with more than PREVIEW_FEATURE_LIMIT features, or a
    file larger than PREVIEW_FULL_MAX_BYTES, is simplified: only the first
    PREVIEW_FEATURE_LIMIT features, and shapes simplified with a tolerance of
    1/PREVIEW_SIMPLIFY_DIVISOR of the layer extent (ogr2ogr -simplify uses source units).

    Args:
        filepath (pathlib.Path): Path to the original file of the layer submission.
        layer (str): Layer to be converted.

    Returns:
        dict: "filepath" (the GeoJSON), "work_dir" (the caller removes it),
            "feature_count", "total_count", "simplified", "geometry_type" (e.g.
            "Multi Polygon"), "crs" (e.g. "EPSG:4326", or "None") and "crs_mismatch"
            (True when the file declares a projected CRS but holds longitude/latitude).
    """
    log.info(f"Building the map preview of file '{filepath}' layer: '{layer}'...")

    decompressed_dir: pathlib.Path | None = None
    work_dir = pathlib.Path(tempfile.mkdtemp(dir=_WORK_DIR))
    try:
        original_size = filepath.stat().st_size
        source = compression.decompress(filepath)
        if source != filepath:
            decompressed_dir = source
        source = compression.flatten(source)

        dataset = gdal.OpenEx(str(source), gdal.OF_VECTOR)
        if dataset is None:
            raise RuntimeError(f"GDAL could not open [{source}] as a vector file")
        ogr_layer = dataset.GetLayerByName(layer)
        if ogr_layer is None:
            raise RuntimeError(f"Layer [{layer}] not found in [{source}]")
        total_count = ogr_layer.GetFeatureCount()
        geometry_type = ogr.GeometryTypeToName(ogr_layer.GetGeomType())
        srs = ogr_layer.GetSpatialRef()
        reproject = srs is not None
        crs_mismatch = False
        crs = "None"
        if srs is not None:
            authority_name = srs.GetAuthorityName(None)
            authority_code = srs.GetAuthorityCode(None)
            if authority_name and authority_code:
                crs = f"{authority_name}:{authority_code}"
            else:
                crs = srs.GetName() or "None"
        tolerance = 0
        try:
            min_x, max_x, min_y, max_y = ogr_layer.GetExtent()
            tolerance = max(max_x - min_x, max_y - min_y) / PREVIEW_SIMPLIFY_DIVISOR
            # Some files declare a projected CRS (metres) but hold longitude/latitude values.
            # Reprojecting them would break every shape, so draw them as they are.
            if reproject and srs.IsProjected() and -180 <= min_x and max_x <= 180 and -90 <= min_y and max_y <= 90:
                log.warning(
                    f"Layer [{layer}] in [{source}] declares a projected CRS but its extent looks like "
                    f"longitude/latitude; the map preview does not reproject it."
                )
                reproject = False
                crs_mismatch = True
        except RuntimeError:
            pass  # Empty layer: nothing to simplify
        srs = None
        ogr_layer = None
        dataset = None

        simplified = total_count > PREVIEW_FEATURE_LIMIT or original_size > PREVIEW_FULL_MAX_BYTES
        output_filepath = work_dir / f"{layer}.geojson"
        command = ["ogr2ogr", "-unsetFid", "-lco", "COORDINATE_PRECISION=6"]
        if reproject:
            command += ["-t_srs", "EPSG:4326"]
        if simplified:
            command += ["-limit", str(PREVIEW_FEATURE_LIMIT)]
            if tolerance > 0:
                command += ["-simplify", str(tolerance)]
        command += [str(output_filepath), str(source), str(layer)]
        log.info(f"Running command: [{' '.join(command)}]")
        subprocess.check_call(command, timeout=PREVIEW_TIMEOUT_SECONDS)  # noqa: S603,S607

        return {
            "filepath": output_filepath,
            "work_dir": work_dir,
            "feature_count": min(total_count, PREVIEW_FEATURE_LIMIT) if simplified else total_count,
            "total_count": total_count,
            "simplified": simplified,
            "geometry_type": geometry_type,
            "crs": crs,
            "crs_mismatch": crs_mismatch,
        }

    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    finally:
        if decompressed_dir is not None:
            shutil.rmtree(decompressed_dir, ignore_errors=True)


def to_shapefile(filepath: pathlib.Path, layer: str, catalogue_name: str, export_method: str) -> dict:
    """Converts a GIS file to the ShapeFile format.

    Args:
        filepath (pathlib.Path): Path to the file to be converted.
        layer (str): Layer to be converted.

    Returns:
        pathlib.Path: Path to the converted ShapeFile file.
    """
    log.info(f"Converting file '{filepath}' layer: '{layer}' to ShapeFile...")

    decompressed_dir: pathlib.Path | None = None
    try:
        # Decompress and Flatten if Required
        original_filepath = filepath
        filepath = compression.decompress(filepath)
        if filepath != original_filepath:
            decompressed_dir = filepath
        filepath = compression.flatten(filepath)

        # Construct Output Filepath
        # Use local container storage (_WORK_DIR) to avoid Azure File Share
        # rejecting utime/chmod calls made by ogr2ogr on the output file.
        # Here we double up on the `layer.shp` to ensure its in a directory
        work_dir = tempfile.mkdtemp(dir=_WORK_DIR)
        output_filepath = pathlib.Path(work_dir) / f"{layer}.shp"
        output_filepath.mkdir(parents=True, exist_ok=True)
        output_filepath = output_filepath / f"{layer}.shp"

        command = [
            "ogr2ogr",
            "-overwrite",
            "-unsetFid",
            str(output_filepath),
            str(filepath),        
            str(catalogue_name)
        ]
        log.info(f"Running command: [{' '.join(command)}]")

        # Run the command
        subprocess.check_call(command)
        log.info(f"Success: Converted file [{filepath}], layer: [{layer}] to Shapefile successfully.")

        # Compress on local storage, then move the zip to Azure.
        # shutil.make_archive also sets timestamps; doing it locally avoids Azure utime errors.
        compressed_filepath = compression.compress(output_filepath.parent)
        final_dir = tempfile.mkdtemp(dir=_TMP_BASE)
        final_compressed_filepath = pathlib.Path(final_dir) / compressed_filepath.name
        shutil.move(str(compressed_filepath), str(final_compressed_filepath), copy_function=shutil.copyfile)
        log.info(f"Moved compressed file to final storage: [{final_compressed_filepath}]")

        converted = {"compressed_filepath": final_compressed_filepath, "uncompressed_filepath": output_filepath.parent}
        log.info(f'converted: [{converted}]')

        return converted

    except subprocess.TimeoutExpired as e:
        log.error(f"The command has reached a 30-minute timeout.  Error converting file '{filepath}' layer: '{layer}' to Shapefile: {e}")
        raise RuntimeError(f"Error converting file '{filepath}' layer: '{layer}' to Shapefile")
    except subprocess.CalledProcessError as e:
        log.error(f"Error converting file '{filepath}' layer: '{layer}' to Shapefile: {e}")
        raise RuntimeError(f"Error converting file '{filepath}' layer: '{layer}' to Shapefile")
    except FileNotFoundError as e:
        log.error(f"FileNotFoundError: Error converting file '{filepath}' layer: '{layer}' to Shapefile: {e}")
        raise RuntimeError(f"FileNotFoundError converting file '{filepath}' layer: '{layer}' to Shapefile: {e}")
    except Exception as e:
        log.error(f"Unexpected error converting file '{filepath}' layer: '{layer}' to Shapefile: {e}")
        raise
    finally:
        # work_dir is intentionally left in place: the returned dict's
        # uncompressed_filepath points inside it, for the caller to use.
        if decompressed_dir is not None:
            shutil.rmtree(decompressed_dir, ignore_errors=True)


def to_geodatabase(filepath: pathlib.Path, layer: str, catalogue_name: str, export_method: str) -> dict:
    """Converts a GIS file to the GeoDatabase format.

    Args:
        filepath (pathlib.Path): Path to the file to be converted.
        layer (str): Layer to be converted.

    Returns:
        pathlib.Path: Path to the converted GeoDatabase file.
    """
    log.info(f"Converting file '{filepath}' layer: '{layer}' to GeoDatabase...")

    decompressed_dir: pathlib.Path | None = None
    try:
        # Decompress and Flatten if Required
        original_filepath = filepath
        filepath = compression.decompress(filepath)
        if filepath != original_filepath:
            decompressed_dir = filepath
        filepath_before_flatten = filepath
        filepath = compression.flatten(filepath)

        # Construct Output Filepath
        # Use local container storage (_WORK_DIR) to avoid Azure File Share
        # rejecting utime/chmod calls made by ogr2ogr on the output file.
        # Here we double up on the `layer.gdb` to ensure its in a directory
        work_dir = tempfile.mkdtemp(dir=_WORK_DIR)
        output_filepath = pathlib.Path(work_dir) / f"{layer}.gdb"
        output_filepath.mkdir(parents=True, exist_ok=True)
        output_filepath = output_filepath / f"{layer}.gdb"

        # Construct the command
        command = [
            "ogr2ogr",
            "-update",
            "-overwrite",
            "-nln", 
            str(layer),
            str(output_filepath),
            str(filepath),
            str(layer)
        ]
        log.info(f"Running command: [{' '.join(command)}]")

        # Run the command
        subprocess.check_call(command)
        log.info(f"Success: Converted file [{filepath}], layer: [{layer}] to GeoDatabase successfully.")

        # Compress on local storage, then move the zip to Azure.
        # shutil.make_archive also sets timestamps; doing it locally avoids Azure utime errors.
        compressed_filepath = compression.compress(output_filepath.parent)
        final_dir = tempfile.mkdtemp(dir=_TMP_BASE)
        final_compressed_filepath = pathlib.Path(final_dir) / compressed_filepath.name
        shutil.move(str(compressed_filepath), str(final_compressed_filepath), copy_function=shutil.copyfile)
        log.info(f"Moved compressed file to final storage: [{final_compressed_filepath}]")

        converted = {"compressed_filepath": final_compressed_filepath, "uncompressed_filepath": output_filepath.parent, "orignal_filepath": filepath, "filepath_before_flatten": filepath_before_flatten}
        log.info(f'converted: [{converted}]')

        # Return
        return converted

    except subprocess.TimeoutExpired as e:
        log.error(f"The command has reached a 30-minute timeout. Error converting file '{filepath}' layer: '{layer}' to GeoDatabase: {e}")
        raise RuntimeError(f"Timeout error converting file '{filepath}' layer: '{layer}' to GeoDatabase: {e}")
    except subprocess.CalledProcessError as e:
        log.error(f"CalledProcessError: Error converting file '{filepath}' layer: '{layer}' to GeoDatabase: {e}")
        raise RuntimeError(f"CalledProcessError converting file '{filepath}' layer: '{layer}' to GeoDatabase: {e}")
    except FileNotFoundError as e:
        log.error(f"FileNotFoundError: Error converting file '{filepath}' layer: '{layer}' to GeoDatabase: {e}")
        raise RuntimeError(f"FileNotFoundError converting file '{filepath}' layer: '{layer}' to GeoDatabase: {e}")
    except Exception as e:
        log.error(f"Unexpected error converting file '{filepath}' layer: '{layer}' to GeoDatabase: {e}")
        raise
    finally:
        # work_dir is intentionally left in place: the returned dict's
        # uncompressed_filepath points inside it, for the caller to use.
        if decompressed_dir is not None:
            shutil.rmtree(decompressed_dir, ignore_errors=True)


def postgres_to_shapefile(layer_name: str, hostname: str, username: str, password: str, database:  str, port: str, sqlquery: str) -> dict: 
    log.info(f"Converting custom query for the PostGIS to shapefile...")

    # Use local container storage (_WORK_DIR) to avoid Azure File Share
    # rejecting utime/chmod calls made by pgsql2shp on the output file.
    work_dir = tempfile.mkdtemp(dir=_WORK_DIR)
    try:
        converted = {}
        cleaned_sqlquery = sqlquery.replace('\n', ' ')

        command = [
            "pgsql2shp",
            "-f", layer_name,
            "-h", str(hostname),
            "-u", str(username),
            "-p", str(port),
            str(database),
            str(cleaned_sqlquery)
        ]
        log.info(f"Running command: [{' '.join(command)}]")

        # Pass the password via the environment (read by libpq), so that it is
        # neither logged nor visible in the process list.
        env = {**os.environ, "PGPASSWORD": str(password)}

        try:
            subprocess.run(
                command,
                cwd=work_dir,
                env=env,
                check=True,          # Raise an exception for non-zero exit codes (like check_call)
                capture_output=True, # Capture stdout and stderr into the result object
                text=True            # Decode stdout/stderr from bytes to text
            )
        except subprocess.TimeoutExpired as exc:
            log.error(f"The command has reached a timeout after {exc.timeout} for layer {layer_name}.  Stdout before timeout: {exc.stdout}.  Stderr before timeout: {exc.stderr}.")
            raise RuntimeError(f"Timeout error converting custom query for the PostGIS to shapefile: {exc}")
        except subprocess.CalledProcessError as exc:
            EMPTY_RESULT_MESSAGES = (
                "returned no rows",
                "not determine table metadata",
                "empty table"
            )
            # Now we handle the expected error. Check if the error message indicates that no records were returned.
            if any(msg in exc.stderr for msg in EMPTY_RESULT_MESSAGES):
                log.warning(f"The query returned no records. No shapefile will be created. This is a valid outcome.  exc.stderr: [{exc.stderr}]")
                return None  # Return None to indicate success with no output
            else:
                log.error(f"An unexpected error occurred while running pgsql2shp.  exc.stderr: [{exc.stderr}]")
                return False  # Return False to indicate unexpected error (e.g., syntax error, connection failure)

        log.info(f"Success: Converted custom query for the PostGIS to shapefile successfully.")

        # Compress on local storage, then move the zip to Azure.
        compressed_filepath = compression.compress(pathlib.Path(work_dir))
        final_dir = tempfile.mkdtemp(dir=_TMP_BASE)

        # Sanitize layer_name to be safe for all filesystems
        safe_layer_name = get_valid_filename(f"{layer_name}.zip")
        final_compressed_filepath = pathlib.Path(final_dir) / safe_layer_name

        shutil.move(str(compressed_filepath), str(final_compressed_filepath), copy_function=shutil.copyfile)
        log.info(f"Moved compressed file to final storage: [{final_compressed_filepath}]")
        converted["compressed_filepath"] = str(final_compressed_filepath)
        log.info(f'converted: [{converted}]')

        return converted 

    except FileNotFoundError as e:
        log.error(f"FileNotFoundError: Error converting custom query for the PostGIS to shapefile: {e}")
        raise RuntimeError(f"FileNotFoundError converting custom query for the PostGIS to shapefile: {e}")
    except Exception as e:
        log.error(f"Unexpected error converting custom query for the PostGIS to shapefile: {e}")
        raise
    finally:
        # work_dir's contents are archived into compressed_filepath and moved
        # to _TMP_BASE before this point on the success path, so it is always
        # safe to remove it here, on every code path (success, empty-result,
        # unexpected error, or exception).
        shutil.rmtree(work_dir, ignore_errors=True)


def _pg_conninfo_value(value: str) -> str:
    """Quotes a value for a libpq connection string (key='value')."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def postgres_to_geojson(layer_name: str, hostname: str, username: str, password: str, database: str, port: str, sqlquery: str) -> dict | None | bool:
    """Exports the result of a custom query in PostGIS to a GeoJSON file.

    Same return values as postgres_to_shapefile(): a dict when a file was created
    (the "compressed_filepath" key is kept for the caller, but the value is the
    path of an uncompressed .geojson file), None when the query returned no rows,
    and False when ogr2ogr failed (e.g. SQL syntax error, connection failure).
    """
    log.info(f"Converting custom query for the PostGIS to GeoJSON...")

    # Use local container storage (_WORK_DIR) to avoid Azure File Share
    # rejecting utime/chmod calls made by ogr2ogr on the output file.
    work_dir = tempfile.mkdtemp(dir=_WORK_DIR)
    try:
        output_filepath = pathlib.Path(work_dir) / get_valid_filename(f"{layer_name}.geojson")

        # The password is not in the connection string: it is passed via the
        # environment below, so that it is neither logged nor visible in the process list.
        connection = "PG:" + " ".join([
            f"host={_pg_conninfo_value(hostname)}",
            f"port={_pg_conninfo_value(port)}",
            f"dbname={_pg_conninfo_value(database)}",
            f"user={_pg_conninfo_value(username)}",
        ])
        command = [
            "ogr2ogr",
            "-f", "GeoJSON",
            str(output_filepath),
            connection,
            "-sql", str(sqlquery),
            # The layer name is written as the top-level "name" member, which the
            # absorber uses to find the catalogue entry.
            "-nln", layer_name,
        ]
        log.info(f"Running command: [{' '.join(command)}]")

        env = {**os.environ, "PGPASSWORD": str(password)}

        try:
            subprocess.run(
                command,
                env=env,
                check=True,          # Raise an exception for non-zero exit codes (like check_call)
                capture_output=True, # Capture stdout and stderr into the result object
                text=True            # Decode stdout/stderr from bytes to text
            )
        except subprocess.CalledProcessError as exc:
            log.error(f"An unexpected error occurred while running ogr2ogr.  exc.stderr: [{exc.stderr}]")
            return False  # Return False to indicate unexpected error (e.g., syntax error, connection failure)

        # ogr2ogr writes an empty FeatureCollection when the query returns no rows.
        # Read only the first feature to check this, not the whole file.
        datasource = ogr.Open(str(output_filepath))
        if datasource is None:
            log.error(f"The GeoJSON file created by ogr2ogr could not be opened: [{output_filepath}]")
            return False
        has_features = datasource.GetLayer(0).GetNextFeature() is not None
        datasource = None  # Close the file
        if not has_features:
            log.warning(f"The query returned no records. No GeoJSON file will be created. This is a valid outcome.")
            return None  # Return None to indicate success with no output

        log.info(f"Success: Converted custom query for the PostGIS to GeoJSON successfully.")

        # Move the file from local storage to Azure.
        final_dir = tempfile.mkdtemp(dir=_TMP_BASE)
        final_filepath = pathlib.Path(final_dir) / output_filepath.name
        shutil.move(str(output_filepath), str(final_filepath), copy_function=shutil.copyfile)
        log.info(f"Moved GeoJSON file to final storage: [{final_filepath}]")
        converted = {"compressed_filepath": str(final_filepath)}
        log.info(f'converted: [{converted}]')

        return converted

    except FileNotFoundError as e:
        log.error(f"FileNotFoundError: Error converting custom query for the PostGIS to GeoJSON: {e}")
        raise RuntimeError(f"FileNotFoundError converting custom query for the PostGIS to GeoJSON: {e}")
    except Exception as e:
        log.error(f"Unexpected error converting custom query for the PostGIS to GeoJSON: {e}")
        raise
    finally:
        # On the success path the file has already been moved to _TMP_BASE, so it is
        # always safe to remove work_dir here (this also removes a partial file that
        # ogr2ogr leaves behind on failure).
        shutil.rmtree(work_dir, ignore_errors=True)


def convert_tiff_to_geopackage(input_tiff, output_gpkg, output_layer_name):
    """
    Converts a TIFF file to a GeoPackage file.

    Parameters:
    input_tiff (str): Path to the input TIFF file.
    output_gpkg (str): Path to the output GeoPackage file.
    output_layer_name (str): Name of the layer to be added in the GeoPackage.

    """
    log.info(f"Converting tiff file: [{input_tiff}] to GeoDatabase...")

    try:
        # Open the input TIFF file
        tiff_dataset = gdal.Open(input_tiff)
        
        if tiff_dataset is None:
            raise ValueError("Failed to open the input TIFF file.")

        # Get the GeoPackage driver
        gpkg_driver = gdal.GetDriverByName("GPKG")
        
        if gpkg_driver is None:
            log.error("GeoPackage driver is not available.")
            raise ValueError("GeoPackage driver is not available.")

        # Create the GeoPackage file
        gpkg_dataset = gpkg_driver.Create(output_gpkg,
                                        tiff_dataset.RasterXSize,
                                        tiff_dataset.RasterYSize,
                                        tiff_dataset.RasterCount,
                                        gdal.GDT_Byte)
        
        if gpkg_dataset is None:
            log.error("Failed to create the GeoPackage file.")
            raise ValueError("Failed to create the GeoPackage file.")

        # Copy data from the TIFF file to the GeoPackage file
        for band_number in range(1, tiff_dataset.RasterCount + 1):
            band = tiff_dataset.GetRasterBand(band_number)
            gpkg_band = gpkg_dataset.GetRasterBand(band_number)
            gpkg_band.WriteArray(band.ReadAsArray())

        # Set the layer name in the GeoPackage file
        gpkg_dataset.SetMetadataItem("LAYERS", output_layer_name)

        # Close the GeoPackage file
        gpkg_dataset = None

        log.info(f'Success: Converted tiff file: [{input_tiff}] to GeoPackage successfully.')

    except ValueError as e:
        log.error(f"ValueError: {e}")
        raise
    except RuntimeError as e:
        log.error(f"RuntimeError: {e}")
        raise
    except Exception as e:
        log.error(f"Unexpected error converting tiff file '{input_tiff}' to GeoPackage: {e}")
        raise
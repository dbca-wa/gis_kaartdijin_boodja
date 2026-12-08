"""GeoServer Abstractions."""


# Standard
import html
import json
import logging
import re
import pathlib
import random
import requests
import time
from django.template import loader

# Third-Party
from django import conf
import httpx

# Typing
from typing import Any, NamedTuple, Optional
from django.template.loader import render_to_string

from govapp import settings
from govapp.common.utils import handle_http_exceptions
import xml.etree.ElementTree as ET # Import the XML parser

# Logging
log = logging.getLogger(__name__)

# Keys whose values are masked when a store request body is logged.
_SECRET_KEYS = {"password", "passwd", "WFSDataStoreFactory:PASSWORD"}


def _mask_secrets(obj: Any) -> None:
    """Replaces secret values in a parsed store JSON with '***', in place."""
    if isinstance(obj, dict):
        # Connection parameter entries look like {"@key": "passwd", "$": "..."}
        if obj.get("@key") in _SECRET_KEYS and "$" in obj:
            obj["$"] = "***"
        for key, value in obj.items():
            if key in _SECRET_KEYS and isinstance(value, str):
                obj[key] = "***"
            else:
                _mask_secrets(value)
    elif isinstance(obj, list):
        for item in obj:
            _mask_secrets(item)


# Timeout of each request made by the layer health check.
HEALTH_CHECK_TIMEOUT_SECONDS = 30.0


class LayerMapCheckResult(NamedTuple):
    """Result of GeoServer.check_layer_map()."""
    error: Optional[str]  # None if GeoServer returned the map
    url: str  # URL of the last request sent (credentials are sent in a header, not in the URL)


def _response_error_text(response: httpx.Response) -> str:
    """Returns a short error text for an unexpected GeoServer response."""
    text = f"HTTP {response.status_code}"
    location = response.headers.get("location")
    if location:
        text += f" (redirect to {location})"
    body = response.text.strip()
    # For a WMS ServiceException, keep only the exception text: the XML declaration and
    # DOCTYPE would otherwise fill most of the 300 characters
    exceptions = re.findall(r"<ServiceException(?:\s[^>]*)?>(.*?)</ServiceException>", body, flags=re.DOTALL)
    if exceptions:
        body = " ".join(html.unescape(" ".join(exception.split())) for exception in exceptions)
    if body:
        text += f": {body[:300]}"
    return text


def _data_for_log(data: str) -> str:
    """Returns a store request body for logging, with secret values masked."""
    try:
        obj = json.loads(data)
    except ValueError:
        # Not parsable, so secrets cannot be masked: do not log the body.
        return "(not shown: not valid JSON)"
    _mask_secrets(obj)
    return json.dumps(obj)


class GeoServer:
    """GeoServer Abstraction."""

    def __init__(
        self,
        service_url: str,
        username: str,
        password: str,
    ) -> None:
        """Instantiates the GeoServer Abstraction.

        Args:
            service_url (str): URL to the GeoServer service.
            username (str): Username for the GeoServer service.
            password (str): Password for the GeoServer service.
        """
        # Instance Attributes
        self.service_url = service_url
        self.username = username
        self.password = password

        # Strip Trailing Slash from Service URL
        self.service_url = self.service_url.rstrip("/")
    
    @property
    def auth(self):
        return (self.username, self.password)

    @property
    def headers_json(self):
        return {"content-type": "application/json","Accept": "application/json"}

    @handle_http_exceptions(log)
    def create_or_update_cached_layer(self, layer_name, service_type, create_cached_layer=True, expire_server_cache_after_n_seconds=0, expire_client_cache_after_n_seconds=0):
        from govapp.apps.catalogue.models.catalogue_entries import CatalogueEntryType

        # Construct URL
        url = f"{self.service_url}/gwc/rest/layers/{layer_name}.json"
        log.info(f'Creating/Updating the cached layer... url: [{url}]')
        
        template = loader.get_template('govapp/geoserver/gwc_layer_setting.xml')
        response = httpx.put(
            url=url,
            auth=(self.username, self.password),
            headers={'content-type':'text/xml'},
            data=template.render({
                'layer_name': layer_name,
                'service_type': service_type,
                'create_cached_layer': create_cached_layer,
                'expire_cache': expire_server_cache_after_n_seconds,
                'expire_clients': expire_client_cache_after_n_seconds,
                'CatalogueEntryType': CatalogueEntryType
            })
        )

        response.raise_for_status()

        if response.status_code == 201:
            log.info(f"Cached layer: [{layer_name}] created successfully in the geoserver: [{self.service_url}].")
        elif response.status_code == 200:
            log.info(f"Cached layer: [{layer_name}] updated successfully in the geoserver: [{self.service_url}].")
        else:
            log.error(f"Failed to create/update the cached layer: [{layer_name}] in the geoserver: [{self.service_url}].  {response.status_code} {response.text}")
        # Layer exists, proceed with deletion

    @handle_http_exceptions(log)
    def delete_cached_layer(self, layer_name: str) -> None:
        """Deletes the GWC tile layer configuration for the layer, if it exists."""
        url = f"{self.service_url}/gwc/rest/layers/{layer_name}.json"
        log.info(f'Deleting the cached layer (if it exists)... url: [{url}]')

        response = httpx.delete(url=url, auth=(self.username, self.password))

        if response.status_code == 404:
            log.info(f'No cached layer to delete for [{layer_name}] (already absent).')
            return

        # Some GeoServer/GWC versions return 500 with an "Unknown layer" message
        # instead of 404 when the tile layer configuration does not exist.
        if response.status_code == 500 and 'unknown layer' in response.text.lower():
            log.info(f'No cached layer to delete for [{layer_name}] (already absent - GeoServer returned 500 Unknown layer).')
            return

        response.raise_for_status()
        log.info(f'Cached layer deleted for [{layer_name}].')

    @handle_http_exceptions(log)
    def create_store_if_not_exists(self, workspace_name, store_name, data, datastore_type='datastores'):
        # URL to check the existence of the store
        store_get_url = f"{self.service_url}/rest/workspaces/{workspace_name}/{datastore_type}/{store_name}"
        log.info(f'store_get_url: {store_get_url}')

        # Check if Store Exists
        log.info(f'Checking if the store exists...')
        with httpx.Client(auth=(self.username, self.password)) as client:
            response = client.get(store_get_url, headers=self.headers_json)

        # data = data.replace('\n', '')
        # Decide whether to perform a POST or PUT request based on the existence of the store
        if response.status_code == 404: 
            # Store does not exist, perform a POST request
            url = f"{self.service_url}/rest/workspaces/{workspace_name}/{datastore_type}"

            log.info(f'Store: [{store_name}] does not exist. Performing POST request to create the store.')
            log.info(f'POST url: {url}')
            log.info(f'data: {_data_for_log(data)}')
            with httpx.Client(auth=(self.username, self.password)) as client:
                response = client.post(url=url, headers=self.headers_json, data=data)
        else:
            # Store exists, perform a PUT request
            log.info(f'Store: [{store_name}] exists. Performing PUT request to update the store.')
            log.info(f'PUT url: {store_get_url}')
            log.info(f'data: {_data_for_log(data)}')
            with httpx.Client(auth=(self.username, self.password)) as client:
                response = client.put(url=store_get_url, headers=self.headers_json, data=data)
            
        return response

    def _stream_file(self, filepath: pathlib.Path, chunk_size: int = 1024 * 1024):
        """Generator function to stream file in chunks.

        Args:
            filepath (pathlib.Path): Path to the file to stream.
            chunk_size (int): Size of chunks to read.

        Yields:
            Generator[bytes, None, None]: File chunks as bytes.
        """
        with open(filepath, 'rb') as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                yield chunk
    
    def _update_gpkg_datastore_params(
        self,
        workspace: str,
        store_name: str,
        params_to_update: dict
    ) -> None:
        """
        Updates specific connection parameters for an existing GeoPackage datastore
        """
        if not params_to_update:
            log.info("No datastore parameters to update.")
            return

        log.info(f"Updating datastore [{store_name}] with parameters: [{params_to_update}]")
        datastore_url = f"{self.service_url}/rest/workspaces/{workspace}/datastores/{store_name}.json"

        try:
            with requests.Session() as session:
                session.auth = (self.username, self.password)
                headers = {'Content-type': 'application/json', 'Accept': 'application/json'}

                # Step 1: GET the current datastore configuration
                log.info("Fetching current datastore configuration...")
                get_response = session.get(datastore_url, headers=headers)
                get_response.raise_for_status()
                datastore_data = get_response.json()
                log.debug(f"Retrieved datastore configuration:\n{json.dumps(datastore_data, indent=2)}")

                # Step 2: Modify the connection parameters in the correct structure
                log.info("Modifying connection parameters...")
                connection_params = datastore_data.setdefault("dataStore", {}).setdefault("connectionParameters", {})
                entry_list = connection_params.setdefault("entry", [])

                # For each parameter we want to update...
                for key_to_update, value_to_update in params_to_update.items():
                    found_and_updated = False
                    # ...iterate through the existing entries...
                    for entry_item in entry_list:
                        # ...and if we find a matching key...
                        if entry_item.get("@key") == key_to_update:
                            # ...update its value and mark it as found.
                            entry_item["$"] = str(value_to_update)
                            found_and_updated = True
                            break # Move to the next parameter to update
                    
                    # If after checking all entries, we didn't find the key...
                    if not found_and_updated:
                        # ...it means we need to add a new entry to the list.
                        log.info(f"Key '{key_to_update}' not found, adding it as a new entry.")
                        entry_list.append({"@key": key_to_update, "$": str(value_to_update)})

                log.debug(f"Sending updated datastore configuration:\n{json.dumps(datastore_data, indent=2)}")

                # Step 3: PUT the updated configuration back to the server
                log.info("Sending updated configuration to GeoServer...")
                put_response = session.put(datastore_url, json=datastore_data, headers=headers)
                put_response.raise_for_status()
                log.info(f"Successfully updated datastore '{store_name}'.")

        except requests.exceptions.HTTPError as e:
            log.error(f"Failed to update datastore '{store_name}'. Status: {e.response.status_code}, Response: {e.response.text}")
            raise
        except (KeyError, TypeError) as e:
            log.error(f"Failed to parse datastore configuration for '{store_name}'. Structure might be unexpected. Details: {e}")
            raise

    @handle_http_exceptions(log)
    def upload_geopackage(
        self,
        workspace: str,
        layer: str,
        filepath: pathlib.Path,
        chunk_size: Optional[int] = 1024 * 1024,  # 1MB chunks by default
        memory_map_size: Optional[int] = None,
    ) -> None:
        """Uploads a Geopackage file to the GeoServer.

        Args:
            workspace (str): Workspace to upload files to.
            layer (str): Name of the layer to upload GeoPackage for.
            filepath (pathlib.Path): Path to the Geopackage file to upload.
            chunk_size (Optional[int]): Size of chunks for streaming upload (default: 1MB)
        """
        log.info(f"Uploading Geopackage '{filepath}' to GeoServer...")

        # Construct URL
        url = f"{self.service_url}/rest/workspaces/{workspace}/datastores/{layer}/file.gpkg"

        # Set appropriate headers for streaming upload
        headers = {
            'Content-Type': 'application/x-gpkg',  # GeoPackage mime type
            'Transfer-Encoding': 'chunked',
            'Connection': 'keep-alive'
        }
        
        # Set query parameters
        params = {
            'filename': filepath.name,
            'update': 'overwrite',
            'configure': 'all'
            # 'configure': 'none'
        }

        # Add the memory map size to the query parameters ONLY if it's provided.
        # if memory_map_size is not None:
        #     # The key for the query parameter is 'mmap'.
        #     params['mmap'] = str(memory_map_size)

        # Log file size for monitoring
        file_size = filepath.stat().st_size
        log.info(f"File size: {file_size / (1024*1024):.2f} MB")

        with requests.Session() as session:
            # Perform streaming upload
            try:
                response = session.put(
                    url=url,
                    data=self._stream_file(filepath, chunk_size),
                    params=params,
                    headers=headers,
                    auth=(self.username, self.password),
                    timeout=3000.0,  # 50 minutes timeout
                    stream=True
                )

                log.info(f"GeoServer response: '{response.status_code}: {response.text}'")
                response.raise_for_status()

                # --- START: NEW ASYNCHRONOUS TASK HANDLING ---
                if response.status_code == 202:
                    status_url = response.headers.get('Location')
                    if status_url:
                        log.info(f"GeoServer is processing the upload asynchronously. Polling status at: {status_url}")
                        
                        # Poll the status URL until the task is complete
                        max_wait_seconds = 180 # Wait for a maximum of 3 minutes
                        start_time = time.time()
                        while time.time() - start_time < max_wait_seconds:
                            try:
                                status_response = session.get(status_url, auth=(self.username, self.password))
                                status_response.raise_for_status()
                                status_data = status_response.json()
                                task_status = status_data.get('task', {}).get('state', 'PENDING').upper()

                                if task_status == 'FINISHED':
                                    log.info("GeoServer asynchronous processing finished successfully.")
                                    return # The task is complete
                                elif task_status in ['RUNNING', 'PENDING']:
                                    log.info(f"Task status: {task_status}. Waiting...")
                                    time.sleep(5) # Wait 5 seconds before polling again
                                else: # FAILED, ABORTED
                                    error_message = status_data.get('task', {}).get('error', {}).get('message', 'Unknown error')
                                    log.error(f"GeoServer task failed with status '{task_status}': {error_message}")
                                    raise RuntimeError(f"GeoServer task failed: {error_message}")

                            except requests.exceptions.RequestException as e:
                                log.error(f"Error polling task status: {e}")
                                time.sleep(5)
                        
                        # If the loop finishes without returning, it timed out
                        raise RuntimeError("GeoServer task timed out after waiting for 3 minutes.")
                    else:
                        log.warning("GeoServer returned 202 but no Location header. Waiting a fixed time.")
                        time.sleep(5) # Fallback delay
                        return
                # --- END: NEW ASYNCHRONOUS TASK HANDLING ---

            except requests.exceptions.RequestException as e:
                log.error(f'Upload failed: [{str(e)}]')
                raise

            # --- START: DATATORE CONFIGURATION UPDATE STEP ---
            # After the file upload (and async task) is successful,
            # explicitly update the datastore's connection parameters.
            if memory_map_size is not None:
                try:
                    # The connection parameter key for memory map size is "memory map size"
                    params_to_update = {"memory map size": str(memory_map_size)}
                    self._update_gpkg_datastore_params(workspace, layer, params_to_update)
                except Exception as e:
                    # Log a warning but don't fail the entire upload if only the config update fails
                    log.warning(f"File was uploaded successfully, but failed to update memory map size for store [{layer}]. Please check manually. Error: {e}")
            # --- END: DATATORE CONFIGURATION UPDATE STEP ---

    @handle_http_exceptions(log)
    def upload_tif(
        self,
        workspace: str,
        layer: str,
        filepath: pathlib.Path,
        chunk_size: Optional[int] = 1024 * 1024  # 1MB chunks by default
    ) -> None:
        """Uploads a GeoTIFF file. It forcefully attempts to clean up any pre-existing 
        resources (layer and store) before uploading, ignoring 404 errors on delete."""
        log.info(f"Preparing to upload GeoTiff '{filepath.name}' as resource '{layer}' in workspace '{workspace}'")

        # --- START: FORCEFUL PRE-FLIGHT CLEANUP ---
        # This approach attempts to delete both layer and store, ignoring 'Not Found' errors.
        # This is more robust against inconsistencies where GET might fail but the resource exists.
        try:
            with requests.Session() as session:
                session.auth = (self.username, self.password)

                # Define URLs for both the layer and the store
                # The layer name in the URL must be prefixed with the workspace
                layer_delete_url = f"{self.service_url}/rest/layers/{workspace}:{layer}"
                store_delete_url = f"{self.service_url}/rest/workspaces/{workspace}/coveragestores/{layer}?recurse=true"

                # Step 1: Attempt to delete the LAYER first.
                # An orphaned layer can prevent a store with the same name from being created.
                log.info(f"Attempting to delete layer (if it exists): {layer_delete_url}")
                layer_del_response = session.delete(layer_delete_url, timeout=(15, 120))
                if layer_del_response.status_code == 200:
                    log.info(f"Successfully deleted layer '{layer}'.")
                elif layer_del_response.status_code == 404:
                    log.info(f"Layer '{layer}' did not exist; no action needed.")
                else:
                    # If deletion fails for any other reason, raise an error.
                    layer_del_response.raise_for_status()

                # Step 2: Attempt to delete the COVERAGE STORE.
                # Using recurse=true is a good practice, though the layer might be gone already.
                log.info(f"Attempting to delete coverage store (if it exists): {store_delete_url}")
                store_del_response = session.delete(store_delete_url, timeout=(15, 120))
                if store_del_response.status_code == 200:
                    log.info(f"Successfully deleted coverage store '{layer}'.")
                elif store_del_response.status_code == 404:
                    log.info(f"Coverage store '{layer}' did not exist; no action needed.")
                else:
                    store_del_response.raise_for_status()
                
                log.info(f"Pre-flight cleanup complete for resource '{layer}'.")

        except requests.exceptions.RequestException as e:
            log.error(f"An error occurred during pre-flight cleanup for resource '{layer}': {e}")
            raise
        # --- END: FORCEFUL PRE-FLIGHT CLEANUP ---


        # --- UPLOAD LOGIC (This part remains the same) ---
        upload_url = f"{self.service_url}/rest/workspaces/{workspace}/coveragestores/{layer}/file.geotiff"
        headers = {'Content-Type': 'image/tiff'}
        params = {'filename': layer, 'configure': 'all'}
        file_size = filepath.stat().st_size
        log.info(f"File size: {file_size / (1024*1024):.2f} MB. Starting streaming upload...")

        # The rest of the function (the PUT request) remains identical to your current version.
        # ... (your existing try/except block for the PUT request) ...
        try:
            with requests.Session() as session:
                response = session.put(
                    url=upload_url,
                    data=self._stream_file(filepath, chunk_size),
                    params=params,
                    headers=headers,
                    auth=(self.username, self.password),
                    timeout=(15, 3000.0),
                    stream=True
                )
                log.info(f"GeoServer response: [{response.status_code}]: [{response.text}]")
                response.raise_for_status()
                log.info(f"Successfully uploaded GeoTIFF and created resource '{layer}'.")
        except requests.exceptions.HTTPError as e:
            log.error(
                f"HTTP Error during upload for store '{layer}'. "
                f"Status Code: {e.response.status_code}. Response: {e.response.text}"
            )
            raise
        except requests.exceptions.RequestException as e:
            log.error(f"An unexpected error occurred during upload for store '{layer}'. Details: {e}")
            raise

    def _build_file_url(
        self,
        file_path: pathlib.Path,
        geoserver_data_dir: Optional[pathlib.Path] = None,
    ) -> str:
        """Builds a GeoServer file URL for an external file reference.

        When ``geoserver_data_dir`` is provided and ``file_path`` is under it, returns a
        ``file:data/<relative>`` URL so that GeoServer resolves the path internally relative
        to its data directory.  This bypasses the GeoServer 2.23+ filesystem sandbox
        canonical-path check that rejects SMB/Azure File Share mounted paths.

        Otherwise falls back to an absolute ``file://<path>`` URL.
        """
        if geoserver_data_dir is not None:
            try:
                rel = file_path.relative_to(geoserver_data_dir)
                # GeoServer resolves "file:<rel>" relative to its data directory.
                # e.g. file_path=/opt/geoserver_data/data/ws/name/f.tif,
                # data_dir=/opt/geoserver_data → rel=data/ws/name/f.tif
                # → URL: file:data/ws/name/f.tif  ("data/" is the actual subdir name)
                return f"file:{rel}"
            except ValueError:
                log.warning(
                    f"File path '{file_path}' is not under geoserver_data_dir "
                    f"'{geoserver_data_dir}'; falling back to absolute file URL."
                )
        return f"file://{file_path}"

    @handle_http_exceptions(log)
    def configure_geopackage_from_path(
        self,
        workspace: str,
        layer: str,
        file_path_on_volume: pathlib.Path,
        memory_map_size: Optional[int] = None,
        geoserver_data_dir: Optional[pathlib.Path] = None,
    ) -> None:
        """Configures a GeoPackage datastore in GeoServer using a file already present on the
        shared Docker volume (no HTTP file upload).

        Uses the GeoServer catalog REST API in two steps (datastore creation then featuretype
        creation) rather than the external.gpkg PUT endpoint.  The external.gpkg endpoint
        triggers GeoServer 2.23+ sandbox canonical-path checks which reject SMB / Azure File
        Share mounted paths even when the file URL is otherwise correct.  The catalog API
        just writes configuration without touching the file, bypassing the check.

        Args:
            workspace: GeoServer workspace name.
            layer: Datastore and layer name.
            file_path_on_volume: Absolute path to the .gpkg file as seen by GeoServer
                (i.e. the GeoServer-side mount path on the shared Docker volume).
            memory_map_size: Optional memory map size parameter for large GeoPackage files.
            geoserver_data_dir: GeoServer data directory root. When provided and the file
                is under this directory, uses ``file:data/<relative>`` URL format to bypass
                the GeoServer 2.23+ filesystem sandbox canonical-path check on SMB mounts.
        """
        log.info(
            f"Configuring GeoPackage store '{layer}' in workspace '{workspace}' "
            f"from volume path '{file_path_on_volume}'"
        )

        # Pre-flight cleanup: delete any stale layer and datastore so that
        # creation of the new store is not blocked by an existing resource.
        layer_delete_url = f"{self.service_url}/rest/layers/{workspace}:{layer}"
        store_delete_url = (
            f"{self.service_url}/rest/workspaces/{workspace}"
            f"/datastores/{layer}?recurse=true"
        )
        coverage_store_delete_url = (
            f"{self.service_url}/rest/workspaces/{workspace}"
            f"/coveragestores/{layer}?recurse=true"
        )

        try:
            with requests.Session() as session:
                session.auth = (self.username, self.password)

                log.info(f"Attempting to delete layer (if it exists): {layer_delete_url}")
                layer_del = session.delete(layer_delete_url, timeout=(15, 120))
                if layer_del.status_code == 200:
                    log.info(f"Deleted layer '{layer}'.")
                elif layer_del.status_code == 404:
                    log.info(f"Layer '{layer}' did not exist; nothing to delete.")
                else:
                    layer_del.raise_for_status()

                log.info(f"Attempting to delete datastore (if it exists): {store_delete_url}")
                store_del = session.delete(store_delete_url, timeout=(15, 120))
                if store_del.status_code == 200:
                    log.info(f"Deleted datastore '{layer}'.")
                elif store_del.status_code == 404:
                    log.info(f"Datastore '{layer}' did not exist; nothing to delete.")
                else:
                    store_del.raise_for_status()

                # GeoServer store names are unique per workspace across all store types, so a
                # leftover coveragestore from a prior GeoTIFF publication must also be removed.
                log.info(f"Attempting to delete coverage store (if it exists): {coverage_store_delete_url}")
                coverage_store_del = session.delete(coverage_store_delete_url, timeout=(15, 120))
                if coverage_store_del.status_code == 200:
                    log.info(f"Deleted coverage store '{layer}'.")
                elif coverage_store_del.status_code == 404:
                    log.info(f"Coverage store '{layer}' did not exist; nothing to delete.")
                else:
                    coverage_store_del.raise_for_status()

                log.info(f"Pre-flight cleanup complete for resource '{layer}'.")
        except requests.exceptions.RequestException as e:
            log.error(f"Pre-flight cleanup failed for resource '{layer}': {e}")
            raise

        # Configure the datastore using the catalog REST API (two-step: store then featuretype).
        # We deliberately avoid the external.gpkg PUT endpoint because GeoServer 2.23+
        # runs a sandbox canonical-path check on the file URL inside that handler, which
        # rejects SMB / Azure File Share mounts even when the path is nominally correct.
        # The catalog API just writes the store configuration without touching the file.
        file_url = self._build_file_url(file_path_on_volume, geoserver_data_dir)
        log.info(f"Using file URL: '{file_url}'")

        datastores_url = (
            f"{self.service_url}/rest/workspaces/{workspace}/datastores.json"
        )
        featuretype_url = (
            f"{self.service_url}/rest/workspaces/{workspace}"
            f"/datastores/{layer}/featuretypes.json"
        )
        store_payload = {
            "dataStore": {
                "name": layer,
                "type": "GeoPackage",
                "enabled": True,
                "workspace": {"name": workspace},
                "connectionParameters": {
                    "entry": [
                        {"@key": "database", "$": file_url},
                        {"@key": "dbtype", "$": "geopkg"},
                    ]
                },
            }
        }
        # nativeName must match the layer name written into the GeoPackage by ogr2ogr.
        # The conversion always uses -nln <layer>, so nativeName == layer.
        featuretype_payload = {
            "featureType": {
                "name": layer,
                "nativeName": layer,
            }
        }

        with requests.Session() as session:
            session.auth = (self.username, self.password)

            # Step 1: create the datastore (just writes catalog config, no file I/O).
            log.info(f"Creating GeoPackage datastore via catalog API: {datastores_url}")
            resp_store = session.post(
                url=datastores_url,
                json=store_payload,
                timeout=(15, 60.0),
            )
            log.info(f"Datastore response: '{resp_store.status_code}: {resp_store.text}'")
            if not resp_store.ok:
                raise requests.HTTPError(
                    f"{resp_store.status_code} {resp_store.reason} at {datastores_url}: {resp_store.text}",
                    response=resp_store,
                )

            # Step 2: create the featuretype (layer) from the store.
            # GeoServer reads the GeoPackage file during this step, which can be slow
            # for large files — allow up to 50 minutes for the read.
            log.info(f"Creating featuretype (layer) via catalog API: {featuretype_url}")
            resp_ft = session.post(
                url=featuretype_url,
                json=featuretype_payload,
                timeout=(15, 3000.0),
            )
            log.info(f"Featuretype response: '{resp_ft.status_code}: {resp_ft.text}'")
            if not resp_ft.ok:
                raise requests.HTTPError(
                    f"{resp_ft.status_code} {resp_ft.reason} at {featuretype_url}: {resp_ft.text}",
                    response=resp_ft,
                )

        if memory_map_size is not None:
            try:
                self._update_gpkg_datastore_params(workspace, layer, {"memory map size": str(memory_map_size)})
            except Exception as e:
                log.warning(
                    f"GeoPackage store configured from path, but failed to update memory map size "
                    f"for store '{layer}'. Please check manually. Error: {e}"
                )

    @handle_http_exceptions(log)
    def configure_geotiff_from_path(
        self,
        workspace: str,
        layer: str,
        file_path_on_volume: pathlib.Path,
        geoserver_data_dir: Optional[pathlib.Path] = None,
        declared_srs: Optional[str] = None,
    ) -> None:
        """Configures a GeoTIFF coveragestore in GeoServer using a file already present on the
        shared Docker volume (no HTTP file upload).

        Mirrors the pre-flight cleanup logic from :meth:`upload_tif` so that any stale layer
        or coveragestore is removed before the new one is created, then uses GeoServer's
        external file reference API (PUT .../coveragestores/{store}/external.geotiff).

        Args:
            workspace: GeoServer workspace name.
            layer: Coveragestore and layer name.
            file_path_on_volume: Absolute path to the .tif file as seen by GeoServer
                (i.e. the GeoServer-side mount path on the shared Docker volume).
            geoserver_data_dir: GeoServer data directory root. When provided and the file
                is under this directory, uses ``file:data/<relative>`` URL format to bypass
                the GeoServer 2.23+ filesystem sandbox canonical-path check on SMB mounts.
            declared_srs: SRS set on the publish channel (e.g. 'EPSG:3577'). Works like
                Declared SRS in GeoServer: if GeoServer cannot identify the CRS of the
                file, this value is declared as its CRS ("Force declared"); if GeoServer
                identifies a different CRS, the layer is reprojected to this value
                ("Reproject native to declared"). If GeoServer cannot identify the CRS and
                no value is given, the layer and store are removed and an error is raised,
                because a layer without a CRS breaks the WMS GetCapabilities document.
        """
        log.info(
            f"Configuring GeoTIFF store '{layer}' in workspace '{workspace}' "
            f"from volume path '{file_path_on_volume}'"
        )

        # Pre-flight cleanup: delete any stale layer and coveragestore so that
        # creation of the new store is not blocked by an existing resource.
        layer_delete_url = f"{self.service_url}/rest/layers/{workspace}:{layer}"
        store_delete_url = (
            f"{self.service_url}/rest/workspaces/{workspace}"
            f"/coveragestores/{layer}?recurse=true"
        )
        data_store_delete_url = (
            f"{self.service_url}/rest/workspaces/{workspace}"
            f"/datastores/{layer}?recurse=true"
        )

        try:
            with requests.Session() as session:
                session.auth = (self.username, self.password)

                log.info(f"Attempting to delete layer (if it exists): {layer_delete_url}")
                layer_del = session.delete(layer_delete_url, timeout=(15, 120))
                if layer_del.status_code == 200:
                    log.info(f"Deleted layer '{layer}'.")
                elif layer_del.status_code == 404:
                    log.info(f"Layer '{layer}' did not exist; nothing to delete.")
                else:
                    layer_del.raise_for_status()

                log.info(f"Attempting to delete coverage store (if it exists): {store_delete_url}")
                store_del = session.delete(store_delete_url, timeout=(15, 120))
                if store_del.status_code == 200:
                    log.info(f"Deleted coverage store '{layer}'.")
                elif store_del.status_code == 404:
                    log.info(f"Coverage store '{layer}' did not exist; nothing to delete.")
                else:
                    store_del.raise_for_status()

                # GeoServer store names are unique per workspace across all store types, so a
                # leftover datastore from a prior GeoPackage publication must also be removed.
                log.info(f"Attempting to delete datastore (if it exists): {data_store_delete_url}")
                data_store_del = session.delete(data_store_delete_url, timeout=(15, 120))
                if data_store_del.status_code == 200:
                    log.info(f"Deleted datastore '{layer}'.")
                elif data_store_del.status_code == 404:
                    log.info(f"Datastore '{layer}' did not exist; nothing to delete.")
                else:
                    data_store_del.raise_for_status()

                log.info(f"Pre-flight cleanup complete for resource '{layer}'.")
        except requests.exceptions.RequestException as e:
            log.error(f"Pre-flight cleanup failed for resource '{layer}': {e}")
            raise

        # Configure the coveragestore using the catalog REST API (two-step: store then coverage).
        # We deliberately avoid the external.geotiff PUT endpoint because GeoServer 2.23+
        # runs a sandbox canonical-path check on the file URL inside that handler, which
        # rejects SMB / Azure File Share mounts even when the path is nominally correct.
        # The catalog API just writes the store configuration without touching the file.
        file_url = self._build_file_url(file_path_on_volume, geoserver_data_dir)
        log.info(f"Using file URL: '{file_url}'")

        # POST to the collection URL creates a new store.
        stores_url = (
            # Ref: https://docs.geoserver.org/stable/en/user/rest/api/coveragestores.html
            f"{self.service_url}/rest/workspaces/{workspace}/coveragestores.json"
        )
        coverage_url = (
            # Ref: https://docs.geoserver.org/stable/en/user/rest/api/coverages.html
            f"{self.service_url}/rest/workspaces/{workspace}/coveragestores/{layer}/coverages.json"
        )
        store_payload = {
            "coverageStore": {
                "name": layer,
                "type": "GeoTIFF",
                "enabled": True,
                "workspace": {"name": workspace},
                "url": file_url,
            }
        }
        # nativeName must match the GeoTIFF's internal coverage name, which GeoServer
        # derives from the filename stem.
        native_name = file_path_on_volume.stem
        coverage_payload = {
            "coverage": {
                "name": layer,
                "nativeName": native_name,
            }
        }

        with requests.Session() as session:
            session.auth = (self.username, self.password)

            # Step 1: create the coverage store (just writes catalog config, no file I/O).
            log.info(f"Creating coverage store via catalog API: {stores_url}")
            resp_store = session.post(
                url=stores_url,
                json=store_payload,
                timeout=(15, 60.0),
            )
            log.info(f"Coverage store response: '{resp_store.status_code}: {resp_store.text}'")
            if not resp_store.ok:
                raise requests.HTTPError(
                    f"{resp_store.status_code} {resp_store.reason} at {stores_url}: {resp_store.text}",
                    response=resp_store,
                )

            # Step 2: create the coverage (layer) from the store.
            # GeoServer reads the GeoTIFF file during this step, which can be slow
            # for large files — allow up to 50 minutes for the read.
            log.info(f"Creating coverage (layer) via catalog API: {coverage_url}")
            resp_coverage = session.post(
                url=coverage_url,
                json=coverage_payload,
                timeout=(15, 3000.0),
            )
            log.info(f"Coverage response: '{resp_coverage.status_code}: {resp_coverage.text}'")
            if not resp_coverage.ok:
                raise requests.HTTPError(
                    f"{resp_coverage.status_code} {resp_coverage.reason} at {coverage_url}: {resp_coverage.text}",
                    response=resp_coverage,
                )

            # Step 3: apply the declared SRS. GeoServer leaves "srs" empty when it cannot
            # identify the CRS of the file (e.g. a WKT without an EPSG code).
            resource_url = (
                f"{self.service_url}/rest/workspaces/{workspace}"
                f"/coveragestores/{layer}/coverages/{layer}.json"
            )
            resp_resource = session.get(resource_url, timeout=(15, 60.0))
            resp_resource.raise_for_status()
            native_srs = resp_resource.json().get("coverage", {}).get("srs")

            if not native_srs and not declared_srs:
                log.error(
                    f"GeoServer cannot identify the CRS of GeoTIFF '{layer}' and no SRS is set "
                    f"on the publish entry. Removing the layer and coverage store."
                )
                session.delete(layer_delete_url, timeout=(15, 120))
                session.delete(store_delete_url, timeout=(15, 120))
                raise ValueError(
                    f"GeoServer cannot identify the CRS of GeoTIFF '{layer}'. Set the SRS on the "
                    f"GeoServer publish entry or fix the CRS in the file."
                )

            if not declared_srs or declared_srs.upper() == (native_srs or "").upper():
                return

            if native_srs:
                projection_policy = "REPROJECT_TO_DECLARED"
                log.info(f"Reprojecting GeoTIFF '{layer}' from '{native_srs}' to '{declared_srs}'.")
            else:
                projection_policy = "FORCE_DECLARED"
                log.warning(
                    f"GeoServer cannot identify the CRS of GeoTIFF '{layer}'. "
                    f"Declaring '{declared_srs}' (Force declared)."
                )
            resp_srs = session.put(
                url=resource_url,
                params={"recalculate": "nativebbox,latlonbbox"},
                json={"coverage": {"srs": declared_srs, "projectionPolicy": projection_policy}},
                timeout=(15, 3000.0),
            )
            log.info(f"Declared SRS response: '{resp_srs.status_code}: {resp_srs.text}'")
            if not resp_srs.ok:
                raise requests.HTTPError(
                    f"{resp_srs.status_code} {resp_srs.reason} at {resource_url}: {resp_srs.text}",
                    response=resp_srs,
                )

    @handle_http_exceptions(log)
    def create_layer_from_coveragestore(self, workspace: str, layer: str) -> None:
        """
        Creates a layer in GeoServer from an existing coverage store.

        Args:
            workspace (str): Workspace where the coverage store exists.
            layer (str): Name of the layer to create in GeoServer.
        """
        try:
            response_data = self.get_layer_details(layer)
        except Exception as e:
            log.error(f'Failed to get layer details: [{layer}].  {str(e)}')
            raise
        response_data['layer']['resource']['srs'] = "EPSG:26918"
        response_data['layer']['resource']['boundingBox'] = {
                "nativeBoundingBox": {
                    "minx": -180,
                    "miny": -90,
                    "maxx": 180,
                    "maxy": 90,
                    "crs": "EPSG:26918"
                },
                "latLonBoundingBox": {
                    "minx": -180,
                    "miny": -90,
                    "maxx": 180,
                    "maxy": 90,
                    "crs": "EPSG:26918"
                }
            }
        log.info(f'layer_data: [{response_data}]')
        # Log
        log.info(f"Creating layer '{layer}' in workspace '{workspace}'")

        # Construct URL for layers endpoint
        layers_url = f"{self.service_url}/rest/layers/{workspace}:{layer}.json"

        # Perform POST request to create the layer
        response = httpx.put(
            url=layers_url,
            content=json.dumps(response_data),
            headers=self.headers_json,
            auth=(self.username, self.password),
            timeout=3000.0
        )

        # Log GeoServer response
        log.info(f"GeoServer response: '{response.status_code}: {response.text}'")

        # Check response status
        response.raise_for_status()

    def upload_store_wms(self, workspace, store_name, context) -> None:
        """Uploads a Geopackage file to the GeoServer.

        Args:
            workspace (str): Workspace to upload files to.
            layer (str): Name of the layer to upload GeoPackage for.
            filepath (pathlib.Path): Path to the Geopackage file to upload.
        """
        # Log
        log.info(f"Uploading WMS Store to GeoServer...")
        
        data = render_to_string('govapp/geoserver/wms/wms_store.json', context)

        response = self.create_store_if_not_exists(workspace, store_name, data, datastore_type='wmsstores')
        
        # Log
        log.info(f"GeoServer WMS response: '{response.status_code}: {response.text}'")
        
        # Check Response
        response.raise_for_status()

    @handle_http_exceptions(log)
    def upload_layer_wms(
            self,
            workspace,
            store_name,
            layer_name,
            context
        ) -> None:
            """Uploads a Geopackage file to the GeoServer.

            Args:
                workspace (str): Workspace to upload files to.
                layer (str): Name of the layer to upload GeoPackage for.
                filepath (pathlib.Path): Path to the Geopackage file to upload.
            """
            # Log
            log.info(f"Uploading WMS Layer to GeoServer...")
            
            xml_data = render_to_string('govapp/geoserver/wms/wms_layer.json', context)
            log.info(f'data: { xml_data }')

            layer_get_url = f"{self.service_url}/rest/workspaces/{workspace}/wmsstores/{store_name}/wmslayers/{layer_name}"
            log.info(f'layer_get_url: {layer_get_url}')

            # Check if Layer Exists
            log.info(f'Checking if the layer exists...')
            response = httpx.get(
                url=layer_get_url+"",
                auth=(self.username, self.password),
                headers=self.headers_json,
                timeout=120.0
            )

            log.info(f'Response of the check: { response.status_code }: { response.text }')

            if response.status_code == 200:
                log.info(f"Layer: {layer_name} exists.  Delete it...")
                response = httpx.delete(
                    url=layer_get_url+"?recurse=true",
                    auth=(self.username, self.password),
                    #data=xml_data,
                    headers=self.headers_json,
                    timeout=120.0
                )
            else:
                log.info(f'Layer: {layer_name} does not exist.')

            # Construct URL
            url = f"{self.service_url}/rest/workspaces/{workspace}/wmsstores/{store_name}/wmslayers/"

            log.info(f'Creat the layer by post request...')
            log.info(f'Post url: { url }')
            log.info(f'data: {xml_data}')
            response = httpx.post(
                url=url,
                auth=(self.username, self.password),
                data=xml_data,
                headers=self.headers_json,
                timeout=3000
            )

            log.info(f'Response of the create: { response.status_code }: { response.text }')
            
            # Check Response
            response.raise_for_status()        

    def upload_store_postgis(self, workspace, store_name, context) -> None:
        """Uploads a Geopackage file to the GeoServer.

        Args:
            workspace (str): Workspace to upload files to.
            layer (str): Name of the layer to upload GeoPackage for.
            filepath (pathlib.Path): Path to the Geopackage file to upload.
        """
        # Log
        log.info(f"Uploading POSTGIS Store to GeoServer...")
        
        data = render_to_string('govapp/geoserver/postgis/postgis_store.json', context)
        # data_update = render_to_string('govapp/geoserver/postgis/postgis_store_update.json', context)

        response = self.create_store_if_not_exists(workspace, store_name, data)

        # Log
        log.info(f"GeoServer POSTGIS response: '{response.status_code}: {response.text}'")
        
        # Check Response
        response.raise_for_status()     

    def upload_store_wfs(self, workspace, store_name, context) -> None:
        """Uploads a Geopackage file to the GeoServer.

        Args:
            workspace (str): Workspace to upload files to.
            layer (str): Name of the layer to upload GeoPackage for.
            filepath (pathlib.Path): Path to the Geopackage file to upload.
        """
        # Log
        log.info(f"Uploading WFS Store to GeoServer")
        
        data = render_to_string('govapp/geoserver/wfs/wfs_store.json', context)
        
        response = self.create_store_if_not_exists(workspace, store_name, data)
        
        # Log
        log.info(f"GeoServer WFS response: '{response.status_code}: {response.text}'")
        
        # Check Response
        response.raise_for_status()    

    @handle_http_exceptions(log)
    def upload_layer_wfs(
            self,
            workspace,
            store_name,
            layer_name,
            context
        ) -> None:
        """Uploads a Geopackage file to the GeoServer.

        Args:
            workspace (str): Workspace to upload files to.
            layer (str): Name of the layer to upload GeoPackage for.
            filepath (pathlib.Path): Path to the Geopackage file to upload.
        """
        # --- START OF ROBUST CONTEXT PREPARATION ---
        # 1. Force override_bbox to True
        context['override_bbox'] = True

        # 2. Ensure CRS is not empty
        context['native_crs'] = context.get('native_crs') or 'EPSG:4326'
        context['crs'] = context.get('crs') or context['native_crs']

        # 3. Ensure Bounding Box values are NOT empty
        # If any value is missing, we populate the entire dictionary with WA defaults.
        nbb = context.get('nativeBoundingBox')
        if not nbb or not nbb.get('minx'):
            log.warning(f"BoundingBox missing in context for {layer_name}. Applying emergency defaults.")
            # Default to Western Australia bounds
            context['nativeBoundingBox'] = {
                'minx': 112.9,
                'maxx': 129.0,
                'miny': -35.2,
                'maxy': -13.5,
                'crs': context['native_crs']
            }
        
        lbb = context.get('latLonBoundingBox')
        if not lbb or not lbb.get('minx'):
            context['latLonBoundingBox'] = {
                'minx': 112.9,
                'maxx': 129.0,
                'miny': -35.2,
                'maxy': -13.5,
                'crs': 'EPSG:4326'
            }

        # 4. Identity
        context['name'] = context.get('name') or layer_name
        context['enabled'] = context.get('enabled') if context.get('enabled') is not None else True
        # --- END OF ROBUST CONTEXT PREPARATION ---

        # Log
        log.info(f"Uploading WFS/Postgis Layer to GeoServer...")

        # Render the template        
        data_in_json = render_to_string('govapp/geoserver/wfs/wfs_layer.json', context)

        # Construct URLs
        layer_get_url = f"{self.service_url}/rest/workspaces/{workspace}/datastores/{store_name}/featuretypes/{layer_name}"

        # Check if Layer Exists
        response = httpx.get(
            url=layer_get_url,
            auth=(self.username, self.password),
            headers=self.headers_json,
            timeout=120.0
        )
        log.info(f'Layer existence check response: {response.status_code}')

        if response.status_code == 200:
            log.info(f'Layer: [{layer_name}] exists. Deleting for re-creation...')
            delete_response = httpx.delete(
                url=layer_get_url+"?recurse=true",
                auth=(self.username, self.password),
                headers=self.headers_json,
                timeout=120.0
            )
            log.info(f'Delete response: {delete_response.status_code}: {delete_response.text}')
            delete_response.raise_for_status()
        elif response.status_code == 404:
            log.info(f'Layer: [{layer_name}] does not exist.')
        else:
            log.warning(
                f'Unexpected GET response for layer [{layer_name}]: '
                f'{response.status_code}: {response.text}. '
                f'Attempting delete anyway to avoid "already exists" conflict.'
            )
            delete_response = httpx.delete(
                url=layer_get_url+"?recurse=true",
                auth=(self.username, self.password),
                headers=self.headers_json,
                timeout=120.0
            )
            log.info(f'Delete response: {delete_response.status_code}: {delete_response.text}')
            # 404 is acceptable (layer did not exist); anything else that is an error should raise
            if delete_response.status_code != 404:
                delete_response.raise_for_status()

        # Create the layer
        url = f"{self.service_url}/rest/workspaces/{workspace}/datastores/{store_name}/featuretypes"

        log.info(f'Create the layer by post request...')
        log.info(f'Post url: { url }')
        log.info(f'Post data: {data_in_json}')
        response = httpx.post(
            url=url,
            auth=(self.username, self.password),
            data=data_in_json,
            headers=self.headers_json,
            timeout=300.0
        )
        log.info(f"GeoServer WFS response: '{response.status_code}: {response.text}'")
        
        # Check Response
        response.raise_for_status()

    @handle_http_exceptions(log)
    def upload_style(
        self,
        workspace: str,
        style_name: str,
        new_sld: str,
        use_raw: bool = False
    ):
        """Uploads an SLD Style to the GeoServer.

        Args:
            workspace (str): Workspace to upload files to.
            layer (str): Name of the layer to upload style for.
            name (str): Name of the style.
            sld (str): Style to upload.
        """
        try:
            if not new_sld:
                log.warning(f'SLD is None/empty.  Stop uploading the style: [{style_name}].')
                return False
            
            parameters = ''
            if use_raw:
                parameters = '?raw=true'

            # Retrieve Existing Style
            existing_sld = self.get_style(workspace, style_name)

            # Check if Style Exists
            if not existing_sld:
                # Log
                log.info(f"Creating Style Metadata file: '{style_name}.xml' in GeoServer: [{self.service_url}]...")

                # Create the Style
                url = f"{self.service_url}/rest/workspaces/{workspace}/styles{parameters}"

                # Perform Request
                response = httpx.post(
                    url=url,
                    json={
                        "style": {
                            "name": style_name,
                            "filename": f"{style_name}.sld"
                        }
                    },
                    auth=(self.username, self.password),
                    timeout=120.0
                )

                # Log
                log.info(f"GeoServer response: '{response.status_code}: {response.text}'")

                # Check Response
                response.raise_for_status()

            # Log
            log.info(f"Creating/Updating the Style '{style_name}.sld' in the GeoServer: [{self.service_url}]...")

            # Upload the Style
            url = f"{self.service_url}/rest/workspaces/{workspace}/styles/{style_name}.xml{parameters}"

            # Perform Request
            response = httpx.put(
                url=url,
                content=new_sld,
                headers={"Content-Type": "application/vnd.ogc.sld+xml"},
                auth=(self.username, self.password),
                timeout=120.0
            )

            # Log
            log.info(f"GeoServer response: '{response.status_code}: {response.text}'")

            # Check Response
            response.raise_for_status()

            return True
        except Exception as e:
            log.error(f"Unable to create/update the style: [{style_name}] to the GeoServer: [{self.service_url}]: {e}")

    @handle_http_exceptions(log)
    def get_style(
        self,
        workspace: str,
        name: str,
    ) -> Optional[str]:
        """Retrieves a style from the GeoServer if it exists.

        Args:
            workspace (str): Workspace to upload files to.
            name (str): Name of the style to retrieve.

        Returns:
            Optional[str]: The XML SLD if the style exists, otherwise None.
        """
        # Log
        log.info(f"Checking Style '{name}' existence in GeoServer")

        # Construct URL
        url = f"{self.service_url}/rest/workspaces/{workspace}/styles/{name}.sld"

        # Perform Request
        response = httpx.get(
            url=url,
            auth=(self.username, self.password),
            timeout=120.0
        )

        # Log
        log.info(f"GeoServer response: '{response.status_code}: {response.text}'")

        # Check Response
        if response.is_success:
            # Return Text
            return response.text

        # Return None
        return None

    @handle_http_exceptions(log)
    def set_default_style_to_layer(
        self,
        style_name: str,
        workspace_name: str,
        layer_name: str,
    ) -> None:
        """
        Sets the default style for a layer in GeoServer by fetching,
        modifying, and putting back the layer configuration.
        """
        log.info(f"Setting default style '{style_name}' for layer '{layer_name}'...")

        wait_seconds = settings.WAIT_FOR_N_SECONDS_BEFORE_FETCHING_LAYER_DETAILS
        log.info(f"Waiting for {wait_seconds} seconds before fetching layer details...")
        time.sleep(wait_seconds)

        # --- Step 1: GET the current layer configuration ---
        get_url = f"{self.service_url}/rest/layers/{workspace_name}:{layer_name}.xml"
        
        try:
            log.info(f"Fetching current layer details from: {get_url}")
            get_response = httpx.get(
                url=get_url,
                auth=(self.username, self.password),
                timeout=30.0
            )
            get_response.raise_for_status()

            # --- Step 2: Parse the XML and modify the defaultStyle ---
            # Parse the XML content from the response
            tree = ET.fromstring(get_response.content)

            # Find the <defaultStyle> element. If it doesn't exist, create it.
            default_style_element = tree.find('defaultStyle')
            if default_style_element is None:
                default_style_element = ET.SubElement(tree, 'defaultStyle')

            # Find the <name> element within <defaultStyle>. If it doesn't exist, create it.
            name_element = default_style_element.find('name')
            if name_element is None:
                name_element = ET.SubElement(default_style_element, 'name')

            # Set the new style name
            name_element.text = style_name
            
            # Convert the modified XML tree back to a string
            updated_xml_content = ET.tostring(tree, encoding='unicode')

            # --- Step 3: PUT the modified full layer configuration back ---
            put_url = f"{self.service_url}/rest/layers/{workspace_name}:{layer_name}.xml" # Can also use the same URL
            log.info(f"Putting updated layer configuration to: {put_url}")
            log.debug(f"Updated XML Payload: {updated_xml_content}") # For debugging

            put_response = httpx.put(
                url=put_url,
                content=updated_xml_content,
                headers={"Content-Type": "application/xml"},
                auth=(self.username, self.password),
                timeout=120.0
            )
            put_response.raise_for_status()
            log.info(f"Successfully set default style '{style_name}' for layer '{layer_name}'.")

        except httpx.HTTPStatusError as e:
            # Provide more context on HTTP errors
            error_text = e.response.text
            log.error(
                f"HTTP error while setting default style for '{layer_name}': "
                f"Status {e.response.status_code}, Response: {error_text}"
            )
            raise  # Re-raise the exception
        except Exception as e:
            log.error(f"Unable to set the default style: [{style_name}] to the GeoServer: [{self.service_url}]: {e}")

    @handle_http_exceptions(log)
    def validate_style(self, sld: str) -> Optional[dict[str, Any]]:
        #return None
        """Validates SLD using the GeoServer OGC API.

        Args:
            sld (str): Style to validate.

        Returns:
            Optional[dict[str, Any]]: JSON of errors if applicable, otherwise
                None.
        """
        # Log
        log.info("Validating Style in GeoServer")

        # Construct URL
        url = "{0}/ogc/styles/styles".format(self.service_url)

        # Perform Request
        response = httpx.post(
            url=url,
            auth=(self.username, self.password),
            content=sld,
            params={"validate": "only"},
            headers={"Content-Type": "application/vnd.ogc.se+xml"},
            timeout=120.0
        )

        # Log
        log.info(f"GeoServer response: '{response.status_code}: {response.text}'")

        # Check Response
        if response.is_error:
            # Return JSON
            return response.json()  # type: ignore[no-any-return]

        # Return None
        return None

    @handle_http_exceptions(log)
    def get_layers(self) -> Optional[list[dict[str, str]]]:
        #return None
        """Retreiving layers from GeoServer.

        Returns:
            Optional[list[dict[str, str]]]: A list of layer information
        """
        # Log
        log.info(f'Retreiving layers from GeoServer: [{self.service_url}]')
        
        # Construct URL
        url = "{0}/rest/layers".format(self.service_url)

        # Perform Request
        response = httpx.get(
            url=url,
            auth=(self.username, self.password),
            headers=self.headers_json,
            timeout=120.0
        )
        
        # Check Response
        response.raise_for_status()
        
        json_response = response.json()
        if (json_response == None or 
            hasattr(json_response, 'layers') or 
            hasattr(json_response, 'layer')):
            log.error(f"The response of retrieving layers from a GeoServer was wrong. {json_response}")
        # Return JSON
        if json_response['layers']:
            return json_response['layers']['layer']
        else:
            # No layers
            return []

    @handle_http_exceptions(log)
    def get_layer_details(self, layer_name: str) -> Optional[dict]:
        """
        Retrieve details for a specific layer from GeoServer.

        Args:
            layer_name (str): The name of the layer to retrieve details for.

        Returns:
            Optional[dict]: The details of the layer, or None if not found.
        """
        # Log
        log.info(f'Retrieving details for layer: [{layer_name}] from GeoServer: [{self.service_url}]')
        
        # Construct URL
        url = f"{self.service_url}/rest/layers/{layer_name}"
        
        # Perform Request
        response = httpx.get(
            url=url,
            auth=(self.username, self.password),
            headers=self.headers_json,
            timeout=120.0
        )

        # Check Response
        response.raise_for_status()

        json_response = response.json()
        if json_response is None or not json_response.get('layer'):
            log.error(f"The response of retrieving details for layer [{layer_name}] from GeoServer was wrong. {json_response}")
            return None
        
        # Return JSON
        # return json_response['layer']
        return json_response

    def check_layer_map(self, layer_name: str) -> "LayerMapCheckResult":
        """Checks that a user can get a small map of a layer from GeoServer.

        Reads the layer bounds with the REST API, then requests a 64x64 PNG of 1% of the
        layer's width and height with WMS GetMap. GeoServer reads and renders only that small
        area, so the request stays light whatever the layer size. An empty image (no features
        in the small area) still means the data was read.

        To avoid an answer from a cache instead of the data, every request asks for no cache,
        and the small area is at a random place in the middle half of the layer's bounds.

        Args:
            layer_name (str): Layer name with the workspace, e.g. "workspace:layer".

        Returns:
            LayerMapCheckResult: The error text (None if GeoServer returned the map) and the
                URL of the last request sent.

        Raises:
            httpx.TransportError: If GeoServer cannot be reached or does not answer in time.
        """
        auth = (self.username, self.password)
        no_cache = {"Cache-Control": "no-cache"}
        url = ""
        try:
            # Layer details: the link to the resource (feature type, coverage, ...)
            url = f"{self.service_url}/rest/layers/{layer_name}.json"
            response = httpx.get(url=url, auth=auth, headers={**self.headers_json, **no_cache}, timeout=HEALTH_CHECK_TIMEOUT_SECONDS)
            if response.status_code == 404:
                return LayerMapCheckResult("Layer not found in GeoServer", url)
            if response.status_code != 200:
                return LayerMapCheckResult(_response_error_text(response), url)
            resource_href = response.json()["layer"]["resource"]["href"]

            # Resource: the bounds. Use only the path of the link, because GeoServer may build
            # the link with another host (its proxy base URL).
            url = f"{self.service_url}{resource_href[resource_href.index('/rest/'):]}"
            response = httpx.get(url=url, auth=auth, headers={**self.headers_json, **no_cache}, timeout=HEALTH_CHECK_TIMEOUT_SECONDS)
            if response.status_code != 200:
                return LayerMapCheckResult(_response_error_text(response), url)
            # The JSON has one top-level key: featureType, coverage, wmsLayer, ...
            resource = next(iter(response.json().values()))
            bounds = resource.get("latLonBoundingBox")
            if not bounds:
                return LayerMapCheckResult("The layer has no lat/lon bounds in GeoServer", url)
            # GeoServer's JSON gives very small numbers as strings in exponent form, e.g. "3.7566E-4"
            bounds = {key: float(bounds[key]) for key in ("minx", "miny", "maxx", "maxy")}

            # Small bounding box: 1% of the width and height (at least 0.0001 degrees), at a random
            # place in the middle half of the bounds, so it always stays inside the bounds
            width = bounds["maxx"] - bounds["minx"]
            height = bounds["maxy"] - bounds["miny"]
            centre_x = (bounds["minx"] + bounds["maxx"]) / 2 + random.uniform(-0.25, 0.25) * width
            centre_y = (bounds["miny"] + bounds["maxy"]) / 2 + random.uniform(-0.25, 0.25) * height
            half_width = max(width * 0.005, 0.00005)
            half_height = max(height * 0.005, 0.00005)
            bbox = f"{centre_x - half_width},{centre_y - half_height},{centre_x + half_width},{centre_y + half_height}"

            # WMS 1.1.1 keeps the lon/lat axis order for EPSG:4326
            url = str(httpx.URL(f"{self.service_url}/wms", params={
                "service": "WMS",
                "version": "1.1.1",
                "request": "GetMap",
                "layers": layer_name,
                "styles": "",
                "srs": "EPSG:4326",
                "bbox": bbox,
                "width": 64,
                "height": 64,
                "format": "image/png",
                "transparent": "true",
            }))
            response = httpx.get(url=url, auth=auth, headers=no_cache, timeout=HEALTH_CHECK_TIMEOUT_SECONDS)
            # GeoServer can return a ServiceException XML with HTTP 200, so check the content type too
            if response.status_code != 200 or not response.headers.get("content-type", "").startswith("image/png"):
                return LayerMapCheckResult(_response_error_text(response), url)
            return LayerMapCheckResult(None, url)
        except httpx.TransportError:
            raise
        except Exception as e:
            # e.g. an unexpected JSON answer
            return LayerMapCheckResult(f"{type(e).__name__}: {e}", url)

    @handle_http_exceptions(log)
    def delete_layer(self, layer_name) -> None:
        try:
            # --- PRE-DELETION: IDENTIFY STYLES TO WATCH ---
            # First, get the layer details before it's gone.
            log.info(f"Preparing to delete layer: [{layer_name}]. Fetching details first...")
            try:
                layer_details_response = self.get_layer_details(layer_name)
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    # The layer is already gone, which is the result we want.
                    log.info(f"Layer [{layer_name}] does not exist in the geoserver: [{self.service_url}]. Nothing to delete.")
                    return
                raise

            if not layer_details_response or 'layer' not in layer_details_response:
                log.warning(f"Could not retrieve details for layer [{layer_name}]. It might already be deleted. Skipping style cleanup.")
                # If the layer doesn't exist, there's nothing to do.
                return
            
            layer_data = layer_details_response['layer']
            styles_to_check = set()

            # Check for the default style and add it to my set.
            if 'defaultStyle' in layer_data and 'name' in layer_data['defaultStyle']:
                styles_to_check.add(layer_data['defaultStyle']['name'])
            
            # Also check for any other associated styles.
            if 'styles' in layer_data and 'style' in layer_data.get('styles', {}):
                for style in layer_data['styles']['style']:
                    styles_to_check.add(style['name'])

            log.info(f"Layer [{layer_name}] uses the following styles: {list(styles_to_check)}. check them for cleanup after deletion.")
            # --- END PRE-DELETION ---

            # --- EXECUTION: DELETE FEATURETYPE (recurse=true also removes the layer) ---
            # Parse the real workspace, store, and featuretype names from the resource href.
            # resource['name'] is "workspace:layername" which does NOT equal the store name for PostGIS.
            # resource['href'] is ".../workspaces/{ws}/datastores/{store}/featuretypes/{ft}.json"
            # and is the only reliable source of the true store name.
            resource = layer_details_response['layer']['resource']
            resource_href = resource.get('href', '')
            href_parts = resource_href.rstrip('/').split('/')
            layer_type = layer_details_response['layer']['type']

            if layer_type == 'VECTOR' and 'featuretypes' in href_parts:
                ft_idx = href_parts.index('featuretypes')
                workspace_name = href_parts[href_parts.index('workspaces') + 1]
                store_name = href_parts[ft_idx - 1]
                ft_name = href_parts[ft_idx + 1].replace('.json', '')
                featuretype_delete_url = (
                    f"{self.service_url}/rest/workspaces/{workspace_name}"
                    f"/datastores/{store_name}/featuretypes/{ft_name}?recurse=true"
                )
                log.info(f"Deleting featuretype [{ft_name}] from store [{store_name}] (recurse=true removes layer too)...")
                response = httpx.delete(
                    url=featuretype_delete_url,
                    auth=(self.username, self.password),
                    headers=self.headers_json,
                    timeout=120.0
                )
                response.raise_for_status()
                log.info(f"Featuretype [{ft_name}] deleted successfully.")

                # Delete the store only if no featuretypes remain (safe for both Spatial File and PostGIS).
                store_ft_url = (
                    f"{self.service_url}/rest/workspaces/{workspace_name}"
                    f"/datastores/{store_name}/featuretypes.json"
                )
                ft_list_response = httpx.get(
                    url=store_ft_url,
                    auth=(self.username, self.password),
                    headers=self.headers_json,
                    timeout=120.0
                )
                remaining = []
                if ft_list_response.status_code == 200:
                    ft_list_data = ft_list_response.json()
                    remaining = (ft_list_data.get('featureTypes', {}) or {}).get('featureType', []) or []
                log.info(f"Store [{store_name}] has {len(remaining)} remaining featuretype(s) after deletion.")
                if not remaining:
                    store_delete_url = (
                        f"{self.service_url}/rest/workspaces/{workspace_name}"
                        f"/datastores/{store_name}?recurse=true"
                    )
                    log.info(f"Store [{store_name}] is now empty. Deleting store...")
                    response = httpx.delete(
                        url=store_delete_url,
                        auth=(self.username, self.password),
                        headers=self.headers_json,
                        timeout=120.0
                    )
                    response.raise_for_status()
                    log.info(f"Store [{store_name}] deleted successfully.")
                else:
                    log.info(f"Store [{store_name}] still has featuretypes. Keeping store.")

            elif layer_type == 'RASTER' and 'coverages' in href_parts:
                ws_idx = href_parts.index('workspaces')
                workspace_name = href_parts[ws_idx + 1]
                cov_idx = href_parts.index('coverages')
                store_name = href_parts[cov_idx - 1]
                coverage_name = href_parts[cov_idx + 1].replace('.json', '')
                coverage_delete_url = (
                    f"{self.service_url}/rest/workspaces/{workspace_name}"
                    f"/coveragestores/{store_name}/coverages/{coverage_name}?recurse=true"
                )
                log.info(f"Deleting coverage [{coverage_name}] from store [{store_name}]...")
                response = httpx.delete(
                    url=coverage_delete_url,
                    auth=(self.username, self.password),
                    headers=self.headers_json,
                    timeout=120.0
                )
                response.raise_for_status()
                log.info(f"Coverage [{coverage_name}] deleted successfully.")

                # Raster stores are always 1:1 with a file — delete the store too.
                # The ".json" suffix makes GeoServer read the whole store name, even when
                # the name itself ends with a file extension such as ".tif".
                store_delete_url = (
                    f"{self.service_url}/rest/workspaces/{workspace_name}"
                    f"/coveragestores/{store_name}.json?recurse=true"
                )
                log.info(f"Deleting coveragestore [{store_name}]...")
                response = httpx.delete(
                    url=store_delete_url,
                    auth=(self.username, self.password),
                    headers=self.headers_json,
                    timeout=120.0
                )
                response.raise_for_status()
                log.info(f"Coveragestore [{store_name}] deleted successfully.")

            else:
                # Fallback: href could not be parsed — delete the layer only.
                log.warning(
                    f"Could not parse store name from href [{resource_href}] for layer type [{layer_type}]. "
                    f"Falling back to deleting layer only via /rest/layers/{layer_name}."
                )
                layer_delete_url = f"{self.service_url}/rest/layers/{layer_name}"
                response = httpx.delete(
                    url=layer_delete_url,
                    auth=(self.username, self.password),
                    headers=self.headers_json,
                    timeout=120.0
                )
                response.raise_for_status()
                log.info(f"Layer [{layer_name}] deleted (fallback path).")
            # --- END: EXECUTION: DELETE FEATURETYPE ---

            # --- POST-DELETION: CLEANUP STYLES ---
            if not styles_to_check:
                log.info("No styles were associated with the deleted layer. Cleanup is not needed.")
                return

            log.info("Checking for orphaned styles...")
            # get a fresh list of all styles that are still in use.
            all_currently_used_styles = self.get_used_styles()

            # must not delete the built-in styles by accident.
            protected_styles = set(settings.GEOSERVER_PROTECTED_STYLES)

            for style_name in styles_to_check:
                # If a style I was watching is NOT in the new list of used styles, it's an orphan.
                if style_name not in all_currently_used_styles:
                    if style_name in protected_styles:
                        log.warning(f"Style [{style_name}] is a protected style. Skipping deletion.")
                        continue
                    
                    log.info(f"Style [{style_name}] is now orphaned. Proceeding with deletion.")
                    # Delete style
                    self.delete_style(style_name)
                else:
                    # If it's still in the list, another layer is using it.
                    log.info(f"Style [{style_name}] is still in use by another layer. It will be kept.")
            # --- END: POST-DELETION: CLEANUP STYLES ---

        except Exception as e:
            log.error(f'Failed to delete layer: [{layer_name}].  {str(e)}')
            raise

    @handle_http_exceptions(log)
    def get_used_styles(self) -> set[str]:
        """
        Get a set of all style names currently used by any layer.
        """
        log.info("Checking all layers to determine which styles are in use...")
        used_styles = set()
        
        # First, get a list of all layers.
        layers = self.get_layers()
        if not layers:
            log.info("No layers found in GeoServer.")
            return used_styles
        
        # Iterate through each layer to get its details.
        for layer_item in layers:
            layer_name = layer_item['name']
            
            details_data = self.get_layer_details(layer_name)
            
            if details_data and 'layer' in details_data:
                layer = details_data['layer']
                
                # Add the layer's default style.
                if 'defaultStyle' in layer and 'name' in layer['defaultStyle']:
                    used_styles.add(layer['defaultStyle']['name'])
                
                # Also add any alternate styles associated with the layer.
                if 'styles' in layer and 'style' in layer.get('styles', {}):
                    for style in layer['styles']['style']:
                        used_styles.add(style['name'])

        log.info(f"Found {len(used_styles)} styles currently in use.")
        return used_styles

    @handle_http_exceptions(log)
    def get_layer_group(self, workspace: str, name: str) -> Optional[dict]:
        """Retrieve a layer group from GeoServer, or None if it does not exist.

        Args:
            workspace (str): Workspace that owns the layer group.
            name (str): Name of the layer group.

        Returns:
            Optional[dict]: Parsed JSON response from GeoServer, or None when
                the group does not exist (404).
        """
        url = f"{self.service_url}/rest/workspaces/{workspace}/layergroups/{name}"
        log.info(f"Retrieving layer group '{workspace}:{name}' from GeoServer: [{self.service_url}]")

        response = httpx.get(
            url=url,
            auth=self.auth,
            headers=self.headers_json,
            timeout=120.0,
        )

        if response.status_code == 404:
            log.info(f"Layer group '{workspace}:{name}' not found in GeoServer.")
            return None

        response.raise_for_status()
        return response.json()

    def _build_layer_group_payload(
        self,
        name: str,
        workspace: str,
        layer_names: list[str],
        title: Optional[str] = None,
        abstract: Optional[str] = None,
    ) -> str:
        """Build the JSON payload for a GeoServer layer group create/update request.

        Args:
            name (str): Layer group name.
            workspace (str): Workspace name.
            layer_names (list[str]): Ordered list of fully-qualified layer names
                in the format ``"workspace:layername"``.
            title (Optional[str]): Human-readable title.
            abstract (Optional[str]): Description.

        Returns:
            str: JSON string suitable for use as an HTTP request body.
        """
        publishables = [
            {"@type": "layer", "name": ln} for ln in layer_names
        ]
        # GeoServer requires one style entry per publishable (empty string = default style).
        styles = [{"name": ""} for _ in layer_names]

        payload: dict = {
            "layerGroup": {
                "name": name,
                "mode": "SINGLE",
                "publishables": {"published": publishables},
                "styles": {"style": styles},
            }
        }

        if title:
            payload["layerGroup"]["title"] = title
        if abstract:
            payload["layerGroup"]["abstractTxt"] = abstract

        return json.dumps(payload)

    @handle_http_exceptions(log)
    def create_layer_group(
        self,
        workspace: str,
        name: str,
        layer_names: list[str],
        title: Optional[str] = None,
        abstract: Optional[str] = None,
    ) -> None:
        """Create a new layer group in GeoServer.

        Args:
            workspace (str): Target workspace.
            name (str): Name of the layer group to create.
            layer_names (list[str]): Ordered list of fully-qualified layer names
                in the format ``"workspace:layername"``.
            title (Optional[str]): Human-readable title.
            abstract (Optional[str]): Description.
        """
        url = f"{self.service_url}/rest/workspaces/{workspace}/layergroups"
        payload = self._build_layer_group_payload(name, workspace, layer_names, title, abstract)
        log.info(f"Creating layer group '{workspace}:{name}' in GeoServer: [{self.service_url}]")
        log.debug(f"Payload: {payload}")

        response = httpx.post(
            url=url,
            auth=self.auth,
            headers=self.headers_json,
            content=payload,
            timeout=120.0,
        )

        response.raise_for_status()
        log.info(f"Layer group '{workspace}:{name}' created successfully.")

    @handle_http_exceptions(log)
    def update_layer_group(
        self,
        workspace: str,
        name: str,
        layer_names: list[str],
        title: Optional[str] = None,
        abstract: Optional[str] = None,
    ) -> None:
        """Update an existing layer group in GeoServer.

        Args:
            workspace (str): Workspace that owns the layer group.
            name (str): Name of the layer group to update.
            layer_names (list[str]): Ordered list of fully-qualified layer names
                in the format ``"workspace:layername"``.
            title (Optional[str]): Human-readable title.
            abstract (Optional[str]): Description.
        """
        url = f"{self.service_url}/rest/workspaces/{workspace}/layergroups/{name}"
        payload = self._build_layer_group_payload(name, workspace, layer_names, title, abstract)
        log.info(f"Updating layer group '{workspace}:{name}' in GeoServer: [{self.service_url}]")
        log.debug(f"Payload: {payload}")

        response = httpx.put(
            url=url,
            auth=self.auth,
            headers=self.headers_json,
            content=payload,
            timeout=120.0,
        )

        response.raise_for_status()
        log.info(f"Layer group '{workspace}:{name}' updated successfully.")

    @handle_http_exceptions(log)
    def delete_layer_group(self, workspace: str, name: str) -> None:
        """Delete a layer group from GeoServer.

        Args:
            workspace (str): Workspace that owns the layer group.
            name (str): Name of the layer group to delete.
        """
        url = f"{self.service_url}/rest/workspaces/{workspace}/layergroups/{name}"
        log.info(f"Deleting layer group '{workspace}:{name}' from GeoServer: [{self.service_url}]")

        response = httpx.delete(
            url=url,
            auth=self.auth,
            timeout=120.0,
        )

        response.raise_for_status()
        log.info(f"Layer group '{workspace}:{name}' deleted successfully.")

    @handle_http_exceptions(log)
    def delete_style(self, style_name: str, purge: bool = True) -> None:
        """
        Delete a single style by its name from GeoServer.
        """
        # I'm making sure to include `purge=true` to remove the SLD file itself.
        log.info(f"Deleting style: [{style_name}] from the GeoServer: [{self.service_url}]...")
        url = f"{self.service_url}/rest/styles/{style_name}?purge={str(purge).lower()}"
        
        response = httpx.delete(
            url=url,
            auth=self.auth,
            timeout=120.0
        )
        response.raise_for_status()
        log.info(f"Successfully deleted style: [{style_name}] from the geoserver: [{self.service_url}].")

def geoserver() -> GeoServer:
    """Helper constructor to instantiate GeoServer.

    Returns:
        GeoServer: Configured GeoServer instance.
    """
    # Construct and Return
    return GeoServer(
        service_url=conf.settings.GEOSERVER_URL,
        username=conf.settings.GEOSERVER_USERNAME,
        password=conf.settings.GEOSERVER_PASSWORD,
    )


def geoserverWithCustomCreds(url,username,password):
    return GeoServer(
        service_url=url,
        username=username,
        password=password,
    )
